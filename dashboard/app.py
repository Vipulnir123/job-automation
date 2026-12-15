"""FastAPI app factory for the phone dashboard.

Connection model: SQLite in WAL mode is happy with a fresh connection per read/
write, so each request opens its own ``JobStore(store_path)`` and closes it in a
``finally``. This is the simplest robust option — no shared mutable connection
across threads, no cross-request locking to reason about — and the dashboard is
low-traffic (one phone). The store path is captured once in the factory.

Security note: this factory does NOT bind a socket. Binding happens only in
``dashboard/__main__.py`` (LAN-IP only). Stage 6 will add TLS + auth in front;
for now it serves the user's own data on their LAN with no external calls and no
secrets displayed.
"""
from __future__ import annotations

import contextlib
import secrets
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Form, Request
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from src import fsm
from src.adapters import pick_adapter
from src.jobstore import JobStore

_HERE = Path(__file__).resolve().parent
_TEMPLATES = _HERE / "templates"
_STATIC = _HERE / "static"
_PROJECT_ROOT = _HERE.parent  # screenshots are saved relative to here by the worker

# Status badge CSS class per state (wait/wall states must stand out).
_BADGE_CLASS: dict[str, str] = {
    fsm.QUEUED: "badge-queued",
    fsm.CLAIMED: "badge-work",
    fsm.OPENING: "badge-work",
    fsm.FILLING: "badge-work",
    fsm.READY: "badge-ready",
    fsm.SUBMITTING: "badge-work",
    fsm.SUBMITTED: "badge-done",
    fsm.NEEDS_REVIEW: "badge-review",
    fsm.NEEDS_CAPTCHA: "badge-wall",
    fsm.NEEDS_LOGIN: "badge-wall",
    fsm.NEEDS_ACCOUNT: "badge-wall",
    fsm.NEEDS_EMAIL_VERIFY: "badge-wall",
    fsm.NEEDS_2FA: "badge-wall",
    fsm.NEEDS_CONSENT: "badge-wall",
    fsm.NEEDS_AUTH_CONFIRM: "badge-wall",
    fsm.NEEDS_VERIFY: "badge-wall",
    fsm.FAILED: "badge-fail",
    fsm.SKIPPED: "badge-muted",
    fsm.ABANDONED: "badge-muted",
}

# action (posted from a form) -> FSM event emitted from the phone.
_ACTION_EVENT: dict[str, str] = {
    "approve": fsm.APPROVE,
    "cancel": fsm.CANCEL,
    "done": fsm.RESUME,
    "confirm_sent": fsm.CONFIRM_SENT,
    "retry": fsm.RETRY,
}

# NEEDS_AUTH_CONFIRM wall: the approve/decline buttons map to the auth-specific
# events (approve a code-driven reset/create, or decline it -> skip). This map is
# consulted first ONLY for a job parked in NEEDS_AUTH_CONFIRM, so the plain
# "approve" used by the review gate (fsm.APPROVE) is unaffected elsewhere. This is
# the seam that lets the operator flip reset/create from full-auto to a phone tap
# with no code change. No secret is ever rendered on this card.
_AUTH_ACTION_EVENT: dict[str, str] = {
    "approve": fsm.AUTH_APPROVE,
    "decline": fsm.AUTH_DECLINE,
}


def _event_for(action: str, status: Optional[str]) -> Optional[str]:
    """Resolve a posted action to an FSM event, honoring the job's current state.

    A NEEDS_AUTH_CONFIRM job routes approve/decline to the auth events; every
    other state uses the generic map. Returns None for an unknown action so the
    endpoint can no-op safely.
    """
    if status == fsm.NEEDS_AUTH_CONFIRM:
        event = _AUTH_ACTION_EVENT.get(action)
        if event is not None:
            return event
    return _ACTION_EVENT.get(action)


def _dedup_key(url: str, platform: str) -> str:
    """``{platform}:{netloc}{path}`` from a normalized URL.

    Strip query/fragment, lowercase the host, strip a trailing slash on the path
    so ``/jobs/1`` and ``/jobs/1/`` dedup together.
    """
    parsed = urlparse(url.strip())
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return f"{platform}:{netloc}{path}"


def _platform_for(url: str) -> str:
    try:
        # ``name`` is a class attribute, so no need to construct the adapter
        # (its __init__ requires a settings dict we don't have here).
        return pick_adapter(url).name or "generic"
    except Exception:
        return "generic"


def _badge(status: str) -> str:
    return _BADGE_CLASS.get(status, "badge-muted")


def create_app(store_path: str, token: Optional[str] = None,
               novnc_url: Optional[str] = None) -> FastAPI:
    """Build the dashboard app.

    ``novnc_url`` (optional) is the URL of the live-browser noVNC pane; when set,
    wall pages embed it so the phone can tap through a CAPTCHA/login in the real
    shared Chrome.

    ``token`` (recommended in production, set by ``python -m dashboard``) gates
    EVERY route except /healthz and /static: the phone must present it via
    ``?token=`` (then it's stored in a strict, http-only cookie), an ``X-JobBot-Token``
    header, or the cookie. Without it the LAN is open to anyone — including a real
    submit — so the entrypoint always sets one. ``token=None`` (tests) disables the
    check.
    """
    app = FastAPI(title="Job Dashboard")

    if token:
        @app.middleware("http")
        async def _require_token(request: Request, call_next):
            path = request.url.path
            if path == "/healthz" or path.startswith("/static"):
                return await call_next(request)
            supplied = (request.query_params.get("token")
                        or request.cookies.get("jobbot_token")
                        or request.headers.get("X-JobBot-Token"))
            if not supplied or not secrets.compare_digest(supplied, token):
                return PlainTextResponse(
                    "Unauthorized. Open the dashboard with the ?token=... link "
                    "printed in the startup log.", status_code=401)
            response = await call_next(request)
            if request.query_params.get("token"):  # first visit: persist it
                response.set_cookie("jobbot_token", token, httponly=True,
                                    samesite="strict")
            return response

    templates = Jinja2Templates(directory=str(_TEMPLATES))
    templates.env.globals["badge_class"] = _badge
    templates.env.globals["WALL_STATES"] = fsm.WALL_STATES
    templates.env.globals["WAIT_STATES"] = fsm.WAIT_STATES
    templates.env.globals["NEEDS_REVIEW"] = fsm.NEEDS_REVIEW
    templates.env.globals["NEEDS_VERIFY"] = fsm.NEEDS_VERIFY
    templates.env.globals["NOVNC_URL"] = novnc_url

    if _STATIC.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC)), name="static")

    @contextlib.contextmanager
    def _store() -> Iterator[JobStore]:
        store = JobStore(store_path)
        try:
            yield store
        finally:
            store.close()

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        return JSONResponse({"ok": True})

    @app.get("/state")
    def state() -> JSONResponse:
        """JSON snapshot for polling / SSE reconnect."""
        with _store() as store:
            jobs = store.list_jobs()
        return JSONResponse(
            {
                "jobs": [
                    {
                        "id": j.id,
                        "status": j.status,
                        "platform": j.platform,
                        "title": j.title,
                        "url": j.url,
                        "wait_reason": j.wait_reason,
                    }
                    for j in jobs
                ]
            }
        )

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        with _store() as store:
            jobs = store.list_jobs()
        needs_you = [j for j in jobs if j.status in fsm.WAIT_STATES]
        # Most urgent first: walls and verify ahead of plain review, then by
        # priority/id (list_jobs already returns priority DESC, id ASC).
        needs_you.sort(key=lambda j: 0 if j.status in fsm.WALL_STATES else 1)
        rest = [j for j in jobs if j.status not in fsm.WAIT_STATES]
        return templates.TemplateResponse(
            request,
            "index.html",
            {"needs_you": needs_you, "rest": rest},
        )

    @app.post("/jobs")
    def add_job(url: str = Form(...)) -> RedirectResponse:
        platform = _platform_for(url)
        dedup_key = _dedup_key(url, platform)
        with _store() as store:
            store.add_job(url.strip(), dedup_key, platform=platform)
        return RedirectResponse("/", status_code=303)

    @app.post("/clear")
    def clear_jobs() -> RedirectResponse:
        """Wipe the job queue so a link that already ran can be re-added and
        re-processed (the per-URL dedup lives in jobs.dedup_key)."""
        with _store() as store:
            store.clear_all()
        return RedirectResponse("/", status_code=303)

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_detail(request: Request, job_id: int) -> HTMLResponse:
        with _store() as store:
            job = store.get(job_id)
            events = store.events(job_id) if job else []
        if job is None:
            return HTMLResponse(
                "<h1>404</h1><p>No such job.</p>", status_code=404
            )
        answers = job.answers or []
        if job.status == fsm.NEEDS_REVIEW:
            # Low-confidence / needs_human cards first so the user sees the ones
            # that actually want a look at the top.
            answers = sorted(
                answers,
                key=lambda a: (
                    0 if (a.get("needs_human") or (a.get("confidence") or 0) < 0.6)
                    else 1
                ),
            )
        return templates.TemplateResponse(
            request,
            "job_detail.html",
            {
                "job": job,
                "answers": answers,
                "events": events,
                "is_wall": job.status in fsm.WALL_STATES,
                "is_review": job.status == fsm.NEEDS_REVIEW,
                "is_verify": job.status == fsm.NEEDS_VERIFY,
                "is_auth_confirm": job.status == fsm.NEEDS_AUTH_CONFIRM,
            },
        )

    @app.get("/shot/{job_id}")
    def screenshot(job_id: int):
        """Serve the wall screenshot for a job, if any — safely confined to the
        project tree so a crafted stored path can't read arbitrary files."""
        with _store() as store:
            job = store.get(job_id)
        if job is None or not job.screenshot:
            return PlainTextResponse("no screenshot", status_code=404)
        try:
            target = (_PROJECT_ROOT / job.screenshot).resolve()
            target.relative_to(_PROJECT_ROOT.resolve())  # raises if it escapes the tree
        except (ValueError, OSError):
            return PlainTextResponse("forbidden", status_code=403)
        if not target.is_file():
            return PlainTextResponse("no screenshot", status_code=404)
        return FileResponse(str(target))

    @app.post("/jobs/{job_id}/resolve")
    async def resolve(request: Request, job_id: int) -> RedirectResponse:
        form = await request.form()
        nonce = str(form.get("nonce", ""))
        action = str(form.get("action", ""))

        with _store() as store:
            job = store.get(job_id)
        status = job.status if job else None
        event = _event_for(action, status)
        if event is None:
            # Unknown action for this state: no-op, bounce back to the detail page.
            return RedirectResponse(f"/jobs/{job_id}", status_code=303)

        fields: dict[str, Any] | None = None
        if event == fsm.APPROVE:
            base = list(job.answers) if (job and job.answers) else []
            merged = _merge_answers(base, form)
            fields = {"answers": merged}

        with _store() as store:
            store.resolve_gate(job_id, nonce, event, fields=fields)
        # resolve_gate returns None on a stale/replayed nonce — that's an
        # idempotent no-op, so we redirect either way.
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    return app


def _merge_answers(
    answers: list[dict[str, Any]], form: Any
) -> list[dict[str, Any]]:
    """Merge posted ``answer_<field_id>`` values back into the job's answers.

    A field whose posted value differs from the stored one is marked
    ``edited_by_human=True``. Answers without a matching form field are left as
    they were.
    """
    merged: list[dict[str, Any]] = []
    for ans in answers:
        a = dict(ans)
        fid = a.get("field_id")
        key = f"answer_{fid}"
        if fid is not None and key in form:
            new_val = str(form.get(key))
            if new_val != (a.get("value") or ""):
                a["value"] = new_val
                a["edited_by_human"] = True
        merged.append(a)
    return merged
