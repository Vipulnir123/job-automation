"""Extract verification / confirmation LINKS (and OTP codes) from recent Gmail.

Signup and forgot-password flows email a "confirm your email" / "reset your
password" LINK (or a code). The browser worker needs these so those flows don't
stall. This module does the extraction, decoupled from the live Gmail API via a
small reader class so it stays unit-testable with a fake service.

It reuses src/gmail_otp.py for the API client (gmail.readonly scope only), the
per-message text decode, and the OTP regex. It only READS mail — it never opens
or fetches the links; the caller opens them in the browser.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass

from . import gmail_otp


@dataclass
class LinkHit:
    url: str
    message_id: str
    sender: str = ""
    subject: str = ""


# Match raw http(s) URLs. Stop at whitespace, quotes, and angle brackets so an
# HTML attribute value or a bracketed URL doesn't swallow the surrounding markup.
_URL_RE = re.compile(r"""https?://[^\s"'<>)]+""", re.IGNORECASE)
# Match href="..." / href='...' attribute values (any scheme-having URL inside).
_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.IGNORECASE)

# Trailing characters that are almost never part of a real URL (sentence
# punctuation, closing quotes/brackets).
_TRAILING = ".,;:!?\"'>)]}>"

# Benign links that merely LOOK action-y — opening them in a logged-in browser
# would unsubscribe the user, change preferences, or fire a tracking pixel. Never
# treat these as verification links, even if they also contain a verify-ish word.
_BENIGN_RE = re.compile(
    r"unsubscribe|opt[-_]?out|/optout|preferences|email[-_]?pref|"
    r"view[-_]?in[-_]?browser|viewinbrowser|list[-_]manage|/track|/click\b",
    re.IGNORECASE,
)

# Strong verification markers, anchored to WORD/segment boundaries so look-alikes
# don't trip them: "deactivate"/"reactivate" must NOT match "activate",
# "invalidate" must NOT match "validate", "confirmation" DOES match. Deliberately
# dropped from the old list: bare "token=", "/auth/", and "signup" — far too broad
# (they appear in ordinary marketing/SSO/tracking links).
_VERIFY_WORDS = (
    "verify", "verification", "confirm", "confirmation",
    "activate", "activation", "validate", "validation", "reset",
)
_VERIFY_RE = re.compile(
    r"(?<![a-z])(?:" + "|".join(_VERIFY_WORDS) + r")(?![a-z])"
    r"|set-password|magic-link|/magic(?![a-z])",
    re.IGNORECASE,
)

# Password-RESET markers, deliberately kept DISTINCT from the verify set above so
# a plain "confirm your email" / "activate your account" link never classifies as
# a reset (a reset drives a DESTRUCTIVE new-password write — it must key off an
# explicit reset/forgot signal only). "verify"/"confirm"/"activate" are
# intentionally NOT here. Word boundaries stop look-alikes ("preset", "discover").
_RESET_WORDS = ("reset", "forgot", "recover", "recovery")
_RESET_RE = re.compile(
    r"(?<![a-z])(?:" + "|".join(_RESET_WORDS) + r")(?![a-z])"
    r"|set-password|set_password|password[-_]?reset|reset[-_]?password",
    re.IGNORECASE,
)


def _strip_url(url: str) -> str:
    """Trim wrapping angle brackets and trailing punctuation/quotes from a URL."""
    url = url.strip()
    # Drop a leading '<' left over from "<https://...>" style wrapping.
    url = url.lstrip("<")
    url = url.rstrip(_TRAILING)
    return url


def extract_urls(text: str) -> list[str]:
    """Pull http(s) URLs out of text — PURE, no I/O.

    Handles BOTH raw URLs in plain text AND href="..." / href='...' attributes
    in HTML. De-duplicates while preserving first-seen order, and strips trailing
    punctuation / quotes / angle brackets.
    """
    if not text:
        return []

    found: list[str] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        # HTML-unescape first: href values carry &amp;/&#38;/&quot; that must become
        # real URL characters, or a multi-param verify link opens corrupted.
        cleaned = _strip_url(html.unescape(candidate))
        if not cleaned:
            return
        if not cleaned.lower().startswith(("http://", "https://")):
            return
        if cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)

    # href attributes first so the clean attribute value wins its ordering slot
    # even when the raw-URL scan would also catch it.
    for m in _HREF_RE.finditer(text):
        add(m.group(1))
    for m in _URL_RE.finditer(text):
        add(m.group(0))

    return found


def is_verification_url(url: str) -> bool:
    """True if the URL looks like a verification / reset / magic-login link — PURE.

    Benign action links (unsubscribe, preferences, view-in-browser, tracking) are
    excluded FIRST, and the verify markers are matched on word boundaries so
    "deactivate"/"invalidate"/"preset" don't trip them. This is intentionally
    conservative: a false positive navigates a logged-in browser to a state-
    changing GET, so precision beats recall here.
    """
    if not url:
        return False
    low = url.lower()
    if _BENIGN_RE.search(low):
        return False
    return bool(_VERIFY_RE.search(low))


def is_reset_url(url: str, subject: str = "") -> bool:
    """True if a link (or its email subject) is a password-RESET link — PURE.

    Distinct from :func:`is_verification_url` on purpose: a reset drives a
    destructive new-password write, so it must fire ONLY on an explicit
    reset/forgot/recover/set-password signal — NEVER on a plain "verify your
    email" / "confirm your account" link (which carries only verify markers and
    returns False here). Benign action links (unsubscribe/preferences/tracking)
    are excluded first, exactly as the verify matcher does. Conservative by
    design: precision beats recall, since a false positive would reset a
    password behind the user's back.
    """
    if not url:
        return False
    low = url.lower()
    if _BENIGN_RE.search(low):
        return False
    # Match against the URL first, then fall back to the email subject so a reset
    # mail whose link is opaque ("/u/abc123") still classifies from "Reset your
    # password". The subject is never opened; it only gates the already-fetched URL.
    if _RESET_RE.search(low):
        return True
    subj = (subject or "").lower()
    return bool(subj) and bool(_RESET_RE.search(subj))


class GmailLinkReader:
    """Read recent Gmail for verification links and OTP codes (read-only)."""

    def __init__(self, service=None):
        # Injected (fake) service for tests, or None to build lazily so a plain
        # instantiation never touches OAuth.
        self._service = service

    def _svc(self):
        if self._service is None:
            self._service = gmail_otp._service()
        return self._service

    @staticmethod
    def _build_query(senders: tuple, newer_than: str) -> str:
        parts = [f"newer_than:{newer_than}"]
        if senders:
            joined = " OR ".join(senders)
            parts.append(f"from:({joined})")
        return " ".join(parts)

    def _iter_recent(self, *, since_epoch, senders, newer_than, max_results):
        """Yield (msg_id, text, sender, subject) for fresh matching messages.

        Recency: skip any message whose internalDate (ms) is older than
        since_epoch - 10. Every API call is guarded so one flaky message is
        skipped, not fatal.
        """
        service = self._svc()
        query = self._build_query(senders, newer_than)

        try:
            resp = (
                service.users().messages()
                .list(userId="me", q=query, maxResults=max_results)
                .execute()
            )
        except Exception:
            return

        for m in resp.get("messages", []) or []:
            msg_id = m.get("id")
            if not msg_id:
                continue
            try:
                meta = (
                    service.users().messages()
                    .get(userId="me", id=msg_id, format="metadata",
                         metadataHeaders=["From", "Subject"])
                    .execute()
                )
            except Exception:
                continue

            try:
                internal = int(meta.get("internalDate", "0")) / 1000.0
            except (TypeError, ValueError):
                internal = 0.0
            if internal < since_epoch - 10:  # too old, skip
                continue

            sender = ""
            subject = ""
            headers = (meta.get("payload", {}) or {}).get("headers", []) or []
            for h in headers:
                name = (h.get("name") or "").lower()
                if name == "from":
                    sender = h.get("value", "") or ""
                elif name == "subject":
                    subject = h.get("value", "") or ""

            try:
                text = gmail_otp._message_text(service, msg_id)
            except Exception:
                continue

            yield msg_id, text, sender, subject

    def verification_links(
        self,
        *,
        since_epoch: float,
        senders: tuple = (),
        newer_than: str = "1d",
        max_results: int = 10,
    ) -> list[LinkHit]:
        """Return a LinkHit per verification URL found in recent mail."""
        hits: list[LinkHit] = []
        for msg_id, text, sender, subject in self._iter_recent(
            since_epoch=since_epoch,
            senders=senders,
            newer_than=newer_than,
            max_results=max_results,
        ):
            for url in extract_urls(text):
                if is_verification_url(url):
                    hits.append(
                        LinkHit(
                            url=url,
                            message_id=msg_id,
                            sender=sender,
                            subject=subject,
                        )
                    )
        return hits

    def latest_code(
        self,
        *,
        since_epoch: float,
        sender_contains: str = "",
        newer_than: str = "1d",
        max_results: int = 5,
    ) -> str | None:
        """Return the first OTP code found in recent mail, else None (non-raising)."""
        senders = (sender_contains,) if sender_contains else ()
        for _msg_id, text, _sender, _subject in self._iter_recent(
            since_epoch=since_epoch,
            senders=senders,
            newer_than=newer_than,
            max_results=max_results,
        ):
            code = gmail_otp.extract_code(text)
            if code:
                return code
        return None
