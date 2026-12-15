"""Table-driven job lifecycle state machine.

One explicit state per job. Transitions are a table of (state, event) -> state;
anything not in the table is an illegal transition and hard-fails. This is the
single source of truth for "what can happen next" to a job, shared by the worker
(BOT/TIMER triggered) and the dashboard (TICK triggered by the phone).

Covers the full lifecycle (MVP path + human-wall states) so later stages only
*use* states already defined here, never re-plumb the machine.
"""
from __future__ import annotations

# ---- States -------------------------------------------------------------

# Discovery / matching (Stage 5; present now so the table is complete)
DISCOVERED = "discovered"
MATCHED = "matched"
# Queue + auto work (a worker holds a lease and drives these)
QUEUED = "queued"
CLAIMED = "claimed"
OPENING = "opening"
FILLING = "filling"
READY = "ready"            # answers approved, waiting to submit
SUBMITTING = "submitting"  # non-idempotent boundary: committed BEFORE adapter.submit()
# Human-wall / review states (parked; no worker lease; moved only by a phone tap)
NEEDS_REVIEW = "needs_review"
NEEDS_CAPTCHA = "needs_captcha"
NEEDS_LOGIN = "needs_login"
NEEDS_ACCOUNT = "needs_account"
NEEDS_EMAIL_VERIFY = "needs_email_verify"
NEEDS_2FA = "needs_2fa"
NEEDS_CONSENT = "needs_consent"
NEEDS_VERIFY = "needs_verify"   # crash mid-submit: human confirms if it went through
# Stage 4b auto-auth: a code-driven auth action (reset/create) awaiting approval.
# Under full-auto policy this is auto-approved, but the state stays in the FSM so
# it can be flipped to a real phone tap by config with no code change.
NEEDS_AUTH_CONFIRM = "needs_auth_confirm"
# Terminal
SUBMITTED = "submitted"
FAILED = "failed"               # re-queueable (attempts cap)
SKIPPED = "skipped"
ABANDONED = "abandoned"

WALL_STATES = frozenset({
    NEEDS_CAPTCHA, NEEDS_LOGIN, NEEDS_ACCOUNT,
    NEEDS_EMAIL_VERIFY, NEEDS_2FA, NEEDS_CONSENT,
    NEEDS_AUTH_CONFIRM,
})
# Parked for a human; must NOT be auto-requeued by the lease reconciler.
WAIT_STATES = frozenset(WALL_STATES | {NEEDS_REVIEW, NEEDS_VERIFY})
# A worker holds a lease here; an expired lease means the worker died.
LEASED_STATES = frozenset({CLAIMED, OPENING, FILLING, READY, SUBMITTING})
TERMINAL_STATES = frozenset({SUBMITTED, SKIPPED, ABANDONED})

# ---- Events -------------------------------------------------------------

MATCH = "MATCH"
QUEUE = "QUEUE"
CLAIM = "CLAIM"
OPEN = "OPEN"
FILL = "FILL"
REVIEW = "REVIEW"
APPROVE = "APPROVE"
EDIT = "EDIT"
CANCEL = "CANCEL"
SUBMIT = "SUBMIT"
SUBMITTED_OK = "SUBMITTED_OK"
FAIL = "FAIL"
REQUEUE = "REQUEUE"
SKIP = "SKIP"
RESUME = "RESUME"                 # human cleared a wall -> re-navigate + re-probe
LEASE_EXPIRED = "LEASE_EXPIRED"   # reconciler freed a crashed worker's job
CRASH_RECOVER = "CRASH_RECOVER"   # startup found a 'submitting' row
CONFIRM_SENT = "CONFIRM_SENT"     # human says the (verify) application did go through
RETRY = "RETRY"                   # human says it did not -> re-queue
AUTH_WALL = "AUTH_WALL"           # a code-driven auth action needs approval
AUTH_APPROVE = "AUTH_APPROVE"     # approve the auth action -> re-probe (opening)
AUTH_DECLINE = "AUTH_DECLINE"     # decline the auth action -> skip

# Wall event -> target state (used by the detector)
WALL_EVENT = {
    NEEDS_CAPTCHA: "WALL_CAPTCHA",
    NEEDS_LOGIN: "WALL_LOGIN",
    NEEDS_ACCOUNT: "WALL_ACCOUNT",
    NEEDS_EMAIL_VERIFY: "WALL_EMAIL_VERIFY",
    NEEDS_2FA: "WALL_2FA",
    NEEDS_CONSENT: "WALL_CONSENT",
    NEEDS_AUTH_CONFIRM: AUTH_WALL,
}


def _build_transitions() -> dict[tuple[str, str], str]:
    t: dict[tuple[str, str], str] = {
        (DISCOVERED, MATCH): MATCHED,
        (DISCOVERED, SKIP): SKIPPED,
        (MATCHED, QUEUE): QUEUED,
        (MATCHED, SKIP): SKIPPED,
        (QUEUED, CLAIM): CLAIMED,
        (QUEUED, SKIP): SKIPPED,
        (CLAIMED, OPEN): OPENING,
        (CLAIMED, FAIL): FAILED,
        (CLAIMED, LEASE_EXPIRED): QUEUED,
        (OPENING, FILL): FILLING,
        (OPENING, FAIL): FAILED,
        (OPENING, LEASE_EXPIRED): QUEUED,
        (FILLING, REVIEW): NEEDS_REVIEW,
        (FILLING, FAIL): FAILED,
        (FILLING, LEASE_EXPIRED): QUEUED,
        (NEEDS_REVIEW, APPROVE): READY,
        (NEEDS_REVIEW, EDIT): NEEDS_REVIEW,
        (NEEDS_REVIEW, CANCEL): SKIPPED,
        (READY, SUBMIT): SUBMITTING,
        (READY, FILL): FILLING,            # multi-step: a step was approved, go fill the next
        (READY, LEASE_EXPIRED): READY,     # re-submittable; just free the lease
        (SUBMITTING, SUBMITTED_OK): SUBMITTED,
        (SUBMITTING, FAIL): FAILED,
        (SUBMITTING, CRASH_RECOVER): NEEDS_VERIFY,
        (NEEDS_VERIFY, CONFIRM_SENT): SUBMITTED,
        (NEEDS_VERIFY, RETRY): QUEUED,
        (NEEDS_VERIFY, CANCEL): ABANDONED,
        (FAILED, REQUEUE): QUEUED,
        (FAILED, CANCEL): ABANDONED,
    }
    # Wall detection from OPENING or FILLING, and clearing a wall from any wall state.
    for wall, event in WALL_EVENT.items():
        t[(OPENING, event)] = wall
        t[(FILLING, event)] = wall
        t[(wall, RESUME)] = OPENING   # re-navigate + re-probe, never trust a stale DOM
        t[(wall, CANCEL)] = SKIPPED
        t[(wall, LEASE_EXPIRED)] = wall  # no-op: never steal a slow human tap
    # Stage 4b auto-auth approval gate: approve re-probes (opening), decline skips.
    # (RESUME/CANCEL/LEASE_EXPIRED are already wired by the generic wall loop above.)
    t[(NEEDS_AUTH_CONFIRM, AUTH_APPROVE)] = OPENING
    t[(NEEDS_AUTH_CONFIRM, AUTH_DECLINE)] = SKIPPED
    return t


TRANSITIONS: dict[tuple[str, str], str] = _build_transitions()


class IllegalTransition(Exception):
    """Raised when (state, event) is not an allowed transition."""


def can(state: str, event: str) -> bool:
    return (state, event) in TRANSITIONS


def next_state(state: str, event: str) -> str:
    """Return the state reached by applying ``event`` in ``state``.

    Raises IllegalTransition if the move is not in the table.
    """
    try:
        return TRANSITIONS[(state, event)]
    except KeyError:
        raise IllegalTransition(f"no transition: {state!r} --{event}--> ?") from None


def is_wait(state: str) -> bool:
    return state in WAIT_STATES


def is_terminal(state: str) -> bool:
    return state in TERMINAL_STATES
