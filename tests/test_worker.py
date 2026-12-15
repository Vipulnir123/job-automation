"""Tests for the orchestration worker (src/worker.py).

Uses fake browser + fake applicator so no real Chrome or Claude call is made;
the fake applicator drives the JobStore the way the real flow would, so we test
the worker's responsibilities: claim, the OPEN transition, and final settling.
"""
from __future__ import annotations

import pytest

from src import fsm
from src.jobstore import JobStore
from src.worker import Worker


class FakeBrowser:
    def __init__(self):
        self.closed = False

    def start(self):
        return self

    def close(self):
        self.closed = True


class FakeApplicator:
    """Drives the store toward a scripted outcome, mimicking the real flow."""

    def __init__(self, store, outcome):
        self.store = store
        self.outcome = outcome
        self.calls = []

    def apply(self, browser, url, *, dry_run=False, gate=None, detect_walls=False,
              email_assist=None):
        self.calls.append(url)
        jid = gate.job_id  # ServiceGate carries the job id; our gate_factory supplies it
        s = self.store
        if self.outcome == "raise":
            raise RuntimeError("boom in adapter")
        # opening -> filling -> needs_review -> (approve) ready
        s.transition(jid, fsm.FILL, "w")
        s.transition(jid, fsm.REVIEW, "w", fields={"nonce": "n"})
        if self.outcome == "cancel":
            s.resolve_gate(jid, "n", fsm.CANCEL)
            return False
        s.resolve_gate(jid, "n", fsm.APPROVE)
        if dry_run:
            return True  # ready, intentionally not submitted
        s.transition(jid, fsm.SUBMIT, "w")
        s.transition(jid, fsm.SUBMITTED_OK, "w")
        return True


class _GateStub:
    def __init__(self, jid):
        self.job_id = jid


def _make_worker(store, outcome, *, dry_run=False):
    browser = FakeBrowser()
    app = FakeApplicator(store, outcome)
    w = Worker(store, settings=object(), secrets={}, dry_run=dry_run,
               applicator=app, browser_factory=lambda: browser.start(),
               gate_factory=lambda jid: _GateStub(jid))
    return w, browser, app


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "jobs.db"))
    yield s
    s.close()


def test_run_once_empty_queue_returns_false(store):
    w, *_ = _make_worker(store, "ok")
    assert w.run_once() is False


def test_run_once_success_reaches_submitted(store):
    store.add_job("https://jobs.lever.co/acme/abc", "lever:acme:abc", now=1000.0)
    w, browser, app = _make_worker(store, "ok")
    assert w.run_once() is True
    job = store.list_jobs()[0]
    assert job.status == fsm.SUBMITTED
    assert app.calls == ["https://jobs.lever.co/acme/abc"]
    assert browser.closed is True
    # OPEN was recorded by the worker before handing off to the applicator
    assert any(e["event"] == fsm.OPEN for e in store.events(job.id))


def test_dry_run_leaves_job_ready(store):
    store.add_job("u", "k", now=1000.0)
    w, *_ = _make_worker(store, "ok", dry_run=True)
    w.run_once()
    assert store.list_jobs()[0].status == fsm.READY


def test_build_email_assist_wires_reset_senders(store):
    # auth.reset_senders (and gmail.verify_senders) are parsed and passed through to
    # the EmailAssist the worker builds, so reset_senders is a live knob end-to-end.
    from types import SimpleNamespace
    settings = SimpleNamespace(
        gmail={"verify_senders": ["verify.com"]},
        auth={"enabled": False, "reset_senders": ["reset-mailer.com", " "]},
    )
    w = Worker(store, settings=settings, secrets={}, dry_run=True,
               applicator=FakeApplicator(store, "ok"),
               browser_factory=lambda: FakeBrowser().start(),
               gate_factory=lambda jid: _GateStub(jid))
    assert w.email_assist.senders == ("verify.com",)
    assert w.email_assist.reset_senders == ("reset-mailer.com",)


def test_cancel_leaves_job_skipped(store):
    store.add_job("u", "k", now=1000.0)
    w, *_ = _make_worker(store, "cancel")
    w.run_once()
    assert store.list_jobs()[0].status == fsm.SKIPPED


def test_exception_marks_failed_and_propagates(store):
    store.add_job("u", "k", now=1000.0)
    w, browser, _ = _make_worker(store, "raise")
    with pytest.raises(RuntimeError):
        w.run_once()
    assert store.list_jobs()[0].status == fsm.FAILED
    assert browser.closed is True  # browser closed even on failure


def test_run_forever_contains_failure_and_stops(store):
    store.add_job("u1", "k1", now=1000.0)
    w, *_ = _make_worker(store, "raise")
    # stop after a couple of iterations; the raising job must not kill the loop
    ticks = {"n": 0}

    def stop():
        ticks["n"] += 1
        return ticks["n"] > 3

    w.run_forever(idle_sleep=0, stop=stop, sleep=lambda *_: None)
    assert store.list_jobs()[0].status == fsm.FAILED


def test_recover_routes_submitting_to_needs_verify(store):
    job = store.add_job("u", "k", now=1000.0)
    store.claim_next("w", now=1001.0)
    for ev in (fsm.OPEN, fsm.FILL, fsm.REVIEW):
        store.transition(job.id, ev, "w", now=1001.0)
    store.transition(job.id, fsm.APPROVE, "phone", now=1002.0)
    store.transition(job.id, fsm.SUBMIT, "w", now=1003.0)
    w, *_ = _make_worker(store, "ok")
    w.recover()
    assert store.get(job.id).status == fsm.NEEDS_VERIFY
