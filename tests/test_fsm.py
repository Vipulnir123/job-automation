"""Tests for the job lifecycle state machine (src/fsm.py)."""
from __future__ import annotations

import pytest

from src import fsm


def test_happy_path_mvp():
    # discovered -> matched -> queued -> claimed -> opening -> filling
    # -> needs_review -> ready -> submitting -> submitted
    s = fsm.DISCOVERED
    for ev in (fsm.MATCH, fsm.QUEUE, fsm.CLAIM, fsm.OPEN, fsm.FILL,
               fsm.REVIEW, fsm.APPROVE, fsm.SUBMIT, fsm.SUBMITTED_OK):
        s = fsm.next_state(s, ev)
    assert s == fsm.SUBMITTED
    assert fsm.is_terminal(s)


def test_illegal_transition_hard_fails():
    with pytest.raises(fsm.IllegalTransition):
        fsm.next_state(fsm.QUEUED, fsm.SUBMIT)      # can't submit from queued
    with pytest.raises(fsm.IllegalTransition):
        fsm.next_state(fsm.SUBMITTED, fsm.CLAIM)    # terminal is terminal


def test_can_matches_next_state():
    assert fsm.can(fsm.QUEUED, fsm.CLAIM)
    assert not fsm.can(fsm.QUEUED, fsm.SUBMIT)


@pytest.mark.parametrize("wall", sorted(fsm.WALL_STATES))
def test_walls_detected_and_resumed(wall):
    event = fsm.WALL_EVENT[wall]
    # detectable from both opening and filling
    assert fsm.next_state(fsm.OPENING, event) == wall
    assert fsm.next_state(fsm.FILLING, event) == wall
    # clearing a wall re-navigates (back to opening), never trusts a stale DOM
    assert fsm.next_state(wall, fsm.RESUME) == fsm.OPENING
    # wall states are WAIT states and a lease-expiry is a no-op (never steal a tap)
    assert fsm.is_wait(wall)
    assert fsm.next_state(wall, fsm.LEASE_EXPIRED) == wall


def test_submitting_crash_routes_to_needs_verify_not_resubmit():
    # The non-idempotent boundary: a crash in 'submitting' must NOT loop back to
    # submit; it goes to needs_verify for a human to confirm.
    assert fsm.next_state(fsm.SUBMITTING, fsm.CRASH_RECOVER) == fsm.NEEDS_VERIFY
    assert not fsm.can(fsm.SUBMITTING, fsm.SUBMIT)
    # from needs_verify the human either confirms it sent or retries
    assert fsm.next_state(fsm.NEEDS_VERIFY, fsm.CONFIRM_SENT) == fsm.SUBMITTED
    assert fsm.next_state(fsm.NEEDS_VERIFY, fsm.RETRY) == fsm.QUEUED


def test_lease_expiry_reverts_auto_states_to_queued():
    for st in (fsm.CLAIMED, fsm.OPENING, fsm.FILLING):
        assert fsm.next_state(st, fsm.LEASE_EXPIRED) == fsm.QUEUED
    # ready is re-submittable, so it stays ready
    assert fsm.next_state(fsm.READY, fsm.LEASE_EXPIRED) == fsm.READY


def test_failed_is_requeueable():
    assert fsm.next_state(fsm.FAILED, fsm.REQUEUE) == fsm.QUEUED
