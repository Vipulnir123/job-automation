"""Tests for src/email_assist.py :: EmailAssist (new safe contract).

Pure unit tests — no network, no Gmail, no DB. We inject:
  - FakeHit    : an object with `.url` and `.message_id`.
  - FakeReader : returns a preset list from verification_links and a preset
                 code/None from latest_code; can be told to raise.
  - a claim    : backed by a `set()` of already-claimed KEYS (True on first
                 claim of a key, False thereafter) — a faithful stand-in for
                 the shared SQLite claim store.

Safe contract (Stage-3 review fixes):
  * link auto-opening REQUIRES a non-empty sender allowlist;
  * a candidate link's URL host must match an allowlisted sender domain;
  * the claim is per-URL (message-id + url hash), so sibling links don't share a claim.
"""
from __future__ import annotations

from src.email_assist import EmailAssist, _claim_key

ALLOW = ("example.com",)  # sender allowlist used by most tests


class FakeHit:
    def __init__(self, url, message_id):
        self.url = url
        self.message_id = message_id


class FakeReader:
    """Reader stub. Records calls so tests can assert it was/was not touched."""

    def __init__(self, *, links=None, code=None, raises=False):
        self._links = list(links or [])
        self._code = code
        self._raises = raises
        self.links_calls = []
        self.code_calls = []

    def verification_links(self, *, since_epoch, senders=()):
        self.links_calls.append({"since_epoch": since_epoch, "senders": senders})
        if self._raises:
            raise RuntimeError("gmail boom")
        return list(self._links)

    def latest_code(self, *, since_epoch, sender_contains=""):
        self.code_calls.append(
            {"since_epoch": since_epoch, "sender_contains": sender_contains}
        )
        if self._raises:
            raise RuntimeError("gmail boom")
        return self._code


def make_claim(claimed=None):
    """A claim backed by a set: True the first time a key is seen, else False."""
    seen = set(claimed or ())

    def claim(key):
        if key in seen:
            return False
        seen.add(key)
        return True

    return claim, seen


def _assist(reader, claim, senders=ALLOW):
    return EmailAssist(reader=reader, claim=claim, senders=senders)


# allowlisted-host links
HIT_A = lambda: FakeHit("https://mail.example.com/verify/a", "id-a")   # noqa: E731
HIT_B = lambda: FakeHit("https://mail.example.com/verify/b", "id-b")   # noqa: E731


# --------------------------------------------------------------------------
# fetch_claimable_link — single-use claiming
# --------------------------------------------------------------------------
def test_returns_first_unclaimed_and_marks_it_claimed():
    reader = FakeReader(links=[HIT_A(), HIT_B()])
    claim, seen = make_claim()
    assist = _assist(reader, claim)

    assert assist.fetch_claimable_link(since_epoch=100.0) == "https://mail.example.com/verify/a"
    assert len(seen) == 1  # exactly the first link got claimed


def test_second_call_returns_next_unclaimed_then_none():
    reader = FakeReader(links=[HIT_A(), HIT_B()])
    claim, _ = make_claim()
    assist = _assist(reader, claim)

    assert assist.fetch_claimable_link(since_epoch=1.0) == "https://mail.example.com/verify/a"
    assert assist.fetch_claimable_link(since_epoch=1.0) == "https://mail.example.com/verify/b"
    assert assist.fetch_claimable_link(since_epoch=1.0) is None


def test_already_claimed_url_is_skipped():
    a, b = HIT_A(), HIT_B()
    reader = FakeReader(links=[a, b])
    # the FIRST link's per-url key is already claimed by a peer -> skip to the second
    claim, _ = make_claim(claimed={_claim_key(a.message_id, a.url)})
    assist = _assist(reader, claim)
    assert assist.fetch_claimable_link(since_epoch=1.0) == b.url


def test_claim_is_per_url_not_per_message():
    # two verification URLs in the SAME message: claiming one must not burn the other
    m = "same-msg"
    reader = FakeReader(links=[
        FakeHit("https://mail.example.com/verify/one", m),
        FakeHit("https://mail.example.com/verify/two", m),
    ])
    claim, _ = make_claim()
    assist = _assist(reader, claim)
    assert assist.fetch_claimable_link(since_epoch=1.0).endswith("/one")
    assert assist.fetch_claimable_link(since_epoch=1.0).endswith("/two")


# --------------------------------------------------------------------------
# SAFETY: allowlist + host match are required before opening any link
# --------------------------------------------------------------------------
def test_empty_allowlist_never_opens_a_link():
    reader = FakeReader(links=[HIT_A()])
    claim, _ = make_claim()
    assist = EmailAssist(reader=reader, claim=claim, senders=())  # no allowlist
    assert assist.fetch_claimable_link(since_epoch=1.0) is None
    assert reader.links_calls == []  # didn't even read


def test_link_host_outside_allowlist_is_skipped():
    reader = FakeReader(links=[FakeHit("https://evil.tracker.io/verify?t=1", "id-x")])
    claim, _ = make_claim()
    assist = _assist(reader, claim)  # allowlist is example.com
    assert assist.fetch_claimable_link(since_epoch=1.0) is None


def test_senders_forwarded_to_reader():
    reader = FakeReader(links=[])
    claim, _ = make_claim()
    assist = EmailAssist(reader=reader, claim=claim, senders=("x.com",))
    assist.fetch_claimable_link(since_epoch=42.0)
    assert reader.links_calls == [{"since_epoch": 42.0, "senders": ("x.com",)}]


# --------------------------------------------------------------------------
# disabled: no reader / enabled=False -> no-op, reader untouched
# --------------------------------------------------------------------------
def test_disabled_via_enabled_false_does_not_touch_reader():
    reader = FakeReader(links=[HIT_A()], code="123456")
    claim, _ = make_claim()
    assist = EmailAssist(reader=reader, claim=claim, senders=ALLOW, enabled=False)
    assert assist.fetch_claimable_link(since_epoch=1.0) is None
    assert assist.fetch_code(since_epoch=1.0) is None
    assert reader.links_calls == []
    assert reader.code_calls == []


def test_disabled_via_reader_none():
    assist = EmailAssist(reader=None, senders=ALLOW)
    assert assist.fetch_claimable_link(since_epoch=1.0) is None
    assert assist.fetch_code(since_epoch=1.0) is None
    assert assist.enabled is False


# --------------------------------------------------------------------------
# best-effort: a raising reader/claim never lets an exception escape
# --------------------------------------------------------------------------
def test_raising_reader_link_returns_none():
    reader = FakeReader(raises=True)
    assist = _assist(reader, make_claim()[0])
    assert assist.fetch_claimable_link(since_epoch=1.0) is None


def test_raising_reader_code_returns_none():
    reader = FakeReader(raises=True)
    assist = _assist(reader, make_claim()[0])
    assert assist.fetch_code(since_epoch=1.0) is None


def test_raising_claim_returns_none():
    def boom(_key):
        raise RuntimeError("db down")

    reader = FakeReader(links=[HIT_A()])
    assist = _assist(reader, boom)
    assert assist.fetch_claimable_link(since_epoch=1.0) is None


# --------------------------------------------------------------------------
# fetch_code (also gated on the allowlist)
# --------------------------------------------------------------------------
def test_fetch_code_returns_code():
    reader = FakeReader(code="482913")
    assist = EmailAssist(reader=reader, claim=make_claim()[0], senders=("linkedin",))
    assert assist.fetch_code(since_epoch=1.0, sender_contains="linkedin") == "482913"
    assert reader.code_calls == [{"since_epoch": 1.0, "sender_contains": "linkedin"}]


def test_fetch_code_tries_each_allowlisted_sender():
    reader = FakeReader(code="999000")
    assist = EmailAssist(reader=reader, claim=make_claim()[0],
                         senders=("greenhouse.io", "myworkday.com"))
    assert assist.fetch_code(since_epoch=1.0) == "999000"
    # first allowlisted sender tried
    assert reader.code_calls[0]["sender_contains"] == "greenhouse.io"


def test_fetch_code_empty_allowlist_returns_none():
    reader = FakeReader(code="123456")
    assist = EmailAssist(reader=reader, claim=make_claim()[0], senders=())
    assert assist.fetch_code(since_epoch=1.0) is None
    assert reader.code_calls == []


def test_fetch_code_returns_none_when_no_code():
    reader = FakeReader(code=None)
    assist = EmailAssist(reader=reader, claim=make_claim()[0], senders=ALLOW)
    assert assist.fetch_code(since_epoch=1.0) is None


# ==========================================================================
# fetch_claimable_reset_link (Phase 4) — stricter than fetch_claimable_link
# ==========================================================================
class ResetHit:
    def __init__(self, url, message_id, subject=""):
        self.url = url
        self.message_id = message_id
        self.subject = subject


SITE = "acme.com"


def test_reset_link_on_site_domain_is_returned_and_claimed():
    hit = ResetHit("https://accounts.acme.com/password_reset?t=1", "r1",
                   subject="Reset your password")
    reader = FakeReader(links=[hit])
    claim, seen = make_claim()
    assist = EmailAssist(reader=reader, claim=claim, senders=("mailer.acme.com",))
    assert assist.fetch_claimable_reset_link(
        since_epoch=10.0, site_domain=SITE) == hit.url
    assert len(seen) == 1  # single-use claim fired


def test_reset_link_restricts_from_to_allowlist_and_site_domain():
    reader = FakeReader(links=[])
    assist = EmailAssist(reader=reader, claim=make_claim()[0], senders=("mailer.acme.com",))
    assist.fetch_claimable_reset_link(since_epoch=5.0, site_domain=SITE)
    # the from: filter includes BOTH the allowlisted sender and the site's domain
    assert reader.links_calls[0]["senders"] == ("mailer.acme.com", "acme.com")


def test_plain_verify_link_is_not_a_reset_and_is_skipped():
    hit = ResetHit("https://accounts.acme.com/verify?t=2", "v1",
                   subject="Confirm your email")
    reader = FakeReader(links=[hit])
    assist = EmailAssist(reader=reader, claim=make_claim()[0], senders=())
    assert assist.fetch_claimable_reset_link(since_epoch=1.0, site_domain=SITE) is None


def test_reset_link_on_foreign_domain_is_rejected_strictly():
    # A reset-looking link whose registrable domain != the site's must be skipped,
    # even though it would pass the looser substring host check.
    hit = ResetHit("https://acme.com.evil.io/reset?t=3", "x1",
                   subject="Reset your password")
    reader = FakeReader(links=[hit])
    assist = EmailAssist(reader=reader, claim=make_claim()[0], senders=())
    assert assist.fetch_claimable_reset_link(since_epoch=1.0, site_domain=SITE) is None


def test_reset_link_claim_is_single_use():
    hit = ResetHit("https://accounts.acme.com/reset-password?t=4", "r4",
                   subject="Reset your password")
    reader = FakeReader(links=[hit, ResetHit(hit.url, hit.message_id, hit.subject)])
    claim, _ = make_claim()
    assist = EmailAssist(reader=reader, claim=claim, senders=())
    assert assist.fetch_claimable_reset_link(since_epoch=1.0, site_domain=SITE) == hit.url
    # same message+url already claimed -> second lookup yields nothing new
    assert assist.fetch_claimable_reset_link(since_epoch=1.0, site_domain=SITE) is None


def test_reset_link_none_when_disabled_or_no_site_domain():
    reader = FakeReader(links=[ResetHit("https://acme.com/reset", "r", "Reset")])
    disabled = EmailAssist(reader=reader, claim=make_claim()[0], senders=(), enabled=False)
    assert disabled.fetch_claimable_reset_link(since_epoch=1.0, site_domain=SITE) is None
    live = EmailAssist(reader=reader, claim=make_claim()[0], senders=())
    assert live.fetch_claimable_reset_link(since_epoch=1.0, site_domain="") is None
    assert reader.links_calls == []  # neither path read Gmail


def test_reset_link_best_effort_on_raising_reader():
    reader = FakeReader(raises=True)
    assist = EmailAssist(reader=reader, claim=make_claim()[0], senders=())
    assert assist.fetch_claimable_reset_link(since_epoch=1.0, site_domain=SITE) is None


# --------------------------------------------------------------------------
# fetch_claimable_link — site_domain union (create/verify path, finding 4-c)
# --------------------------------------------------------------------------
def test_verify_link_found_via_site_domain_when_sender_not_listed():
    # A site whose verification sender is NOT in verify_senders: passing the site's
    # own registrable domain still finds AND host-matches the link (mirrors reset),
    # so create-then-verify works on every allowlisted site, not only pre-listed
    # senders. The from: filter is the site domain, and the host substring-matches.
    hit = FakeHit("https://accounts.acme.com/verify?t=1", "v1")
    reader = FakeReader(links=[hit])
    claim, seen = make_claim()
    assist = EmailAssist(reader=reader, claim=claim, senders=())  # empty allowlist
    assert assist.fetch_claimable_link(
        since_epoch=1.0, site_domain="acme.com") == hit.url
    assert reader.links_calls[0]["senders"] == ("acme.com",)
    assert len(seen) == 1


def test_verify_link_site_domain_still_enforces_host_match():
    # The site-domain union must NOT open a foreign host: a link to another domain
    # is skipped even though the site domain seeded the from: filter.
    hit = FakeHit("https://evil.tracker.io/verify?t=2", "x1")
    reader = FakeReader(links=[hit])
    assist = EmailAssist(reader=reader, claim=make_claim()[0], senders=())
    assert assist.fetch_claimable_link(since_epoch=1.0, site_domain="acme.com") is None


def test_verify_link_no_sender_and_no_site_domain_is_noop():
    # Neither an allowlist nor a site domain -> nothing trusted -> no Gmail read.
    reader = FakeReader(links=[FakeHit("https://acme.com/verify", "v")])
    assist = EmailAssist(reader=reader, claim=make_claim()[0], senders=())
    assert assist.fetch_claimable_link(since_epoch=1.0) is None
    assert reader.links_calls == []


# --------------------------------------------------------------------------
# reset_senders — live OPTIONAL override of the reset from: filter (finding 4)
# --------------------------------------------------------------------------
def test_reset_senders_override_governs_reset_from_filter():
    # When auth.reset_senders is set, it (not verify_senders) seeds the reset from:
    # filter, unioned with the site's own domain.
    reader = FakeReader(links=[])
    assist = EmailAssist(reader=reader, claim=make_claim()[0],
                         senders=("verify-only.com",),
                         reset_senders=("reset-mailer.com",))
    assist.fetch_claimable_reset_link(since_epoch=5.0, site_domain=SITE)
    assert reader.links_calls[0]["senders"] == ("reset-mailer.com", "acme.com")


def test_reset_senders_empty_falls_back_to_verify_senders():
    # Empty reset_senders reuses verify_senders (historical behaviour) — not dead,
    # not a silent change for operators who never set it.
    reader = FakeReader(links=[])
    assist = EmailAssist(reader=reader, claim=make_claim()[0],
                         senders=("verify-only.com",), reset_senders=())
    assist.fetch_claimable_reset_link(since_epoch=5.0, site_domain=SITE)
    assert reader.links_calls[0]["senders"] == ("verify-only.com", "acme.com")
