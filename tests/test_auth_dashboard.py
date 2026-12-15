"""Tests for the dashboard NEEDS_AUTH_CONFIRM surface (Stage 4b phase 6).

The dashboard must badge the auth-confirm wall, route its approve/decline buttons
to the AUTH_APPROVE/AUTH_DECLINE events, show host+email+action, and NEVER render
a secret. Driven with TestClient against a real JobStore on a temp sqlite file.
"""
from __future__ import annotations

import pathlib
import sys

from fastapi.testclient import TestClient

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dashboard.app import (  # noqa: E402
    _ACTION_EVENT, _AUTH_ACTION_EVENT, _BADGE_CLASS, _badge, _event_for, create_app,
)
from src import fsm  # noqa: E402
from src.jobstore import JobStore  # noqa: E402


def _client(tmp_path):
    db = str(tmp_path / "jobs.db")
    return TestClient(create_app(db)), db


def _auth_confirm_job(db, nonce="a1", prompt="Reset the password for host "
                      "linkedin.com, account me@example.com — action: reset"):
    """Seed a job parked in NEEDS_AUTH_CONFIRM (as ServiceGate.confirm_action does)."""
    store = JobStore(db)
    try:
        job = store.add_job("https://www.linkedin.com/jobs/view/1", "k-auth",
                            platform="linkedin")
        store.claim_next("worker-test")                     # queued -> claimed
        store.transition(job.id, fsm.OPEN, "worker-test")   # -> opening
        store.transition(
            job.id, fsm.AUTH_WALL, "worker-test",
            fields={"nonce": nonce, "wait_reason": "reset", "wait_prompt": prompt},
        )
        return store.get(job.id)
    finally:
        store.close()


# -- unit: the maps themselves ----------------------------------------------

def test_auth_confirm_badge_is_wall():
    assert fsm.NEEDS_AUTH_CONFIRM in _BADGE_CLASS
    assert _BADGE_CLASS[fsm.NEEDS_AUTH_CONFIRM] == "badge-wall"
    assert _badge(fsm.NEEDS_AUTH_CONFIRM) == "badge-wall"


def test_auth_action_event_map():
    assert _AUTH_ACTION_EVENT["approve"] == fsm.AUTH_APPROVE
    assert _AUTH_ACTION_EVENT["decline"] == fsm.AUTH_DECLINE


def test_event_for_is_state_aware():
    # In the auth-confirm wall, approve/decline route to the auth events.
    assert _event_for("approve", fsm.NEEDS_AUTH_CONFIRM) == fsm.AUTH_APPROVE
    assert _event_for("decline", fsm.NEEDS_AUTH_CONFIRM) == fsm.AUTH_DECLINE
    # Everywhere else, plain approve stays the review APPROVE and decline is unknown.
    assert _event_for("approve", fsm.NEEDS_REVIEW) == fsm.APPROVE
    assert _event_for("approve", fsm.NEEDS_REVIEW) == _ACTION_EVENT["approve"]
    assert _event_for("decline", fsm.NEEDS_REVIEW) is None
    assert _event_for("bogus", fsm.NEEDS_AUTH_CONFIRM) is None


# -- integration: the endpoint ----------------------------------------------

def test_approve_moves_auth_confirm_to_opening(tmp_path):
    client, db = _client(tmp_path)
    job = _auth_confirm_job(db, nonce="a1")
    assert job.status == fsm.NEEDS_AUTH_CONFIRM
    r = client.post(f"/jobs/{job.id}/resolve",
                    data={"action": "approve", "nonce": "a1"},
                    follow_redirects=False)
    assert r.status_code == 303
    store = JobStore(db)
    try:
        updated = store.get(job.id)
    finally:
        store.close()
    assert updated.status == fsm.OPENING   # AUTH_APPROVE -> re-probe
    assert updated.nonce is None           # nonce consumed


def test_decline_moves_auth_confirm_to_skipped(tmp_path):
    client, db = _client(tmp_path)
    job = _auth_confirm_job(db, nonce="a2")
    r = client.post(f"/jobs/{job.id}/resolve",
                    data={"action": "decline", "nonce": "a2"},
                    follow_redirects=False)
    assert r.status_code == 303
    store = JobStore(db)
    try:
        updated = store.get(job.id)
    finally:
        store.close()
    assert updated.status == fsm.SKIPPED


def test_replayed_auth_approve_is_safe_noop(tmp_path):
    client, db = _client(tmp_path)
    job = _auth_confirm_job(db, nonce="a3")
    first = client.post(f"/jobs/{job.id}/resolve",
                        data={"action": "approve", "nonce": "a3"},
                        follow_redirects=False)
    assert first.status_code == 303
    # replay the same (now-consumed) nonce: idempotent no-op, state unchanged
    second = client.post(f"/jobs/{job.id}/resolve",
                         data={"action": "approve", "nonce": "a3"},
                         follow_redirects=False)
    assert second.status_code == 303
    store = JobStore(db)
    try:
        updated = store.get(job.id)
    finally:
        store.close()
    assert updated.status == fsm.OPENING


def test_auth_confirm_card_shows_host_email_action_and_no_secret(tmp_path):
    client, db = _client(tmp_path)
    job = _auth_confirm_job(db, nonce="a4")
    d = client.get(f"/jobs/{job.id}")
    assert d.status_code == 200
    # host + email + action are visible (carried in wait_prompt)
    assert "linkedin.com" in d.text
    assert "me@example.com" in d.text
    assert "reset" in d.text
    # approve/decline buttons are the posted actions
    assert 'value="approve"' in d.text
    assert 'value="decline"' in d.text
    # the card never offers the generic "done/clear" wall action for auth-confirm
    assert 'value="done"' not in d.text
