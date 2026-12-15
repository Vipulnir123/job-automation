"""End-to-end MVP loop: worker + ServiceGate + dashboard HTTP, no browser/Claude.

Proves the core promise: the worker parks a job at the review gate, the phone
(the dashboard POST) approves it, and the worker resumes and reaches 'submitted'.
Uses a fake applicator that drives the REAL ServiceGate exactly as the real
applicator does, a fake browser, and the REAL FastAPI dashboard over the SAME
SQLite file (separate connections per thread, which WAL supports).
"""
from __future__ import annotations

import threading
import time

import pytest

from src import fsm
from src.gate import ServiceGate
from src.jobstore import JobStore
from src.models import FieldAnswer
from src.worker import Worker

fastapi_testclient = pytest.importorskip("fastapi.testclient")
from fastapi.testclient import TestClient  # noqa: E402
from dashboard.app import create_app  # noqa: E402


class FakeBrowser:
    def start(self):
        return self

    def close(self):
        pass


class RealFlowFakeApplicator:
    """Calls the gate exactly like the real Applicator.apply, minus the browser."""

    def apply(self, browser, url, *, dry_run=False, gate=None, detect_walls=False,
              email_assist=None):
        answers = [FieldAnswer("f1", "Vipul Nirmalkar", 0.4, True, label="Full name")]
        res = gate.review(answers)
        if not res.approved:
            return False
        if dry_run:
            return True
        if not gate.confirm_submit():
            return False
        gate.before_submit()      # commits 'submitting' before the (fake) click
        gate.after_submit(True)   # finalises 'submitted'
        return True


def test_phone_approves_and_worker_submits(tmp_path):
    path = str(tmp_path / "jobs.db")
    seed = JobStore(path)
    job = seed.add_job("https://jobs.lever.co/acme/backend", "lever:acme:backend")
    jid = job.id

    client = TestClient(create_app(path))

    def run_worker():
        wstore = JobStore(path)
        w = Worker(
            wstore, settings=object(), secrets={}, dry_run=False,
            applicator=RealFlowFakeApplicator(),
            browser_factory=lambda: FakeBrowser().start(),
            gate_factory=lambda j: ServiceGate(wstore, j, poll_s=0.02),
        )
        w.run_once()
        wstore.close()

    t = threading.Thread(target=run_worker)
    t.start()
    try:
        # wait for the worker to park the job at the review gate
        deadline = time.time() + 5
        while time.time() < deadline:
            j = seed.get(jid)
            if j.status == fsm.NEEDS_REVIEW and j.nonce:
                break
            time.sleep(0.02)
        parked = seed.get(jid)
        assert parked.status == fsm.NEEDS_REVIEW, f"stuck at {parked.status}"

        # the "phone" approves via the real dashboard endpoint
        r = client.post(f"/jobs/{jid}/resolve",
                        data={"nonce": parked.nonce, "action": "approve"},
                        follow_redirects=False)
        assert r.status_code in (200, 303)
    finally:
        t.join(timeout=5)

    assert not t.is_alive(), "worker thread did not finish"
    assert seed.get(jid).status == fsm.SUBMITTED
    seed.close()


def test_dashboard_add_job_then_worker_can_claim_it(tmp_path):
    path = str(tmp_path / "jobs.db")
    client = TestClient(create_app(path))
    r = client.post("/jobs", data={"url": "https://boards.greenhouse.io/acme/jobs/42"},
                    follow_redirects=False)
    assert r.status_code in (200, 303)
    state = client.get("/state").json()
    assert len(state["jobs"]) == 1

    wstore = JobStore(path)
    claimed = wstore.claim_next("worker-1")
    assert claimed is not None and claimed.status == fsm.CLAIMED
    wstore.close()
