"""Tests for Gate.confirm_action (src/gate.py): the CLI y/n path and the
ServiceGate NEEDS_AUTH_CONFIRM wall path."""
from __future__ import annotations

import pytest

from src import fsm
from src.gate import CliGate, Gate, ServiceGate
from src.jobstore import JobStore


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "jobs.db"))
    yield s
    s.close()


def _seed_opening(store):
    job = store.add_job("https://acme.com/apply", "acme:1", now=1000.0)
    store.claim_next("w", now=1001.0)
    store.transition(job.id, fsm.OPEN, "worker", now=1002.0)
    return job.id


# -- CliGate ----------------------------------------------------------------
def test_cligate_still_satisfies_protocol_with_confirm_action():
    assert isinstance(CliGate(), Gate)


def test_cligate_confirm_action_yes_no(monkeypatch):
    g = CliGate()
    monkeypatch.setattr("builtins.input", lambda *a: "y")
    assert g.confirm_action("reset", "approve reset?") is True
    monkeypatch.setattr("builtins.input", lambda *a: "")
    assert g.confirm_action("reset", "approve reset?") is False
    monkeypatch.setattr("builtins.input", lambda *a: "nope")
    assert g.confirm_action("create", "approve create?") is False


# -- ServiceGate ------------------------------------------------------------
def test_servicegate_confirm_action_approve_returns_true(store):
    jid = _seed_opening(store)

    def auto(_):
        job = store.get(jid)
        if job.status == fsm.NEEDS_AUTH_CONFIRM and job.nonce:
            store.resolve_gate(jid, job.nonce, fsm.AUTH_APPROVE)

    g = ServiceGate(store, jid, poll_s=0, sleep=auto)
    assert g.confirm_action("reset", "approve the reset") is True
    assert store.get(jid).status == fsm.OPENING


def test_servicegate_confirm_action_decline_returns_false(store):
    jid = _seed_opening(store)

    def auto(_):
        job = store.get(jid)
        if job.status == fsm.NEEDS_AUTH_CONFIRM and job.nonce:
            store.resolve_gate(jid, job.nonce, fsm.AUTH_DECLINE)

    g = ServiceGate(store, jid, poll_s=0, sleep=auto)
    assert g.confirm_action("create", "approve the create") is False
    assert store.get(jid).status == fsm.SKIPPED


def test_servicegate_confirm_action_timeout_returns_false(store):
    jid = _seed_opening(store)
    g = ServiceGate(store, jid, poll_s=1, timeout_s=0, sleep=lambda *_: None)
    assert g.confirm_action("reset", "nobody taps") is False
    assert store.get(jid).status == fsm.NEEDS_AUTH_CONFIRM   # still parked
