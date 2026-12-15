"""Regression tests for the confirmed findings from the Stage-1 adversarial review.

Each test here would have FAILED before the fix, so they lock the fixes in.
"""
from __future__ import annotations

import pytest

from src import fsm
from src.gate import ServiceGate
from src.jobstore import JobStore
from src.models import FieldAnswer

pytest.importorskip("fastapi.testclient")
from fastapi.testclient import TestClient  # noqa: E402
from dashboard.app import create_app  # noqa: E402


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "jobs.db"))
    yield s
    s.close()


def _to_submitting(store, owner="w"):
    job = store.add_job("https://jobs.lever.co/acme/x", "lever:acme:x")
    store.claim_next(owner)
    for ev in (fsm.OPEN, fsm.FILL, fsm.REVIEW):
        store.transition(job.id, ev, owner, fields={"nonce": "seed"})
    store.resolve_gate(job.id, "seed", fsm.APPROVE)
    store.transition(job.id, fsm.SUBMIT, owner)
    return job.id


# -- Finding #1/#5/#6: needs_verify must be resolvable from the dashboard --------
def test_needs_verify_resolvable_confirm_sent(tmp_path):
    path = str(tmp_path / "j.db")
    store = JobStore(path)
    jid = _to_submitting(store, owner="worker-1")
    store.recover_submitting(owner="worker-1")  # -> needs_verify + fresh nonce
    job = store.get(jid)
    assert job.status == fsm.NEEDS_VERIFY and job.nonce

    client = TestClient(create_app(path))
    r = client.post(f"/jobs/{jid}/resolve",
                    data={"nonce": job.nonce, "action": "confirm_sent"},
                    follow_redirects=False)
    assert r.status_code in (200, 303)
    assert store.get(jid).status == fsm.SUBMITTED
    store.close()


def test_needs_verify_retry_requeues(tmp_path):
    path = str(tmp_path / "j.db")
    store = JobStore(path)
    jid = _to_submitting(store, owner="worker-1")
    store.recover_submitting(owner="worker-1")
    job = store.get(jid)
    client = TestClient(create_app(path))
    client.post(f"/jobs/{jid}/resolve", data={"nonce": job.nonce, "action": "retry"},
                follow_redirects=False)
    assert store.get(jid).status == fsm.QUEUED
    store.close()


# -- Finding #9: recover must not hijack a peer's LIVE in-flight submit ----------
def test_recover_does_not_touch_peer_live_submit(store):
    jid = _to_submitting(store, owner="session-A")   # A holds a valid lease
    # Session B starts up and recovers ITS own crashed submits — must skip A's live one.
    assert store.recover_submitting(owner="session-B") == []
    assert store.get(jid).status == fsm.SUBMITTING    # untouched


def test_recover_handles_concurrent_illegal_transition(store):
    jid = _to_submitting(store, owner="w")
    assert store.recover_submitting(owner="w") == [jid]
    # a second recovery pass finds it already moved; must not raise
    assert store.recover_submitting(owner="w") == []


# -- Finding #2: the lease is heartbeated while a human is at a gate -------------
def test_gate_heartbeats_lease_during_review(store):
    job = store.add_job("u", "k", now=1000.0)
    store.claim_next("worker-1", lease_seconds=100.0, now=1000.0)  # lease -> 1100
    store.transition(job.id, fsm.OPEN, "worker-1", now=1000.0)
    before = store.get(job.id).lease_expires

    polls = {"n": 0}

    def auto(_):
        polls["n"] += 1
        j = store.get(job.id)
        if polls["n"] >= 2 and j.status == fsm.NEEDS_REVIEW and j.nonce:
            store.resolve_gate(job.id, j.nonce, fsm.APPROVE)

    g = ServiceGate(store, job.id, owner="worker-1", lease_seconds=100.0,
                    poll_s=0, sleep=auto)
    # heartbeat uses real time.time(); after the gate the lease must be extended
    # well past the original 1100 expiry (proving it was refreshed, not stolen-able).
    g.review([FieldAnswer("f1", "x", 0.9, False)])
    after = store.get(job.id).lease_expires
    assert after > before


# -- Finding #4/#7/#11: multi-step forms work in service mode --------------------
def test_multistep_service_two_review_rounds(store):
    job = store.add_job("u", "k")
    store.claim_next("w")
    store.transition(job.id, fsm.OPEN, "w")  # opening

    def auto(_):
        j = store.get(job.id)
        if j.status == fsm.NEEDS_REVIEW and j.nonce:
            store.resolve_gate(job.id, j.nonce, fsm.APPROVE)

    g = ServiceGate(store, job.id, poll_s=0, sleep=auto)
    r1 = g.review([FieldAnswer("f1", "a", 0.9, False)])   # opening->...->ready
    assert r1.approved and store.get(job.id).status == fsm.READY
    r2 = g.review([FieldAnswer("f2", "b", 0.9, False)])   # ready->...->ready (step 2)
    assert r2.approved and store.get(job.id).status == fsm.READY


# -- Finding #3: the dashboard token gates every route except /healthz -----------
def test_dashboard_token_required(tmp_path):
    path = str(tmp_path / "j.db")
    JobStore(path).close()
    client = TestClient(create_app(path, token="s3cret"))
    assert client.get("/healthz").status_code == 200          # exempt
    assert client.get("/state", headers={}).status_code == 401  # no token (no cookie yet)
    assert client.get("/state?token=wrong").status_code == 401
    assert client.get("/state?token=s3cret").status_code == 200  # sets cookie
    assert client.get("/state").status_code == 200              # cookie carries it


def test_dashboard_no_token_means_open(tmp_path):
    path = str(tmp_path / "j.db")
    JobStore(path).close()
    client = TestClient(create_app(path))  # token=None (tests) -> no auth
    assert client.get("/state").status_code == 200
