"""The always-on worker: claim a job, drive it through the application flow with
a ServiceGate (resolved by the phone dashboard), settle its final state.

Runs as its own OS process (the applicator uses sync Playwright, which can't share
the dashboard's async event loop). For the MVP it processes one job at a time and
blocks while a human gate is open; Stage 2 makes gates non-blocking ("park, don't
block"). The browser factory and gate factory are injectable so the orchestration
is unit-testable without a real Chrome or Claude call.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

from . import fsm
from .applicator import Applicator
from .auth_guard import AuthGuard, KillSwitchActive
from .gate import ServiceGate
from .jobstore import JobStore


class Worker:
    def __init__(self, store: JobStore, settings: Any, secrets: Any, *,
                 owner: str = "worker-1", dry_run: bool = True,
                 lease_seconds: float = 600.0, detect_walls: bool = True,
                 notifier: Any = None, dashboard_url: Optional[str] = None,
                 email_assist: Any = None,
                 applicator: Optional[Applicator] = None,
                 browser_factory: Optional[Callable[[], Any]] = None,
                 gate_factory: Optional[Callable[[int], Any]] = None):
        self.store = store
        self.settings = settings
        self.secrets = secrets
        self.owner = owner
        self.dry_run = dry_run
        self.lease_seconds = lease_seconds
        self.detect_walls = detect_walls
        self.dashboard_url = dashboard_url
        if notifier is None:
            from .notify import from_env
            notifier = from_env()
        self.notifier = notifier
        self.email_assist = email_assist if email_assist is not None else self._build_email_assist()
        self.applicator = applicator if applicator is not None else Applicator(settings, secrets)
        # Stage 4b: the global kill-switch guard is always available; the auth
        # resolver is built only when auth is enabled in settings (reset/create
        # extras need Gmail/vault, absent here — this is login-first auto-auth).
        self.guard = AuthGuard(store, settings)
        self.auth_resolver = self._build_auth_resolver()
        self.browser_factory = browser_factory or self._default_browser
        self.gate_factory = gate_factory or (
            lambda jid: ServiceGate(self.store, jid, actor=f"worker:{self.owner}",
                                    owner=self.owner, lease_seconds=self.lease_seconds,
                                    on_wait=self._on_wait)
        )

    def _build_email_assist(self):
        """Wire up Gmail-backed assist for email-verification / 2FA walls. It is
        DISABLED unless Gmail OAuth is set up (credentials.json or token.json
        present), so behaviour without Gmail is identical to Stage 2. The claim
        callback (store.claim_email) enforces single-use links across sessions."""
        from .email_assist import EmailAssist
        from .gmail_otp import CREDENTIALS, TOKEN
        has_creds = CREDENTIALS.exists() or TOKEN.exists()
        reader = None
        if has_creds:
            from .gmail_links import GmailLinkReader
            reader = GmailLinkReader()
        gmail_cfg = getattr(self.settings, "gmail", {}) or {}
        raw = gmail_cfg.get("verify_senders", ()) if isinstance(gmail_cfg, dict) else ()
        if isinstance(raw, str):                       # a bare string is ONE domain,
            senders = (raw,) if raw.strip() else ()    # not a sequence of characters
        elif isinstance(raw, (list, tuple)):
            senders = tuple(str(s).strip() for s in raw if str(s).strip())
        else:                                          # anything odd -> no allowlist
            senders = ()
        # Optional per-site reset-sender allowlist (auth.reset_senders). When unset
        # the reset fetch falls back to verify_senders inside EmailAssist, so reset
        # trust is unchanged unless the operator fills this in.
        auth_cfg = getattr(self.settings, "auth", {}) or {}
        rraw = auth_cfg.get("reset_senders", ()) if isinstance(auth_cfg, dict) else ()
        if isinstance(rraw, str):
            reset_senders = (rraw,) if rraw.strip() else ()
        elif isinstance(rraw, (list, tuple)):
            reset_senders = tuple(str(s).strip() for s in rraw if str(s).strip())
        else:
            reset_senders = ()
        return EmailAssist(reader=reader, claim=self.store.claim_email,
                           enabled=has_creds, senders=senders,
                           reset_senders=reset_senders)

    def _build_auth_resolver(self):
        """Build an AuthResolver for login-first auto-auth when settings.auth is
        enabled. Returns None when auth is off or settings expose no auth block
        (e.g. a test stub) — then the applicator just parks login/account walls."""
        auth_cfg = getattr(self.settings, "auth", None)
        if not isinstance(auth_cfg, dict) or not auth_cfg.get("enabled"):
            return None
        from .auth_flow import AuthResolver
        # Thread the SAME open vault (when secrets is VaultBackedSecrets) so a
        # confirmed reset/create flips its write-ahead entry to verified=True.
        # None when no vault is open -> reset/create write-ahead degrades to park
        # (locked decision #4), which AuthResolver handles.
        vault = getattr(self.secrets, "vault", None)
        return AuthResolver(
            self.secrets, self.store, vault=vault, email_assist=self.email_assist,
            guard=self.guard, settings=self.settings,
        )

    def _on_wait(self, job_id: int, reason: str, prompt: str) -> None:
        """Push a PII-free 'needs you' nudge to the phone. The message deliberately
        carries NO name/company/answers (ntfy is external); the click deep-links to
        the LAN dashboard, which the phone already holds the token for via cookie."""
        click = f"{self.dashboard_url}/jobs/{job_id}" if self.dashboard_url else None
        try:
            self.notifier.notify("A job application needs you",
                                 f"Needs you: {reason}", click=click, tags="bell")
        except Exception:  # noqa: BLE001
            pass

    # -- browser ---------------------------------------------------------
    def _default_browser(self):
        from .browser import Browser  # lazy import: no playwright needed for tests
        cfg = dict(getattr(self.settings, "browser", {}) or {})
        cfg.setdefault("attach_cdp", True)  # service mode attaches to the shared Chrome
        return Browser(cfg).start()

    # -- lifecycle -------------------------------------------------------
    def recover(self) -> None:
        """Make the store consistent at startup: route any job that crashed
        mid-submit to needs_verify (never auto-resubmit), and free leases held by
        workers that died."""
        self.store.recover_submitting(owner=self.owner)
        self.store.reconcile_leases()

    def run_once(self) -> bool:
        """Claim and fully process the next job. Returns False if the queue is
        empty. Exceptions from processing propagate (run_forever contains them)."""
        # Global kill-switch: halt all work (no claim, no mutation) while engaged.
        try:
            self.guard.ensure_live()
        except KillSwitchActive as exc:
            print(f"[worker] kill-switch engaged ({exc}); not claiming work.")
            return False
        self.store.reconcile_leases()
        job = self.store.claim_next(self.owner, lease_seconds=self.lease_seconds)
        if job is None:
            return False
        self._process(job)
        return True

    def _process(self, job) -> None:
        gate = self.gate_factory(job.id)
        browser = self.browser_factory()
        try:
            self.store.transition(job.id, fsm.OPEN, f"worker:{self.owner}")
            # Only pass auth_resolver when present, so a stub applicator whose
            # apply() doesn't accept the kwarg (tests) is unaffected.
            extra = {}
            if self.auth_resolver is not None:
                extra["auth_resolver"] = self.auth_resolver
            ok = self.applicator.apply(browser, job.url, dry_run=self.dry_run, gate=gate,
                                       detect_walls=self.detect_walls,
                                       email_assist=self.email_assist, **extra)
            self._settle(job.id, ok)
        except Exception as exc:  # noqa: BLE001 — record then re-raise
            self._fail(job.id, repr(exc))
            raise
        finally:
            try:
                browser.close()
            except Exception:
                pass

    def _settle(self, job_id: int, ok: bool) -> None:
        job = self.store.get(job_id)
        if job is None:
            return
        if ok:
            # Submitted path is already 'submitted' (gate.after_submit). A dry-run
            # leaves it 'ready' (filled, intentionally not sent) — that's success.
            return
        # Not ok: a review-cancel already moved it to 'skipped' (terminal). If it
        # stalled in a non-terminal, non-wait, non-ready state, mark it failed.
        if (not fsm.is_terminal(job.status) and not fsm.is_wait(job.status)
                and job.status != fsm.READY):
            self._fail(job_id, "application returned not-ok")

    def _fail(self, job_id: int, note: str) -> None:
        job = self.store.get(job_id)
        if job is None or fsm.is_terminal(job.status):
            return
        try:
            self.store.transition(job_id, fsm.FAIL, f"worker:{self.owner}",
                                  fields={"_note": note})
        except fsm.IllegalTransition:
            pass

    def run_forever(self, *, idle_sleep: float = 5.0,
                    stop: Optional[Callable[[], bool]] = None,
                    sleep: Callable[[float], None] = time.sleep) -> None:
        """Process jobs until ``stop()`` returns True. A failure on one job is
        contained so the loop keeps serving the others."""
        self.recover()
        while not (stop and stop()):
            try:
                worked = self.run_once()
            except Exception as exc:  # noqa: BLE001
                print(f"[worker] job failed: {exc!r}")
                worked = True  # don't idle-sleep after an error; try the next job
            if not worked:
                sleep(idle_sleep)
