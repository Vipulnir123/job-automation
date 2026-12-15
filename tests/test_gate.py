"""Tests for the human-approval gate seam (src/gate.py)."""
from __future__ import annotations

import pytest

from src import fsm
from src.gate import CliGate, Gate, ServiceGate
from src.jobstore import JobStore
from src.models import FieldAnswer


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "jobs.db"))
    yield s
    s.close()


def _seed_opening(store):
    """Create a job and move it to 'opening' (where the apply flow begins)."""
    job = store.add_job("https://jobs.lever.co/acme/abc", "lever:acme:abc", now=1000.0)
    store.claim_next("w", now=1001.0)                       # queued -> claimed
    store.transition(job.id, fsm.OPEN, "worker", now=1002.0)  # -> opening
    return job.id


# -- CliGate ------------------------------------------------------------
def test_cligate_satisfies_protocol():
    assert isinstance(CliGate(), Gate)


def test_cligate_review_delegates_to_human_loop(monkeypatch):
    from src import human_loop
    called = {}

    def fake_review(answers, *, threshold=0.75):
        called["yes"] = (answers, threshold)
        return human_loop.ReviewResult(approved=True, answers=answers)

    monkeypatch.setattr(human_loop, "review", fake_review)
    g = CliGate()
    ans = [FieldAnswer("f1", "x", 0.9, False)]
    res = g.review(ans, threshold=0.5)
    assert res.approved and called["yes"] == (ans, 0.5)


def test_cligate_wall_and_confirm(monkeypatch):
    g = CliGate()
    monkeypatch.setattr("builtins.input", lambda *a: "")       # Enter = continue
    assert g.wall("login", "sign in") is True
    monkeypatch.setattr("builtins.input", lambda *a: "skip")   # abort
    assert g.wall("login", "sign in") is False
    monkeypatch.setattr("builtins.input", lambda *a: "submit")
    assert g.confirm_submit() is True
    monkeypatch.setattr("builtins.input", lambda *a: "no")
    assert g.confirm_submit() is False


# -- ServiceGate --------------------------------------------------------
def test_servicegate_satisfies_protocol(store):
    assert isinstance(ServiceGate(store, 1), Gate)


def test_servicegate_review_approve_with_edits(store):
    jid = _seed_opening(store)
    edited = [{"field_id": "f1", "value": "EDITED", "needs_human": False,
               "confidence": 0.9, "label": "Name", "edited_by_human": True}]

    def auto(_):
        job = store.get(jid)
        if job.status == fsm.NEEDS_REVIEW and job.nonce:
            store.resolve_gate(jid, job.nonce, fsm.APPROVE, fields={"answers": edited})

    g = ServiceGate(store, jid, poll_s=0, sleep=auto)
    res = g.review([FieldAnswer("f1", "Vipul", 0.4, True, label="Name")])
    assert res.approved is True
    assert res.answers[0].value == "EDITED" and res.answers[0].edited_by_human
    assert store.get(jid).status == fsm.READY
    # filling was recorded on the way to needs_review
    assert any(e["to_st"] == fsm.FILLING for e in store.events(jid))


def test_servicegate_review_cancel(store):
    jid = _seed_opening(store)

    def auto(_):
        job = store.get(jid)
        if job.status == fsm.NEEDS_REVIEW and job.nonce:
            store.resolve_gate(jid, job.nonce, fsm.CANCEL)

    g = ServiceGate(store, jid, poll_s=0, sleep=auto)
    res = g.review([FieldAnswer("f1", "Vipul", 0.9, False)])
    assert res.approved is False
    assert store.get(jid).status == fsm.SKIPPED


def test_servicegate_wall_resume_returns_true(store):
    jid = _seed_opening(store)

    def auto(_):
        job = store.get(jid)
        if job.status == fsm.NEEDS_LOGIN and job.nonce:
            store.resolve_gate(jid, job.nonce, fsm.RESUME)

    g = ServiceGate(store, jid, poll_s=0, sleep=auto)
    assert g.wall("login", "sign in") is True
    assert store.get(jid).status == fsm.OPENING


def test_servicegate_wall_cancel_returns_false(store):
    jid = _seed_opening(store)

    def auto(_):
        job = store.get(jid)
        if job.status == fsm.NEEDS_CAPTCHA and job.nonce:
            store.resolve_gate(jid, job.nonce, fsm.CANCEL)

    g = ServiceGate(store, jid, poll_s=0, sleep=auto)
    assert g.wall("captcha", "solve it") is False
    assert store.get(jid).status == fsm.SKIPPED


def test_servicegate_submit_safety_sequence(store):
    """before_submit commits 'submitting' before the click; after_submit finalises."""
    jid = _seed_opening(store)
    # get to ready
    store.transition(jid, fsm.FILL, "w")
    store.transition(jid, fsm.REVIEW, "w", fields={"nonce": "n"})
    store.resolve_gate(jid, "n", fsm.APPROVE)
    g = ServiceGate(store, jid)
    assert g.confirm_submit() is True
    g.before_submit()
    assert store.get(jid).status == fsm.SUBMITTING   # committed BEFORE the click
    g.after_submit(True)
    assert store.get(jid).status == fsm.SUBMITTED


def test_servicegate_timeout_returns_still_waiting(store):
    jid = _seed_opening(store)
    # nobody ever resolves; timeout -> review returns not-approved, still parked
    g = ServiceGate(store, jid, poll_s=1, timeout_s=0, sleep=lambda *_: None)
    res = g.review([FieldAnswer("f1", "x", 0.9, False)])
    assert res.approved is False
    assert store.get(jid).status == fsm.NEEDS_REVIEW
