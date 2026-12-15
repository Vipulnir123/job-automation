"""Tests for the Stage 4b auth ledger in src/jobstore.py: the auth_attempts table
(idempotent, crash/requeue-safe), claimed_accounts, and cooldowns."""
from __future__ import annotations

import pytest

from src.jobstore import JobStore


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "jobs.db"))
    yield s
    s.close()


def test_record_auth_attempt_is_idempotent(store):
    assert store.record_auth_attempt("acct", "login", cred_fpr="aa", now=1.0) is True
    # same (account, action, cred_fpr) -> INSERT OR IGNORE no-op
    assert store.record_auth_attempt("acct", "login", cred_fpr="aa", now=2.0) is False
    assert store.count_auth_attempts("acct", "login") == 1
    # a different fingerprint is a distinct attempt
    assert store.record_auth_attempt("acct", "login", cred_fpr="bb", now=3.0) is True
    assert store.count_auth_attempts("acct", "login") == 2


def test_auth_attempt_survives_a_simulated_requeue(tmp_path):
    """A crash + requeue must NOT be able to re-fire an action: the ledger row
    persists on disk, so a second JobStore (a restarted/peer worker) sees it and
    re-recording is a no-op."""
    path = str(tmp_path / "jobs.db")
    s1 = JobStore(path)
    first = s1.record_auth_attempt("acct", "reset", now=1.0)
    s1.close()

    # Restart / peer session: fresh connection, same file.
    s2 = JobStore(path)
    try:
        assert first is True
        assert s2.count_auth_attempts("acct", "reset") == 1          # persisted
        # the requeued worker tries the same reset again -> IGNORED (no re-fire)
        assert s2.record_auth_attempt("acct", "reset", now=2.0) is False
        assert s2.count_auth_attempts("acct", "reset") == 1
        row = s2.get_auth_attempt("acct", "reset")
        assert row is not None and row["reset_done"] == 1
    finally:
        s2.close()


def test_action_flags_are_set_per_action(store):
    store.record_auth_attempt("a", "login", cred_fpr="x", now=1.0)
    store.record_auth_attempt("a", "create", now=1.0)
    login = store.get_auth_attempt("a", "login", "x")
    create = store.get_auth_attempt("a", "create", "")
    assert login["login_tries"] == 1 and login["reset_done"] == 0
    assert create["create_done"] == 1 and create["login_tries"] == 0


def test_claim_account_is_atomic_single_winner(store):
    assert store.claim_account("acct", owner="w1", now=1.0) is True
    assert store.claim_account("acct", owner="w2", now=2.0) is False   # peer loses
    assert store.claim_account("", owner="w1") is False                # empty never claims
    assert store.claim_account("other", owner="w2", now=3.0) is True   # distinct ok


def test_cooldown_get_set(store):
    assert store.get_cooldown("k") == 0.0            # none set
    store.set_cooldown("k", 500.0, now=1.0)
    assert store.get_cooldown("k") == 500.0
    store.set_cooldown("k", 900.0, now=2.0)          # upsert
    assert store.get_cooldown("k") == 900.0
