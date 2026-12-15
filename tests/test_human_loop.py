"""Tests for src/human_loop.py and src/applicator._apply_always_ask."""
from __future__ import annotations

import builtins

import pytest

from src import human_loop
from src.applicator import _apply_always_ask
from src.human_loop import _flag, review
from src.models import FieldAnswer


def _ans(fid="f0", value="Alice", confidence=0.9, needs_human=False, label="Full name"):
    return FieldAnswer(
        field_id=fid, value=value, confidence=confidence,
        needs_human=needs_human, label=label, kind="text",
    )


# --------------------------------------------------------------------------
# _flag
# --------------------------------------------------------------------------
def test_flag_needs_human_wins_over_confidence():
    # needs_human=True must flag REVIEW even with high confidence.
    assert _flag(_ans(needs_human=True, confidence=0.99), 0.75) == "REVIEW"


def test_flag_low_confidence():
    assert _flag(_ans(needs_human=False, confidence=0.5), 0.75) == "LOW"


def test_flag_ok():
    assert _flag(_ans(needs_human=False, confidence=0.9), 0.75) == "ok"


def test_flag_at_threshold_is_ok():
    # confidence == threshold is not "low" (strict <).
    assert _flag(_ans(needs_human=False, confidence=0.75), 0.75) == "ok"


# --------------------------------------------------------------------------
# review() — drive the interactive loop via monkeypatched input()
# --------------------------------------------------------------------------
def _feed(monkeypatch, responses, default=None):
    """Drive input(). After `responses` is exhausted, return `default` forever
    (used to let review()'s loop fall through to a cancel instead of raising)."""
    it = iter(responses)

    def fake_input(*a, **k):
        try:
            return next(it)
        except StopIteration:
            if default is None:
                raise
            return default

    monkeypatch.setattr(builtins, "input", fake_input)


def test_review_immediate_approve(monkeypatch):
    answers = [_ans()]
    _feed(monkeypatch, ["a", "yes"])
    result = review(answers, threshold=0.75)
    assert result.approved is True
    assert result.answers is answers


def test_review_edit_then_approve(monkeypatch):
    # A blocking field (needs_human + blank) must be edited before approval.
    answers = [_ans(fid="f0", value="", needs_human=True, label="Expected salary")]
    _feed(monkeypatch, ["e f0", "120000", "a", "yes"])
    result = review(answers, threshold=0.75)
    assert result.approved is True
    assert answers[0].value == "120000"
    assert answers[0].edited_by_human is True
    assert answers[0].needs_human is False


def test_review_cancel(monkeypatch):
    answers = [_ans()]
    _feed(monkeypatch, ["q"])
    result = review(answers, threshold=0.75)
    assert result.approved is False


def test_review_blocks_approve_until_required_field_filled(monkeypatch):
    # First approve attempt is blocked (blank needs_human field); after editing,
    # the second approve succeeds.
    answers = [_ans(fid="f0", value="", needs_human=True, label="Notice period")]
    _feed(monkeypatch, ["a", "e f0", "30 days", "a", "yes"])
    result = review(answers, threshold=0.75)
    assert result.approved is True
    assert answers[0].value == "30 days"


# --------------------------------------------------------------------------
# I1 (RED): review() must hard-block approval of UNCONFIRMED sensitive fields —
# any answer with needs_human=True and not edited_by_human — even when the value
# is NON-blank. A new `c <id>` (confirm) command marks it reviewed without
# changing its value. These fail today (review approves a non-blank needs_human
# field, and there is no `c` command). See tests/FINDINGS.md.
# --------------------------------------------------------------------------
def test_review_blocks_approve_of_unconfirmed_nonblank_sensitive_field(monkeypatch):
    # Non-blank value but needs_human and not yet confirmed -> must NOT approve.
    answers = [_ans(fid="f0", value="Prefer not to say", needs_human=True, label="Gender")]
    # Try to approve immediately; once inputs run out, cancel so review() returns.
    _feed(monkeypatch, ["a", "yes"], default="q")
    result = review(answers, threshold=0.75)
    assert result.approved is False
    # The value must be left intact (never silently cleared/submitted).
    assert answers[0].value == "Prefer not to say"


def test_review_confirm_command_satisfies_gate_without_changing_value(monkeypatch):
    answers = [_ans(fid="f0", value="Prefer not to say", needs_human=True, label="Gender")]
    # Confirm the field (c <id>), then approve.
    _feed(monkeypatch, ["c f0", "a", "yes"], default="q")
    result = review(answers, threshold=0.75)
    assert result.approved is True
    assert answers[0].edited_by_human is True       # confirm marks it reviewed
    assert answers[0].value == "Prefer not to say"  # value unchanged by confirm


def test_review_edit_also_satisfies_gate_for_nonblank_sensitive_field(monkeypatch):
    # Editing a confirmed-needed non-blank field (changing its value) also
    # unblocks approval.
    answers = [_ans(fid="f0", value="Prefer not to say", needs_human=True, label="Gender")]
    _feed(monkeypatch, ["e f0", "Male", "a", "yes"], default="q")
    result = review(answers, threshold=0.75)
    assert result.approved is True
    assert answers[0].value == "Male"
    assert answers[0].edited_by_human is True


# --------------------------------------------------------------------------
# _apply_always_ask
# --------------------------------------------------------------------------
def test_always_ask_forces_needs_human_on_matching_label():
    answers = [
        _ans(fid="f0", label="Expected salary", needs_human=False),
        _ans(fid="f1", label="Full name", needs_human=False),
    ]
    _apply_always_ask(answers, ["salary"])
    assert answers[0].needs_human is True
    assert answers[1].needs_human is False


def test_always_ask_empty_topics_is_noop():
    answers = [_ans(fid="f0", label="Expected salary", needs_human=False)]
    _apply_always_ask(answers, [])
    assert answers[0].needs_human is False
