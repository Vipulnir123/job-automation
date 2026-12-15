"""SQLite-backed job store: queue + FSM state + cross-session claim/lease + audit.

One WAL-mode SQLite file is the whole backend. It is simultaneously:
  * the job queue,
  * the finite-state-machine state column (validated against src/fsm.py),
  * the cross-session coordination lock (two Claude sessions can apply at once
    without double-applying — atomic claim + UNIQUE(dedup_key)),
  * the append-only audit/event log,
  * the rendezvous the phone dashboard reads/writes to resolve human gates.

Timestamps are injected (default: time.time()) so tests are deterministic.
"""
from __future__ import annotations

import json
import secrets as _secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Optional

from . import fsm


def _now() -> float:
    return time.time()


def _new_nonce() -> str:
    return _secrets.token_urlsafe(8)


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    url           TEXT NOT NULL,
    platform      TEXT NOT NULL DEFAULT 'generic',
    company       TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    dedup_key     TEXT NOT NULL UNIQUE,
    status        TEXT NOT NULL DEFAULT 'queued',
    priority      INTEGER NOT NULL DEFAULT 0,
    attempts      INTEGER NOT NULL DEFAULT 0,
    lease_owner   TEXT,
    lease_expires REAL,
    answers_json  TEXT,            -- proposed answers (list of dicts)
    wait_reason   TEXT,            -- for WAIT states: captcha|login|review|...
    wait_prompt   TEXT,            -- human-readable instruction for the phone
    resume_state  TEXT,            -- where to continue after a wall is cleared
    screenshot    TEXT,            -- path to a cropped screenshot for the wall
    nonce         TEXT,            -- compare-and-swap token for idempotent resolve
    created       REAL NOT NULL,
    updated       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, priority DESC, id);

CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id   INTEGER NOT NULL,
    ts       REAL NOT NULL,
    event    TEXT NOT NULL,       -- FSM event or free-form note
    actor    TEXT NOT NULL,       -- 'worker:<owner>' | 'phone' | 'reconciler' | 'system'
    from_st  TEXT,
    to_st    TEXT,
    detail   TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_job ON events(job_id, id);

-- Single-use email links (verification / reset) are claimed by Gmail message-id
-- so two Claude sessions sharing one mailbox never open the same link twice.
CREATE TABLE IF NOT EXISTS claimed_emails (
    message_id TEXT PRIMARY KEY,
    claimed_by TEXT,
    ts         REAL NOT NULL
);

-- Stage 4b auth ledger: a persisted, crash-safe record of every auth action so a
-- crash/requeue can NEVER re-fire a destructive reset/create (red-team #4) and the
-- per-account caps (login <= N distinct creds, reset once, create once) hold across
-- sessions. The PRIMARY KEY makes record_auth_attempt an idempotent INSERT OR
-- IGNORE: re-recording the same (account, action, cred_fpr) is a no-op. cred_fpr is
-- an HMAC fingerprint of the password — NEVER the plaintext.
CREATE TABLE IF NOT EXISTS auth_attempts (
    account_key TEXT NOT NULL,
    action      TEXT NOT NULL CHECK (action IN ('login','reset','create')),
    cred_fpr    TEXT NOT NULL DEFAULT '',
    ts          REAL NOT NULL,
    outcome     TEXT,
    login_tries INTEGER NOT NULL DEFAULT 0,
    reset_done  INTEGER NOT NULL DEFAULT 0,
    create_done INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account_key, action, cred_fpr)
);

-- One atomic claim per account for reset/create (mirrors claimed_emails): the first
-- session to claim an account wins, so a peer can't fire a second reset/create.
CREATE TABLE IF NOT EXISTS claimed_accounts (
    account_key TEXT PRIMARY KEY,
    claimed_by  TEXT,
    ts          REAL NOT NULL
);

-- Cooldowns keyed by a free-form string (account_key for a lockout, host for a
-- login rate-limit): a wall-clock 'until' timestamp before which the action waits.
CREATE TABLE IF NOT EXISTS auth_cooldowns (
    key   TEXT PRIMARY KEY,
    until REAL NOT NULL,
    ts    REAL NOT NULL
);
"""


@dataclass
class Job:
    id: int
    url: str
    platform: str
    company: str
    title: str
    dedup_key: str
    status: str
    priority: int
    attempts: int
    lease_owner: Optional[str]
    lease_expires: Optional[float]
    answers: Optional[list[dict[str, Any]]]
    wait_reason: Optional[str]
    wait_prompt: Optional[str]
    resume_state: Optional[str]
    screenshot: Optional[str]
    nonce: Optional[str]
    created: float
    updated: float

    @classmethod
    def _from_row(cls, row: sqlite3.Row) -> "Job":
        return cls(
            id=row["id"], url=row["url"], platform=row["platform"],
            company=row["company"], title=row["title"], dedup_key=row["dedup_key"],
            status=row["status"], priority=row["priority"], attempts=row["attempts"],
            lease_owner=row["lease_owner"], lease_expires=row["lease_expires"],
            answers=json.loads(row["answers_json"]) if row["answers_json"] else None,
            wait_reason=row["wait_reason"], wait_prompt=row["wait_prompt"],
            resume_state=row["resume_state"], screenshot=row["screenshot"],
            nonce=row["nonce"], created=row["created"], updated=row["updated"],
        )


class JobStore:
    """A thin, process-safe wrapper over the SQLite file.

    Each JobStore opens its own connection; multiple JobStore instances (even in
    different OS processes) coordinate through WAL + atomic UPDATEs.
    """

    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(path, timeout=5.0, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def clear_all(self) -> int:
        """Delete every job and its event history (the application queue). The
        per-URL dedup guard lives in ``jobs.dedup_key``, so clearing jobs lets a
        link that already ran be re-added and re-processed. Auth / claimed-email /
        claimed-account guard tables are left intact. Returns the jobs removed."""
        n = self.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        # events.job_id references jobs(id) and foreign_keys=ON, so remove the
        # child rows first.
        self.db.execute("DELETE FROM events")
        self.db.execute("DELETE FROM jobs")
        try:  # reset AUTOINCREMENT counters so ids start at 1 again
            self.db.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('jobs','events')")
        except Exception:
            pass
        return n

    # -- audit -----------------------------------------------------------
    def _log(self, job_id: int, event: str, actor: str,
             from_st: Optional[str] = None, to_st: Optional[str] = None,
             detail: Optional[str] = None, *, now: Optional[float] = None) -> None:
        self.db.execute(
            "INSERT INTO events(job_id, ts, event, actor, from_st, to_st, detail) "
            "VALUES (?,?,?,?,?,?,?)",
            (job_id, now or _now(), event, actor, from_st, to_st, detail),
        )

    def events(self, job_id: int) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM events WHERE job_id=? ORDER BY id", (job_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    # -- single-use email-link claiming ----------------------------------
    def claim_email(self, message_id: str, owner: Optional[str] = None,
                    *, now: Optional[float] = None) -> bool:
        """Atomically claim a Gmail message-id so a single-use verification /
        reset link is opened at most once across all sessions.

        Returns True iff THIS call won the claim (first to insert); False if the
        message-id was already claimed (by us earlier or by a peer session).
        """
        if not message_id:
            return False
        cur = self.db.execute(
            "INSERT OR IGNORE INTO claimed_emails(message_id, claimed_by, ts) "
            "VALUES (?,?,?)",
            (message_id, owner, now or _now()),
        )
        return cur.rowcount > 0

    # -- Stage 4b auth ledger --------------------------------------------
    def claim_account(self, account_key: str, owner: Optional[str] = None,
                      *, now: Optional[float] = None) -> bool:
        """Atomically claim an account for a reset/create so it fires at most once
        across all sessions. Returns True iff THIS call won the claim (mirrors
        claim_email)."""
        if not account_key:
            return False
        cur = self.db.execute(
            "INSERT OR IGNORE INTO claimed_accounts(account_key, claimed_by, ts) "
            "VALUES (?,?,?)",
            (account_key, owner, now or _now()),
        )
        return cur.rowcount > 0

    def record_auth_attempt(self, account_key: str, action: str, *,
                            cred_fpr: str = "", outcome: Optional[str] = None,
                            now: Optional[float] = None) -> bool:
        """Persist one auth action, idempotently. INSERT OR IGNORE keyed by
        (account_key, action, cred_fpr): re-recording the same tuple (e.g. after a
        crash + requeue with the same credential) is a no-op. Returns True iff a
        NEW row was written (this attempt newly consumed a slot).

        The password is NEVER passed here — only its HMAC fingerprint (cred_fpr).
        """
        ts = now or _now()
        cur = self.db.execute(
            "INSERT OR IGNORE INTO auth_attempts"
            "(account_key, action, cred_fpr, ts, outcome, login_tries, reset_done, create_done) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (account_key, action, cred_fpr, ts, outcome,
             1 if action == "login" else 0,
             1 if action == "reset" else 0,
             1 if action == "create" else 0),
        )
        return cur.rowcount > 0

    def count_auth_attempts(self, account_key: str, action: str) -> int:
        """How many distinct auth attempts of ``action`` are on record for an
        account (login counts distinct credentials; reset/create are 0 or 1)."""
        row = self.db.execute(
            "SELECT COUNT(*) AS n FROM auth_attempts WHERE account_key=? AND action=?",
            (account_key, action),
        ).fetchone()
        return int(row["n"]) if row else 0

    def get_auth_attempt(self, account_key: str, action: str,
                         cred_fpr: str = "") -> Optional[dict[str, Any]]:
        """The ledger row for one (account, action, cred_fpr), or None."""
        row = self.db.execute(
            "SELECT * FROM auth_attempts WHERE account_key=? AND action=? AND cred_fpr=?",
            (account_key, action, cred_fpr),
        ).fetchone()
        return dict(row) if row else None

    def set_cooldown(self, key: str, until: float, *,
                     now: Optional[float] = None) -> None:
        """Hold off an action on ``key`` until the ``until`` wall-clock time."""
        if not key:
            return
        self.db.execute(
            "INSERT INTO auth_cooldowns(key, until, ts) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET until=excluded.until, ts=excluded.ts",
            (key, float(until), now or _now()),
        )

    def get_cooldown(self, key: str) -> float:
        """The 'until' time for ``key`` (0.0 when none is set)."""
        if not key:
            return 0.0
        row = self.db.execute(
            "SELECT until FROM auth_cooldowns WHERE key=?", (key,)
        ).fetchone()
        return float(row["until"]) if row else 0.0

    # -- create / read ---------------------------------------------------
    def add_job(self, url: str, dedup_key: str, *, platform: str = "generic",
                company: str = "", title: str = "", priority: int = 0,
                status: str = fsm.QUEUED, now: Optional[float] = None) -> Job:
        """Insert a job. If dedup_key already exists, return the existing row
        (this is the cross-session guard against applying to the same posting twice).
        """
        ts = now or _now()
        cur = self.db.execute(
            "INSERT OR IGNORE INTO jobs"
            "(url, platform, company, title, dedup_key, status, priority, created, updated) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (url, platform, company, title, dedup_key, status, priority, ts, ts),
        )
        if cur.rowcount:
            job = self.get_by_dedup(dedup_key)
            assert job is not None
            self._log(job.id, "ADD", "system", to_st=status, detail=url, now=ts)
            return job
        existing = self.get_by_dedup(dedup_key)
        assert existing is not None  # it was a duplicate, so it must exist
        return existing

    def get(self, job_id: int) -> Optional[Job]:
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return Job._from_row(row) if row else None

    def get_by_dedup(self, dedup_key: str) -> Optional[Job]:
        row = self.db.execute(
            "SELECT * FROM jobs WHERE dedup_key=?", (dedup_key,)
        ).fetchone()
        return Job._from_row(row) if row else None

    def list_jobs(self, status: Optional[str] = None) -> list[Job]:
        if status:
            rows = self.db.execute(
                "SELECT * FROM jobs WHERE status=? ORDER BY priority DESC, id", (status,)
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM jobs ORDER BY priority DESC, id"
            ).fetchall()
        return [Job._from_row(r) for r in rows]

    # -- FSM transitions -------------------------------------------------
    def transition(self, job_id: int, event: str, actor: str, *,
                   fields: Optional[dict[str, Any]] = None,
                   now: Optional[float] = None) -> Job:
        """Apply an FSM event to a job atomically, writing new state + extra
        column updates + an audit event. Raises fsm.IllegalTransition on a
        disallowed move, and KeyError if the job is gone.
        """
        ts = now or _now()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"no job {job_id}")
            cur_state = row["status"]
            to_state = fsm.next_state(cur_state, event)  # may raise IllegalTransition
            sets = {"status": to_state, "updated": ts}
            if fields:
                sets.update(_encode_fields(fields))
            cols = ", ".join(f"{k}=?" for k in sets)
            self.db.execute(
                f"UPDATE jobs SET {cols} WHERE id=?", (*sets.values(), job_id)
            )
            self._log(job_id, event, actor, from_st=cur_state, to_st=to_state,
                      detail=(fields or {}).get("_note"), now=ts)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        result = self.get(job_id)
        assert result is not None
        return result

    # -- claim / lease ---------------------------------------------------
    def claim_next(self, owner: str, *, lease_seconds: float = 300.0,
                   statuses: tuple[str, ...] = (fsm.QUEUED,),
                   now: Optional[float] = None) -> Optional[Job]:
        """Atomically claim the highest-priority claimable job and return it,
        or None if there is nothing to claim. Safe across processes/sessions:
        the compare-and-swap UPDATE guarantees only one claimer wins a row.
        """
        ts = now or _now()
        placeholders = ",".join("?" for _ in statuses)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute(
                f"SELECT id, status FROM jobs "
                f"WHERE status IN ({placeholders}) "
                f"  AND (lease_expires IS NULL OR lease_expires < ?) "
                f"ORDER BY priority DESC, id ASC LIMIT 1",
                (*statuses, ts),
            ).fetchone()
            if row is None:
                self.db.execute("COMMIT")
                return None
            job_id, cur_state = row["id"], row["status"]
            to_state = fsm.CLAIMED if cur_state == fsm.QUEUED else cur_state
            cur = self.db.execute(
                "UPDATE jobs SET status=?, lease_owner=?, lease_expires=?, "
                "attempts=attempts+1, updated=? "
                "WHERE id=? AND status=? "
                "AND (lease_expires IS NULL OR lease_expires < ?)",
                (to_state, owner, ts + lease_seconds, ts, job_id, cur_state, ts),
            )
            if cur.rowcount == 0:  # lost the race to another claimer
                self.db.execute("COMMIT")
                return None
            self._log(job_id, fsm.CLAIM, f"worker:{owner}",
                      from_st=cur_state, to_st=to_state, now=ts)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return self.get(job_id)

    def heartbeat(self, job_id: int, owner: str, *, lease_seconds: float = 300.0,
                  now: Optional[float] = None) -> bool:
        """Extend the lease if this owner still holds it. Returns False if the
        lease was stolen (another worker claimed the job)."""
        ts = now or _now()
        cur = self.db.execute(
            "UPDATE jobs SET lease_expires=?, updated=? WHERE id=? AND lease_owner=?",
            (ts + lease_seconds, ts, job_id, owner),
        )
        return cur.rowcount > 0

    def reconcile_leases(self, *, now: Optional[float] = None) -> list[int]:
        """Free jobs whose worker died (expired lease) from AUTO states back to
        a safe re-entry state. WAIT states are never touched (a human may be mid-
        tap). 'submitting' is never auto-reverted here — recover_submitting()
        handles it. Returns the ids reverted."""
        ts = now or _now()
        reverted: list[int] = []
        rows = self.db.execute(
            "SELECT id, status FROM jobs "
            "WHERE lease_expires IS NOT NULL AND lease_expires < ? "
            "AND status IN (?,?,?,?)",
            (ts, fsm.CLAIMED, fsm.OPENING, fsm.FILLING, fsm.READY),
        ).fetchall()
        for r in rows:
            try:
                self.transition(r["id"], fsm.LEASE_EXPIRED, "reconciler", now=ts)
                reverted.append(r["id"])
            except fsm.IllegalTransition:
                continue
        # Clear the stale lease owner on the reverted rows.
        for jid in reverted:
            self.db.execute(
                "UPDATE jobs SET lease_owner=NULL, lease_expires=NULL WHERE id=?", (jid,)
            )
        return reverted

    def recover_submitting(self, *, owner: Optional[str] = None,
                           now: Optional[float] = None) -> list[int]:
        """On startup, a row stuck in 'submitting' crashed mid-submit. We can NOT
        know if the application went through, so route it to needs_verify for a
        human to confirm — never auto-resubmit (at-most-once). Returns the ids.

        Only recovers rows that are genuinely this worker's (``owner`` matches) or
        orphaned (lease expired / none) — never a *peer* session's live in-flight
        submit. A fresh nonce is minted so the phone can actually resolve it, and
        a concurrent recovery by another worker is skipped, not fatal.
        """
        ts = now or _now()
        rows = self.db.execute(
            "SELECT id FROM jobs WHERE status=? AND "
            "(lease_owner = ? OR lease_expires IS NULL OR lease_expires < ?)",
            (fsm.SUBMITTING, owner, ts),
        ).fetchall()
        out = []
        for r in rows:
            try:
                self.transition(
                    r["id"], fsm.CRASH_RECOVER, "system",
                    fields={"wait_reason": "verify", "nonce": _new_nonce(),
                            "wait_prompt": "Did this application submit? "
                                           "Check your email, then confirm or retry."},
                    now=ts)
                out.append(r["id"])
            except fsm.IllegalTransition:
                continue  # another worker recovered it first
        return out

    # -- gate resolution (phone) ----------------------------------------
    def resolve_gate(self, job_id: int, nonce: str, event: str, actor: str = "phone",
                     *, fields: Optional[dict[str, Any]] = None,
                     now: Optional[float] = None) -> Optional[Job]:
        """Resolve a human gate (review/wall) idempotently: only applies if the
        job still carries the given nonce. A duplicate tap (same nonce already
        consumed) returns None instead of double-applying."""
        row = self.db.execute(
            "SELECT nonce, status FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        if row is None or row["nonce"] != nonce:
            return None
        merged = dict(fields or {})
        merged["nonce"] = None  # consume the nonce so a replay is a no-op
        return self.transition(job_id, event, actor, fields=merged, now=now)


_COL_MAP = {"answers": "answers_json"}


def _encode_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Translate convenience field names to columns and JSON-encode answers."""
    out: dict[str, Any] = {}
    for k, v in fields.items():
        if k == "_note":
            continue
        if k == "answers":
            out["answers_json"] = json.dumps(v) if v is not None else None
        else:
            out[_COL_MAP.get(k, k)] = v
    return out
