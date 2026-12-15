"""The human-approval gate — a seam with two implementations.

The applicator talks to a ``Gate`` instead of calling ``input()`` / ``human_loop``
directly. This lets the SAME application flow run two ways:

  * ``CliGate``  — the original terminal experience (keeps run.py + the existing
    tests working unchanged).
  * ``ServiceGate`` — writes a WAIT row to the JobStore and blocks until the phone
    dashboard resolves it, driving the lifecycle state machine as it goes.

The gate owns the human-decision points: reviewing proposed answers, clearing a
wall (login/CAPTCHA/consent), and authorising the final submit (with the
at-most-once safety transition written *before* the irreversible click).
"""
from __future__ import annotations

import secrets as _secrets
import time
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from . import fsm, human_loop
from .human_loop import ReviewResult
from .models import FieldAnswer


@runtime_checkable
class Gate(Protocol):
    """What the applicator needs from a human-in-the-loop gate."""

    def review(self, answers: list[FieldAnswer], *, threshold: float = 0.75) -> ReviewResult:
        """Show proposed answers; return the (possibly edited) answers + approval."""

    def wall(self, reason: str, prompt: str, screenshot: Optional[str] = None) -> bool:
        """A human-only step (login/CAPTCHA/account/consent). Return True to
        continue (cleared), False to abort the application."""

    def skip(self, reason: str, note: str = "") -> None:
        """Auto-skip the job to a terminal 'skipped' state, with NO human prompt.
        Used when a wall cannot be cleared by code and a human could not usefully
        act either (e.g. account creation is disabled/impossible on this site), so
        parking would only block the worker. After this the application aborts."""

    def confirm_action(self, kind: str, prompt: str) -> bool:
        """Approve a code-driven auth action (e.g. reset/create) before it runs.
        Return True to proceed, False to decline. Under full-auto policy the
        service gate auto-approves via the NEEDS_AUTH_CONFIRM wall."""

    def confirm_submit(self) -> bool:
        """Final authorisation to send. Return True to submit."""

    def before_submit(self) -> None:
        """Called immediately BEFORE the irreversible submit click."""

    def after_submit(self, ok: bool) -> None:
        """Called immediately AFTER the submit attempt (ok=False on exception)."""


# --------------------------------------------------------------------------
class CliGate:
    """Terminal gate: the original interactive behaviour. No JobStore involved."""

    def review(self, answers: list[FieldAnswer], *, threshold: float = 0.75) -> ReviewResult:
        return human_loop.review(answers, threshold=threshold)

    def wall(self, reason: str, prompt: str, screenshot: Optional[str] = None) -> bool:
        resp = input(prompt + "\n  Press Enter when done (or type 'skip' to abort)… ")
        return resp.strip().lower() != "skip"

    def skip(self, reason: str, note: str = "") -> None:
        print(f"↷ Auto-skipping this job ({reason}): {note}")

    def confirm_action(self, kind: str, prompt: str) -> bool:
        resp = input(
            f"{prompt}\n  Approve this {kind} action? [y/N] "
        ).strip().lower()
        return resp in ("y", "yes")

    def confirm_submit(self) -> bool:
        resp = input(
            "\nReady to SUBMIT this application. Type 'submit' to send, "
            "anything else to stop: "
        ).strip().lower()
        return resp == "submit"

    def before_submit(self) -> None:  # no persisted state in CLI mode
        pass

    def after_submit(self, ok: bool) -> None:
        pass


# --------------------------------------------------------------------------
_REASON_TO_WALL_STATE = {
    "captcha": fsm.NEEDS_CAPTCHA,
    "login": fsm.NEEDS_LOGIN,
    "account": fsm.NEEDS_ACCOUNT,
    "email_verify": fsm.NEEDS_EMAIL_VERIFY,
    "2fa": fsm.NEEDS_2FA,
    "consent": fsm.NEEDS_CONSENT,
}


class ServiceGate:
    """Dashboard-driven gate.

    Writes a WAIT row to the JobStore and blocks (polling) until the phone
    resolves it. Assumes the worker has moved the job to ``opening`` before the
    application flow starts; this gate manages the finer states (``filling`` ->
    ``needs_review`` -> ``ready`` -> ``submitting`` -> ``submitted``) and the wall
    states around it.

    ``sleep`` is injectable so tests can resolve the gate deterministically
    without real threads.
    """

    def __init__(self, store, job_id: int, *, actor: str = "worker",
                 owner: Optional[str] = None, lease_seconds: float = 600.0,
                 poll_s: float = 1.0, timeout_s: Optional[float] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 nonce_factory: Optional[Callable[[], str]] = None,
                 on_wait: Optional[Callable[[int, str, str], None]] = None):
        self.store = store
        self.job_id = job_id
        self.actor = actor
        # Fired right after a WAIT row is written (job_id, reason, prompt) — the
        # worker hooks a phone push here. Best-effort: must never raise into us.
        self._on_wait = on_wait
        # ``owner`` is the lease owner (as passed to claim_next). While a human is
        # at a gate we heartbeat the lease so a peer session's reconciler cannot
        # steal the job the instant the wall clears (which would double-apply).
        self.owner = owner
        self.lease_seconds = lease_seconds
        self.poll_s = poll_s
        self.timeout_s = timeout_s
        self._sleep = sleep
        self._nonce = nonce_factory or (lambda: _secrets.token_urlsafe(8))

    def _notify_wait(self, reason: str, prompt: str) -> None:
        if self._on_wait is None:
            return
        try:
            self._on_wait(self.job_id, reason, prompt)
        except Exception:  # noqa: BLE001 — a push failure must not break the flow
            pass

    # -- helpers --------------------------------------------------------
    def _wait_until_left(self, wait_state: str):
        """Block until the job leaves ``wait_state`` (the phone resolved it),
        or the optional timeout elapses. Returns the current Job."""
        waited = 0.0
        while True:
            job = self.store.get(self.job_id)
            if job is None:
                raise RuntimeError(f"job {self.job_id} vanished while waiting")
            if job.status != wait_state:
                return job
            if self.timeout_s is not None and waited >= self.timeout_s:
                return job
            # Keep our lease alive so a peer's reconciler can't grab this job the
            # moment the human finishes (the post-RESUME opening/filling window).
            if self.owner:
                self.store.heartbeat(self.job_id, self.owner, lease_seconds=self.lease_seconds)
            self._sleep(self.poll_s)
            waited += self.poll_s

    @staticmethod
    def _to_dict(a: FieldAnswer) -> dict[str, Any]:
        return {
            "field_id": a.field_id, "label": a.label, "kind": a.kind,
            "value": a.value, "confidence": a.confidence,
            "needs_human": a.needs_human, "edited_by_human": a.edited_by_human,
            "reasoning": a.reasoning,
        }

    @staticmethod
    def _from_dict(d: dict[str, Any]) -> FieldAnswer:
        return FieldAnswer(
            field_id=d.get("field_id", ""), value=d.get("value", ""),
            confidence=float(d.get("confidence", 0.0)),
            needs_human=bool(d.get("needs_human", False)),
            reasoning=d.get("reasoning", ""), label=d.get("label", ""),
            kind=d.get("kind", ""), edited_by_human=bool(d.get("edited_by_human", False)),
        )

    # -- Gate protocol --------------------------------------------------
    def review(self, answers: list[FieldAnswer], *, threshold: float = 0.75) -> ReviewResult:
        payload = [self._to_dict(a) for a in answers]
        job = self.store.get(self.job_id)
        # Enter the fill state before we can review. 'opening' -> 'filling' on the
        # first step; 'ready' -> 'filling' when a multi-step form comes back for the
        # next step's review (each step is approved before advancing).
        if job is not None and job.status in (fsm.OPENING, fsm.READY):
            self.store.transition(self.job_id, fsm.FILL, self.actor)
        review_prompt = "Review the proposed answers, edit any, then approve."
        self.store.transition(
            self.job_id, fsm.REVIEW, self.actor,
            fields={"answers": payload, "nonce": self._nonce(),
                    "wait_reason": "review", "wait_prompt": review_prompt},
        )
        self._notify_wait("review", review_prompt)
        final = self._wait_until_left(fsm.NEEDS_REVIEW)
        approved = final.status == fsm.READY
        out = [self._from_dict(d) for d in (final.answers or payload)]
        return ReviewResult(approved=approved, answers=out)

    def wall(self, reason: str, prompt: str, screenshot: Optional[str] = None) -> bool:
        state = _REASON_TO_WALL_STATE.get(reason, fsm.NEEDS_LOGIN)
        fields = {"nonce": self._nonce(), "wait_reason": reason, "wait_prompt": prompt}
        if screenshot:
            fields["screenshot"] = screenshot
        self.store.transition(self.job_id, fsm.WALL_EVENT[state], self.actor, fields=fields)
        self._notify_wait(reason, prompt)
        final = self._wait_until_left(state)
        # RESUME -> opening (cleared, continue); CANCEL -> skipped (abort)
        return final.status == fsm.OPENING

    def skip(self, reason: str, note: str = "") -> None:
        """Move the job straight to terminal 'skipped' with no human prompt.

        Uses the existing wall transitions (OPENING -> <wall state> -> SKIPPED via
        CANCEL) so the state machine stays honest; the wall row is written then
        immediately cancelled by the worker itself, not the phone. No nonce is spent
        and ``_notify_wait`` is NOT fired — the operator is never pinged for a job
        that is being dropped automatically."""
        state = _REASON_TO_WALL_STATE.get(reason, fsm.NEEDS_LOGIN)
        fields = {"wait_reason": reason, "wait_prompt": note} if note else {"wait_reason": reason}
        self.store.transition(self.job_id, fsm.WALL_EVENT[state], self.actor, fields=fields)
        self.store.transition(self.job_id, fsm.CANCEL, self.actor)

    def confirm_action(self, kind: str, prompt: str) -> bool:
        """Approve a code-driven auth action via the NEEDS_AUTH_CONFIRM wall.

        Writes the wall row (consuming a fresh nonce once), blocks until the phone
        resolves it, and returns True ONLY when it was approved (AUTH_APPROVE ->
        opening). AUTH_DECLINE / CANCEL (-> skipped) and a timeout return False."""
        self.store.transition(
            self.job_id, fsm.AUTH_WALL, self.actor,
            fields={"nonce": self._nonce(), "wait_reason": kind, "wait_prompt": prompt},
        )
        self._notify_wait(kind, prompt)
        final = self._wait_until_left(fsm.NEEDS_AUTH_CONFIRM)
        return final.status == fsm.OPENING

    def confirm_submit(self) -> bool:
        job = self.store.get(self.job_id)
        # The phone authorised submit by approving the review (job is 'ready').
        return job is not None and job.status == fsm.READY

    def before_submit(self) -> None:
        # Commit 'submitting' BEFORE the irreversible click: a crash here routes
        # to needs_verify on restart, never an auto-resubmit (at-most-once).
        self.store.transition(self.job_id, fsm.SUBMIT, self.actor)

    def after_submit(self, ok: bool) -> None:
        self.store.transition(
            self.job_id, fsm.SUBMITTED_OK if ok else fsm.FAIL, self.actor
        )
