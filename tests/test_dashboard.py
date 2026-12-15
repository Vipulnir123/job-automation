"""Tests for the phone dashboard (dashboard/app.py).

We drive the FastAPI app with TestClient and seed data by constructing a
JobStore on the same sqlite file the app opens per request (WAL, so a separate
connection sees committed rows).
"""
from __future__ import annotations

import pathlib
import sys

from fastapi.testclient import TestClient

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dashboard.app import _dedup_key, create_app  # noqa: E402
from src import fsm  # noqa: E402
from src.jobstore import JobStore  # noqa: E402


def _client(tmp_path) -> tuple[TestClient, str]:
    db = str(tmp_path / "jobs.db")
    return TestClient(create_app(db)), db


def _needs_review_job(db: str, nonce: str = "n1"):
    """Seed a job parked in needs_review with one proposed answer."""
    store = JobStore(db)
    try:
        job = store.add_job("https://boards.greenhouse.io/acme/jobs/42", "k-review",
                             platform="greenhouse")
        store.claim_next("worker-test")           # queued -> claimed
        store.transition(job.id, fsm.OPEN, "worker-test")   # -> opening
        store.transition(job.id, fsm.FILL, "worker-test")   # -> filling
        store.transition(
            job.id, fsm.REVIEW, "worker-test",
            fields={
                "answers": [
                    {"field_id": "why", "label": "Why this role?",
                     "value": "I love it", "confidence": 0.4,
                     "needs_human": True, "edited_by_human": False},
                    {"field_id": "name", "label": "Full name",
                     "value": "Vipul", "confidence": 0.99,
                     "needs_human": False, "edited_by_human": False},
                ],
                "nonce": nonce,
                "wait_reason": "review",
            },
        )
        return store.get(job.id)
    finally:
        store.close()


def _wall_job(db: str, nonce: str = "w1"):
    """Seed a job parked in a wall state (needs_captcha)."""
    store = JobStore(db)
    try:
        job = store.add_job("https://jobs.lever.co/acme/99", "k-wall", platform="lever")
        store.claim_next("worker-test")                     # -> claimed
        store.transition(job.id, fsm.OPEN, "worker-test")   # -> opening
        store.transition(
            job.id, fsm.WALL_EVENT[fsm.NEEDS_CAPTCHA], "worker-test",
            fields={"nonce": nonce, "wait_reason": "captcha",
                    "wait_prompt": "Solve the captcha in the open window."},
        )
        return store.get(job.id)
    finally:
        store.close()


def test_healthz(tmp_path):
    client, _ = _client(tmp_path)
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_index_empty(tmp_path):
    client, _ = _client(tmp_path)
    r = client.get("/")
    assert r.status_code == 200
    assert "Job Dashboard" in r.text


def test_dedup_key_format():
    key = _dedup_key("https://Boards.Greenhouse.io/acme/jobs/42/?src=x#frag",
                     "greenhouse")
    assert key == "greenhouse:boards.greenhouse.io/acme/jobs/42"


def test_post_jobs_adds_and_appears_in_state(tmp_path):
    client, _ = _client(tmp_path)
    r = client.post("/jobs", data={"url": "https://jobs.lever.co/acme/1"},
                    follow_redirects=False)
    assert r.status_code == 303
    snap = client.get("/state").json()
    assert len(snap["jobs"]) == 1
    job = snap["jobs"][0]
    assert job["url"] == "https://jobs.lever.co/acme/1"
    assert job["platform"] == "lever"
    assert job["status"] == fsm.QUEUED


def test_needs_review_shows_on_index_and_detail(tmp_path):
    client, db = _client(tmp_path)
    job = _needs_review_job(db)
    # index: appears in the "Needs you" section
    r = client.get("/")
    assert "Needs you" in r.text
    assert fsm.NEEDS_REVIEW in r.text
    # detail: editable cards for each answer
    d = client.get(f"/jobs/{job.id}")
    assert d.status_code == 200
    assert 'name="answer_why"' in d.text
    assert 'name="answer_name"' in d.text
    assert "Approve &amp; Submit" in d.text


def test_approve_moves_to_ready_and_records_edit(tmp_path):
    client, db = _client(tmp_path)
    job = _needs_review_job(db, nonce="n1")
    r = client.post(
        f"/jobs/{job.id}/resolve",
        data={"action": "approve", "nonce": "n1",
              "answer_why": "Edited reason", "answer_name": "Vipul"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    store = JobStore(db)
    try:
        updated = store.get(job.id)
    finally:
        store.close()
    assert updated.status == fsm.READY
    by_id = {a["field_id"]: a for a in updated.answers}
    assert by_id["why"]["value"] == "Edited reason"
    assert by_id["why"]["edited_by_human"] is True
    # unchanged answer keeps its edited flag false
    assert by_id["name"]["edited_by_human"] is False
    # nonce consumed
    assert updated.nonce is None


def test_replayed_approve_is_safe_noop(tmp_path):
    client, db = _client(tmp_path)
    job = _needs_review_job(db, nonce="n1")
    first = client.post(f"/jobs/{job.id}/resolve",
                        data={"action": "approve", "nonce": "n1",
                              "answer_why": "I love it", "answer_name": "Vipul"},
                        follow_redirects=False)
    assert first.status_code == 303
    # replay the same nonce: must not blow up and must not change state
    second = client.post(f"/jobs/{job.id}/resolve",
                         data={"action": "approve", "nonce": "n1"},
                         follow_redirects=False)
    assert second.status_code == 303
    store = JobStore(db)
    try:
        updated = store.get(job.id)
    finally:
        store.close()
    assert updated.status == fsm.READY  # still ready; the replay did nothing


def test_wall_done_resumes_to_opening(tmp_path):
    client, db = _client(tmp_path)
    job = _wall_job(db, nonce="w1")
    assert job.status == fsm.NEEDS_CAPTCHA
    d = client.get(f"/jobs/{job.id}")
    assert "Done &mdash; I cleared it" in d.text
    r = client.post(f"/jobs/{job.id}/resolve",
                    data={"action": "done", "nonce": "w1"},
                    follow_redirects=False)
    assert r.status_code == 303
    store = JobStore(db)
    try:
        updated = store.get(job.id)
    finally:
        store.close()
    assert updated.status == fsm.OPENING
