"""Auth safety rails (Stage 4b, Phase 3).

A deterministic, code-only guard layer around the auth ledger (``jobstore``). It
carries the FULL safety load for the full-auto auth flow (no human in the loop):

  * per-account caps — login <= N distinct credentials, reset once, create once —
    persisted in the ``auth_attempts`` ledger so a crash/requeue can NEVER re-fire
    a destructive action (red-team #4);
  * a per-host login rate-limit and a per-account lockout cooldown;
  * the global kill-switch, checked before every mutation.

INVARIANT (never bends): the AI/LLM never sees, types, or generates a password.
This module only ever handles a one-way HMAC *fingerprint* of a password
(``cred_fpr``) — the plaintext is NEVER passed in, stored, or logged.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from pathlib import Path
from typing import Any, Optional

from .credentials import registrable_domain

# A fixed, non-secret local key. It only needs to be stable across restarts so the
# same password yields the same fingerprint (that is what makes the ledger's
# INSERT-OR-IGNORE idempotent). It is NOT a secret and protects no plaintext —
# cred_fpr is one-way and used solely for caps/idempotency.
_FPR_KEY = b"job-automation/auth_guard/cred-fpr/v1"

_DEFAULT_LOGIN_CAP = 2
_DEFAULT_MIN_SECONDS = 30
_DEFAULT_LOCKOUT_H = 24
_DEFAULT_KILL_FILE = "~/Desktop/jobs/KILL"


class KillSwitchActive(Exception):
    """Raised by ensure_live() when the global kill-switch is engaged."""


def _now() -> float:
    return time.time()


def account_key(email: str, host: str) -> str:
    """A stable per-account key: normalized email + registrable domain (eTLD+1).

    The host is reduced to its eTLD+1 (``www.`` stripped, lower-cased, trailing dot
    removed — see credentials.registrable_domain) so the same account on
    ``login.acme.com`` and ``jobs.acme.com`` maps to one key, and the caps apply
    per real account rather than per sub-host.
    """
    mail = (email or "").strip().lower()
    reg = registrable_domain(host or "")
    return f"{mail}@{reg}"


def cred_fpr(password: str) -> str:
    """A one-way HMAC-SHA256 fingerprint of a password (hex, 16 chars).

    NEVER stores or returns the plaintext. Deterministic, so the same password
    maps to the same ledger row (idempotent record_auth_attempt)."""
    digest = hmac.new(_FPR_KEY, (password or "").encode("utf-8"), hashlib.sha256)
    return digest.hexdigest()[:16]


class AuthGuard:
    """Caps + cooldowns + kill-switch over the ``jobstore`` auth ledger."""

    def __init__(self, store: Any, settings: Any):
        self.store = store
        self.settings = settings

    # -- settings access (defensive: works with config.Settings or a stub) ----
    def _auth(self) -> dict[str, Any]:
        auth = getattr(self.settings, "auth", None)
        return auth if isinstance(auth, dict) else {}

    @property
    def login_cap(self) -> int:
        try:
            return int(self._auth().get("login_submits_max", _DEFAULT_LOGIN_CAP))
        except (TypeError, ValueError):
            return _DEFAULT_LOGIN_CAP

    @property
    def min_seconds_between_logins(self) -> int:
        try:
            return int(self._auth().get("min_seconds_between_logins", _DEFAULT_MIN_SECONDS))
        except (TypeError, ValueError):
            return _DEFAULT_MIN_SECONDS

    @property
    def lockout_cooldown_h(self) -> float:
        try:
            return float(self._auth().get("lockout_cooldown_h", _DEFAULT_LOCKOUT_H))
        except (TypeError, ValueError):
            return float(_DEFAULT_LOCKOUT_H)

    # -- fingerprints / keys (re-exported for callers) ------------------------
    @staticmethod
    def account_key(email: str, host: str) -> str:
        return account_key(email, host)

    @staticmethod
    def cred_fpr(password: str) -> str:
        return cred_fpr(password)

    # -- cooldowns ------------------------------------------------------------
    @staticmethod
    def _lockout_key(acct: str) -> str:
        return f"lockout:{acct}"

    @staticmethod
    def _rate_key(host: str) -> str:
        return f"rate:{registrable_domain(host or '') or (host or '').lower()}"

    def _locked_out(self, acct: str, *, now: Optional[float] = None) -> bool:
        return (now or _now()) < self.store.get_cooldown(self._lockout_key(acct))

    def note_lockout(self, acct: str, hours: Optional[float] = None,
                     *, now: Optional[float] = None) -> None:
        """Record an account lockout: hold off any login/reset/create on this
        account for ``hours`` (default from settings)."""
        ts = now or _now()
        span = (self.lockout_cooldown_h if hours is None else float(hours)) * 3600.0
        self.store.set_cooldown(self._lockout_key(acct), ts + span, now=ts)

    def rate_limit(self, host: str, min_seconds: Optional[int] = None,
                   *, now: Optional[float] = None) -> bool:
        """Per-host login rate-limit. Returns True and arms the next window when a
        login is allowed; returns False (too soon) without arming. ``min_seconds``
        defaults to the configured gap."""
        ts = now or _now()
        gap = self.min_seconds_between_logins if min_seconds is None else int(min_seconds)
        key = self._rate_key(host)
        if ts < self.store.get_cooldown(key):
            return False
        self.store.set_cooldown(key, ts + gap, now=ts)
        return True

    # -- login cap ------------------------------------------------------------
    def may_attempt_login(self, acct: str, *, now: Optional[float] = None) -> bool:
        """True iff this account is not locked out and has tried fewer than the
        cap of distinct credentials."""
        if self._locked_out(acct, now=now):
            return False
        return self.store.count_auth_attempts(acct, "login") < self.login_cap

    def record_login(self, acct: str, fpr: str, *, outcome: Optional[str] = None,
                     now: Optional[float] = None) -> bool:
        """Persist a login attempt by credential fingerprint. Idempotent: the same
        (account, fpr) is recorded once. Returns True iff a new row was written."""
        return self.store.record_auth_attempt(
            acct, "login", cred_fpr=fpr, outcome=outcome, now=now
        )

    # -- reset (once per account) ---------------------------------------------
    def may_reset(self, acct: str, *, now: Optional[float] = None) -> bool:
        if self._locked_out(acct, now=now):
            return False
        return self.store.count_auth_attempts(acct, "reset") == 0

    def record_reset(self, acct: str, *, fpr: str = "", outcome: Optional[str] = None,
                     now: Optional[float] = None) -> bool:
        return self.store.record_auth_attempt(
            acct, "reset", cred_fpr=fpr, outcome=outcome, now=now
        )

    # -- create (once per account) --------------------------------------------
    def may_create(self, acct: str, *, now: Optional[float] = None) -> bool:
        if self._locked_out(acct, now=now):
            return False
        return self.store.count_auth_attempts(acct, "create") == 0

    def record_create(self, acct: str, *, fpr: str = "", outcome: Optional[str] = None,
                      now: Optional[float] = None) -> bool:
        return self.store.record_auth_attempt(
            acct, "create", cred_fpr=fpr, outcome=outcome, now=now
        )

    # -- kill-switch ----------------------------------------------------------
    def _kill_switch_path(self) -> Path:
        raw = self._auth().get("kill_switch_file") or _DEFAULT_KILL_FILE
        return Path(str(raw)).expanduser()

    def ensure_live(self) -> None:
        """Raise KillSwitchActive if the global kill-switch is engaged (the env var
        JOB_AUTOMATION_KILL=1 or the kill-switch file exists). Call before every
        mutation."""
        if os.environ.get("JOB_AUTOMATION_KILL") == "1":
            raise KillSwitchActive("JOB_AUTOMATION_KILL=1")
        path = self._kill_switch_path()
        try:
            present = path.exists()
        except OSError:
            present = False
        if present:
            raise KillSwitchActive(f"kill-switch file present: {path}")
