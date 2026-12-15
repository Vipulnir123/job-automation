"""Tests for src/gmail_otp.py :: _CODE_RE — OTP extraction regex."""
from __future__ import annotations

import pytest

from src.gmail_otp import _CODE_RE


def _code(text):
    m = _CODE_RE.search(text)
    return m.group(1) if m else None


@pytest.mark.parametrize(
    "body,expected",
    [
        ("Your code is 482913", "482913"),
        ("123456 is your LinkedIn verification code", "123456"),
        ("Use 4821 to sign in.", "4821"),
        ("Verification code: 90871234 (expires in 10 minutes)", "90871234"),
    ],
)
def test_extracts_code(body, expected):
    assert _code(body) == expected


@pytest.mark.parametrize(
    "body",
    [
        "Please verify your account to continue.",   # no digits at all
        "Welcome aboard! Your journey starts now.",   # no digits
        "Call us at 5551234567 for help.",            # 10-digit run -> no 4-8 match
        "Gate 404 opens at dawn.",                    # only a 3-digit number
    ],
)
def test_ignores_non_codes(body):
    assert _code(body) is None


# --------------------------------------------------------------------------
# I4 (RED): extract_code() must prefer a keyword-adjacent / standalone-6-digit
# code over earlier unrelated numbers. The function does not exist yet, so these
# fail with ImportError until src/gmail_otp.extract_code is implemented.
# Imported lazily inside each test so the module (and the _CODE_RE tests above)
# still import cleanly. See tests/FINDINGS.md.
# --------------------------------------------------------------------------
def _extract_code(text):
    from src.gmail_otp import extract_code  # noqa: PLC0415 — intentionally lazy

    return extract_code(text)


@pytest.mark.parametrize(
    "body,expected",
    [
        # Earlier numbers (order 2026, total 1200) must be ignored in favour of
        # the digit run next to "verification code".
        ("Your order 2026 total was 1200. Your verification code is 482913.", "482913"),
        ("123456 is your LinkedIn verification code", "123456"),
        ("Use passcode 7788 to continue", "7788"),
    ],
)
def test_extract_code_prefers_keyword_or_sixdigit(body, expected):
    assert _extract_code(body) == expected


def test_extract_code_returns_none_for_phone_without_keyword():
    assert _extract_code("No code here, call 9876543210") is None
