"""Tests for the SQLite job store (src/jobstore.py)."""
from __future__ import annotations

import pytest

from src import fsm
from src.jobstore import JobStore


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "jobs.db"))
    yield s
    s.close()


def _add(store, key="greenhouse:acme:req1", **kw):
    return store.add_job("https://boards.greenhouse.io/acme/jobs/req1",
                         key, platform="greenhouse", company="Acme", now=1000.0, **kw)


def test_add_and_get(store):
    job = _add(store)
    assert job.id > 0
    assert job.status == fsm.QUEUED
    assert store.get(job.id).dedup_key == "greenhouse:acme:req1"


def test_dedup_returns_existing_row(store):
    a = _add(store)
    b = _add(store)  # same dedup_key
    assert a.id == b.id
    assert len(store.list_jobs()) == 1


def test_claim_is_atomic_single_winner(store):
    _add(store)
    first = store.claim_next("worker-A", now=1001.0)
    second = store.claim_next("worker-B", now=1002.0)
    assert first is not None and first.status == fsm.CLAIMED
    assert first.lease_owner == "worker-A"
    assert second is None  # only one worker can claim the single queued job


def test_claim_respects_priority(store):
    store.add_job("u-lo", "k-lo", priority=0, now=1000.0)
    store.add_job("u-hi", "k-hi", priority=10, now=1000.0)
    claimed = store.claim_next("w", now=1001.0)
    assert claimed.dedup_key == "k-hi"


def test_transition_validates_against_fsm(store):
    job = _add(store)
    store.claim_next("w", now=1001.0)  # queued -> claimed
    store.transition(job.id, fsm.OPEN, "worker:w", now=1002.0)
    assert store.get(job.id).status == fsm.OPENING
    with pytest.raises(fsm.IllegalTransition):
        store.transition(job.id, fsm.SUBMIT, "worker:w", now=1003.0)


def test_review_gate_roundtrip_with_nonce(store):
    job = _add(store)
    store.claim_next("w", now=1001.0)
    store.transition(job.id, fsm.OPEN, "worker:w", now=1002.0)
    store.transition(job.id, fsm.FILL, "worker:w", now=1003.0)
    answers = [{"field_id": "f1", "value": "Vipul", "needs_human": False}]
    store.transition(job.id, fsm.REVIEW, "worker:w",
                     fields={"answers": answers, "nonce": "abc",
                             "wait_reason": "review"}, now=1004.0)
    parked = store.get(job.id)
    assert parked.status == fsm.NEEDS_REVIEW
    assert parked.answers == answers and parked.nonce == "abc"

    # phone approves with the right nonce -> ready
    out = store.resolve_gate(job.id, "abc", fsm.APPROVE, now=1005.0)
    assert out is not None and out.status == fsm.READY
    # a replay of the same tap is a no-op (nonce consumed)
    assert store.resolve_gate(job.id, "abc", fsm.APPROVE, now=1006.0) is None


def test_reconcile_requeues_crashed_auto_job_not_wait(store):
    job = _add(store)
    store.claim_next("w", lease_seconds=10.0, now=1000.0)  # lease expires at 1010
    # lease still valid: nothing reverts
    assert store.reconcile_leases(now=1005.0) == []
    # lease expired: AUTO state (claimed) reverts to queued
    assert store.reconcile_leases(now=1020.0) == [job.id]
    back = store.get(job.id)
    assert back.status == fsm.QUEUED and back.lease_owner is None
    # it can be claimed again
    assert store.claim_next("w2", now=1021.0) is not None


def test_reconcile_never_steals_a_wall_tap(store):
    job = _add(store)
    store.claim_next("w", lease_seconds=10.0, now=1000.0)
    store.transition(job.id, fsm.OPEN, "worker:w", now=1001.0)
    store.transition(job.id, fsm.WALL_EVENT[fsm.NEEDS_CAPTCHA], "worker:w",
                     fields={"nonce": "n1"}, now=1002.0)
    assert store.get(job.id).status == fsm.NEEDS_CAPTCHA
    # even long after any lease would expire, a WAIT job is never reverted
    assert store.reconcile_leases(now=99999.0) == []
    assert store.get(job.id).status == fsm.NEEDS_CAPTCHA


def test_recover_submitting_routes_to_needs_verify(store):
    job = _add(store)
    store.claim_next("w", now=1000.0)
    for ev in (fsm.OPEN, fsm.FILL, fsm.REVIEW):
        store.transition(job.id, ev, "worker:w", now=1001.0)
    store.transition(job.id, fsm.APPROVE, "phone", now=1002.0)
    store.transition(job.id, fsm.SUBMIT, "worker:w", now=1003.0)
    assert store.get(job.id).status == fsm.SUBMITTING
    # simulate a crash + restart recovery (same owner "w" reclaims its own submit)
    assert store.recover_submitting(owner="w", now=1004.0) == [job.id]
    recovered = store.get(job.id)
    assert recovered.status == fsm.NEEDS_VERIFY
    assert recovered.nonce  # a fresh nonce is minted so the phone can resolve it


def test_events_audit_trail_recorded(store):
    job = _add(store)
    store.claim_next("w", now=1001.0)
    evs = store.events(job.id)
    kinds = [e["event"] for e in evs]
    assert "ADD" in kinds and fsm.CLAIM in kinds


def test_cross_session_second_store_sees_same_db(store, tmp_path):
    """Two JobStore instances on the same file (two Claude sessions) coordinate:
    the second cannot claim what the first already holds."""
    _add(store)
    other = JobStore(store.path)
    try:
        got = store.claim_next("session-A", now=1001.0)
        assert got is not None
        assert other.claim_next("session-B", now=1002.0) is None
    finally:
        other.close()


def test_clear_all_empties_queue_and_allows_readd(store):
    # A job runs to a terminal state; re-adding the same URL is a dedup no-op
    # (the bug the clear button fixes). clear_all() wipes jobs + events so the
    # same link can be re-added and re-processed.
    job = _add(store)
    store.transition(job.id, fsm.CLAIM, "worker-A")   # create some event history
    assert len(store.list_jobs()) == 1
    assert store.events(job.id)                        # has events

    removed = store.clear_all()
    assert removed == 1
    assert store.list_jobs() == []                     # queue empty
    # the same URL/dedup_key can now be added again and is a fresh job
    again = _add(store)
    assert again.status == fsm.QUEUED
    assert len(store.list_jobs()) == 1
