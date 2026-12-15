"""Tests for src/gmail_links.py — URL/verification extraction + a fake Gmail service.

Hermetic: no network, no OAuth. The FakeService mirrors the chained Gmail API
shape (service.users().messages().list(...).execute() /
.get(...).execute()) so GmailLinkReader(service=fake) never touches real OAuth.
"""
from __future__ import annotations

import base64
import time

import pytest

from src.gmail_links import (
    GmailLinkReader,
    LinkHit,
    extract_urls,
    is_reset_url,
    is_verification_url,
)


# --------------------------------------------------------------------------
# extract_urls — PURE
# --------------------------------------------------------------------------
def test_extract_urls_plain_text():
    text = "Click https://example.com/verify?token=abc to confirm."
    assert extract_urls(text) == ["https://example.com/verify?token=abc"]


def test_extract_urls_html_href():
    html = '<a href="https://example.com/confirm?id=9">Confirm</a>'
    assert extract_urls(html) == ["https://example.com/confirm?id=9"]


def test_extract_urls_single_quote_href():
    html = "<a href='https://example.com/reset'>reset</a>"
    assert extract_urls(html) == ["https://example.com/reset"]


def test_extract_urls_dedup_preserves_order():
    text = (
        "First https://a.com/one then https://b.com/two "
        "then https://a.com/one again"
    )
    assert extract_urls(text) == ["https://a.com/one", "https://b.com/two"]


def test_extract_urls_trims_trailing_punctuation():
    text = "Go to https://example.com/verify?token=abc."
    assert extract_urls(text) == ["https://example.com/verify?token=abc"]


def test_extract_urls_trims_angle_brackets():
    text = "Link: <https://example.com/activate>"
    assert extract_urls(text) == ["https://example.com/activate"]


def test_extract_urls_empty():
    assert extract_urls("") == []


# --------------------------------------------------------------------------
# is_verification_url — PURE
# --------------------------------------------------------------------------
def test_is_verification_url_positive():
    assert is_verification_url("https://example.com/verify?token=abc") is True


def test_is_verification_url_negative():
    assert is_verification_url("https://example.com/jobs/5") is False


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/confirm-email",
        "https://x.com/account/activate/9",
        "https://x.com/password/reset?t=1",
        "https://x.com/auth/magic-link?token=z",
        "https://x.com/confirmation/9",
        "https://x.com/VALIDATE/EMAIL",  # case-insensitive
    ],
)
def test_is_verification_url_tokens(url):
    assert is_verification_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/jobs/5",
        "https://x.com/signup/finish",          # 'signup' alone is too broad now
        "https://x.com/account/deactivate",     # must NOT match 'activate'
        "https://news.x.com/campaign?token=z",   # bare 'token=' no longer qualifies
        "https://x.com/u/unsubscribe?verify=1",  # benign action wins even with 'verify'
        "https://x.com/email-preferences/confirm",  # preferences = benign
        "https://x.com/view-in-browser",
    ],
)
def test_is_verification_url_rejects_benign_and_lookalikes(url):
    assert is_verification_url(url) is False


# --------------------------------------------------------------------------
# Fake Gmail service (mirrors the chained API shape used by gmail_otp)
# --------------------------------------------------------------------------
def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def _make_message(msg_id, body, internal_ms, sender="", subject=""):
    return {
        "id": msg_id,
        "internalDate": str(internal_ms),
        "snippet": "",
        "payload": {
            "headers": [
                {"name": "From", "value": sender},
                {"name": "Subject", "value": subject},
            ],
            "body": {"data": _b64(body)},
            "parts": [],
        },
    }


class _Messages:
    def __init__(self, store):
        self._store = store  # {id: message_dict}
        self._pending = None

    def list(self, userId=None, q=None, maxResults=None):
        ids = list(self._store.keys())[: (maxResults or len(self._store))]
        self._pending = {"messages": [{"id": i} for i in ids]}
        return self

    def get(self, userId=None, id=None, format=None, metadataHeaders=None):
        # Same stored message serves both the metadata and full fetch.
        self._pending = self._store[id]
        return self

    def execute(self):
        return self._pending


class _Users:
    def __init__(self, store):
        self._messages = _Messages(store)

    def messages(self):
        return self._messages


class FakeService:
    def __init__(self, store):
        self._users = _Users(store)

    def users(self):
        return self._users


# --------------------------------------------------------------------------
# GmailLinkReader.verification_links
# --------------------------------------------------------------------------
def test_verification_links_returns_hit_with_message_id():
    now = time.time()
    now_ms = int(now * 1000)
    store = {
        "m1": _make_message(
            "m1",
            'Please <a href="https://site.com/verify?token=abc">confirm</a>.',
            now_ms,
            sender="noreply@site.com",
            subject="Confirm your email",
        ),
    }
    reader = GmailLinkReader(service=FakeService(store))
    hits = reader.verification_links(since_epoch=now)

    assert len(hits) == 1
    hit = hits[0]
    assert isinstance(hit, LinkHit)
    assert hit.url == "https://site.com/verify?token=abc"
    assert hit.message_id == "m1"
    assert hit.sender == "noreply@site.com"
    assert hit.subject == "Confirm your email"


def test_verification_links_skips_non_verification_urls():
    now = time.time()
    now_ms = int(now * 1000)
    store = {
        "m1": _make_message(
            "m1",
            "See your application at https://site.com/jobs/5",
            now_ms,
        ),
    }
    reader = GmailLinkReader(service=FakeService(store))
    assert reader.verification_links(since_epoch=now) == []


def test_verification_links_skips_too_old_messages():
    now = time.time()
    now_ms = int(now * 1000)
    old_ms = int((now - 3600) * 1000)  # an hour before `since`
    store = {
        "old": _make_message(
            "old",
            "https://site.com/verify?token=stale",
            old_ms,
        ),
        "fresh": _make_message(
            "fresh",
            "https://site.com/verify?token=fresh",
            now_ms,
        ),
    }
    reader = GmailLinkReader(service=FakeService(store))
    hits = reader.verification_links(since_epoch=now)

    assert [h.message_id for h in hits] == ["fresh"]
    assert hits[0].url == "https://site.com/verify?token=fresh"


# --------------------------------------------------------------------------
# GmailLinkReader.latest_code
# --------------------------------------------------------------------------
def test_latest_code_returns_code():
    now = time.time()
    now_ms = int(now * 1000)
    store = {
        "m1": _make_message(
            "m1",
            "Your verification code is 482913.",
            now_ms,
        ),
    }
    reader = GmailLinkReader(service=FakeService(store))
    assert reader.latest_code(since_epoch=now) == "482913"


def test_latest_code_returns_none_when_no_code():
    now = time.time()
    now_ms = int(now * 1000)
    store = {
        "m1": _make_message(
            "m1",
            "Welcome aboard, no code here.",
            now_ms,
        ),
    }
    reader = GmailLinkReader(service=FakeService(store))
    assert reader.latest_code(since_epoch=now) is None


def test_latest_code_skips_too_old():
    now = time.time()
    old_ms = int((now - 3600) * 1000)
    store = {
        "old": _make_message("old", "Your code is 999999.", old_ms),
    }
    reader = GmailLinkReader(service=FakeService(store))
    assert reader.latest_code(since_epoch=now) is None


# --------------------------------------------------------------------------
# is_reset_url — PURE (Phase 4): reset-specific, distinct from the verify set
# --------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    "https://acme.com/password_reset?token=abc",
    "https://acme.com/reset-password?t=1",
    "https://acme.com/account/reset?x=1",
    "https://acme.com/forgot?u=2",
    "https://acme.com/recover/begin",
    "https://acme.com/set-password?token=zz",
])
def test_is_reset_url_true_on_reset_markers(url):
    assert is_reset_url(url) is True


@pytest.mark.parametrize("url", [
    "https://acme.com/verify?token=abc",          # plain email-verify
    "https://acme.com/confirm?id=9",              # plain confirm
    "https://acme.com/activate/account",          # plain activate
    "https://acme.com/dashboard",                 # unrelated
    "https://acme.com/preset-theme",              # 'preset' must not match 'reset'
    "",                                           # empty
])
def test_is_reset_url_false_on_non_reset(url):
    assert is_reset_url(url) is False


def test_is_reset_url_is_distinct_from_verify_matcher():
    # A pure verify link is a verification link but NOT a reset link.
    verify = "https://acme.com/verify?token=abc"
    assert is_verification_url(verify) is True
    assert is_reset_url(verify) is False


def test_is_reset_url_can_classify_from_subject_when_url_is_opaque():
    opaque = "https://acme.com/u/AbC123"           # no reset word in the URL
    assert is_reset_url(opaque) is False
    assert is_reset_url(opaque, subject="Reset your password") is True


def test_is_reset_url_rejects_benign_even_with_reset_word():
    # An unsubscribe link that happens to contain 'reset' must never fire.
    assert is_reset_url("https://acme.com/unsubscribe?reset=1") is False
