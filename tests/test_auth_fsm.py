"""Tests for the Stage 4b NEEDS_AUTH_CONFIRM state and its transitions."""
from __future__ import annotations

import pytest

from src import fsm


def test_needs_auth_confirm_is_a_wall_and_wait_state():
    assert fsm.NEEDS_AUTH_CONFIRM in fsm.WALL_STATES
    assert fsm.NEEDS_AUTH_CONFIRM in fsm.WAIT_STATES
    assert fsm.is_wait(fsm.NEEDS_AUTH_CONFIRM)


def test_opening_to_auth_confirm_and_approve_back_to_opening():
    assert fsm.next_state(fsm.OPENING, fsm.AUTH_WALL) == fsm.NEEDS_AUTH_CONFIRM
    assert fsm.next_state(fsm.NEEDS_AUTH_CONFIRM, fsm.AUTH_APPROVE) == fsm.OPENING


def test_auth_confirm_decline_and_cancel_skip():
    assert fsm.next_state(fsm.NEEDS_AUTH_CONFIRM, fsm.AUTH_DECLINE) == fsm.SKIPPED
    assert fsm.next_state(fsm.NEEDS_AUTH_CONFIRM, fsm.CANCEL) == fsm.SKIPPED


def test_auth_confirm_lease_expiry_is_a_noop():
    # Never steal a slow human/auto tap: a lease-expiry leaves it parked.
    assert fsm.next_state(fsm.NEEDS_AUTH_CONFIRM, fsm.LEASE_EXPIRED) == fsm.NEEDS_AUTH_CONFIRM


def test_illegal_auth_transitions_still_hard_fail():
    with pytest.raises(fsm.IllegalTransition):
        fsm.next_state(fsm.QUEUED, fsm.AUTH_WALL)          # can't auth-wall from queued
    with pytest.raises(fsm.IllegalTransition):
        fsm.next_state(fsm.NEEDS_AUTH_CONFIRM, fsm.SUBMIT)  # can't submit from the gate
