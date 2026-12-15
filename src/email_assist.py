"""Decide what to auto-fetch for an email-verification / 2FA wall.

When the browser hits an email-verification or 2FA wall, the worker wants to
auto-fetch the relevant artifact from Gmail: a one-time verification LINK (to
open in the browser) or an OTP CODE (to show the user). This module is the pure
orchestration around that decision; it is given a `reader` and a `claim`
callable by dependency injection, so it is fully unit-testable with fakes (no
Gmail, no DB).

Single-use-link claiming
------------------------
A verification link is SINGLE-USE, and two Claude sessions share one mailbox.
If both sessions read the same link and both open it, the second open fails
(or worse, consumes a link meant for the other session). So before we hand a
link back to be opened, we CLAIM it by its Gmail message-id through the injected
`claim` callable (backed by a shared SQLite store). `claim(message_id)` returns
True only for the process that claimed that id first; every later caller — this
process again, or a peer session — gets False. `fetch_claimable_link` therefore
returns the first link we can actually claim, guaranteeing the same link is
never opened twice.

Codes are different: an OTP is not consumed by reading it, so re-reading the
same code is harmless and no claim is needed.

Best-effort contract
--------------------
Every fetch method is best-effort: a broken Gmail read, a misbehaving reader,
or any other exception must NEVER break the apply flow. All exceptions are
swallowed and the method returns None. When the assist is disabled (no reader,
or `enabled=False` — which is how the worker turns this off when Gmail isn't
set up) the fetch methods are no-ops that return None without touching the
reader.
"""
from __future__ import annotations

import hashlib
from typing import Callable, Optional
from urllib.parse import urlparse

from .credentials import registrable_domain
from .gmail_links import is_reset_url


def _always_claim(claim_key: str) -> bool:
    """Default claim: always succeeds (no dedup).

    Used only when no `claim` callable is injected, e.g. in a quick manual test.
    The worker ALWAYS passes the real, SQLite-backed claim function so that the
    single-use guarantee actually holds across peer sessions.
    """
    return True


def _claim_key(message_id: str, url: str) -> str:
    """Per-URL claim key: one email can carry several verification URLs, so we
    claim at URL granularity (message-id + a short url hash). Claiming or burning
    one link must never forfeit a sibling link in the same message."""
    digest = hashlib.sha1(url.encode("utf-8", "ignore")).hexdigest()[:12]
    return f"{message_id}:{digest}"


class EmailAssist:
    """Pure orchestration for auto-fetching email-wall artifacts.

    The `reader` and `claim` dependencies are injected so this class never
    touches Gmail or the database directly and is fully unit-testable with
    fakes. See the module docstring for the single-use-link claim contract.
    """

    def __init__(
        self,
        *,
        reader=None,
        claim: Optional[Callable[[str], bool]] = None,
        enabled: bool = True,
        senders: tuple = (),
        reset_senders: tuple = (),
    ):
        """Build an EmailAssist.

        reader:  object exposing
                   verification_links(*, since_epoch, senders=()) -> list of
                     items with `.url` (str) and `.message_id` (str)
                   latest_code(*, since_epoch, sender_contains="") -> str | None
                 (in production this is a `gmail_links.GmailLinkReader`).
        claim:   callable `claim(message_id) -> bool`, True iff THIS process
                 just claimed that id (first time). Defaults to a no-dedup
                 function that always returns True — but the worker always
                 passes the real SQLite-backed claim function.
        enabled: when False, every fetch method is a no-op returning None.
        senders: sender filter forwarded to `reader.verification_links`.
        reset_senders: OPTIONAL sender allowlist used specifically for the
                 password-RESET fetch (settings `auth.reset_senders`). When empty
                 the reset fetch falls back to `senders` (= `gmail.verify_senders`),
                 so reset trust is identical to today unless an operator sets it.
                 Either way the site's own registrable domain is always unioned in
                 and the link's host must equal it, which is the real reset gate.

        If `reader is None` or `enabled` is False, the fetch methods are no-ops
        returning None (this is how the worker disables assist when Gmail isn't
        configured).
        """
        self.reader = reader
        self.claim = claim if claim is not None else _always_claim
        self.senders = tuple(senders)
        self.reset_senders = tuple(reset_senders)
        # Disabled when explicitly off OR when there is no reader to read from.
        self.enabled = bool(enabled) and reader is not None

    def _host_allowed(self, url: str, extra: str = "") -> bool:
        """True iff the URL's host matches an allowlisted sender domain (or the
        optional ``extra`` site domain). The Gmail `from:` filter already restricts
        WHO sent the mail; this second gate restricts WHERE the link points, so a
        trusted sender's mail can't drive the logged-in browser to an unrelated
        host. ``extra`` is the create/verify path's own site domain, mirroring the
        reset path, so a site whose sender isn't pre-listed still host-matches."""
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            return False
        allow = [*(s for s in self.senders if s)]
        if extra:
            allow.append(extra)
        return any(s.lower() in host for s in allow if s)

    def fetch_claimable_link(
        self, *, since_epoch: float, site_domain: str = ""
    ) -> Optional[str]:
        """Return the url of the first verification link we can safely claim.

        SAFETY GATE: link auto-opening requires at least one trusted sender — a
        NON-EMPTY sender allowlist OR a ``site_domain`` (the create/verify path
        passes the site's own registrable domain so a site whose verification
        sender isn't pre-listed in ``verify_senders`` still works, mirroring
        :meth:`fetch_claimable_reset_link`). With neither we return None (the wall
        falls to the human) — we never open an arbitrary verification-looking link
        in the shared, logged-in browser. A candidate must also point at an
        allowlisted host, the site domain included (`_host_allowed`).

        For each surviving candidate we call `claim(per-url key)`; we return the
        `.url` of the FIRST we claim — THIS process now owns that single-use link
        and no peer session has used it. Claim is per-URL, so a sibling link in
        the same email stays independently claimable.

        Disabled, or no sender/site-domain -> None. Best-effort: any exc -> None.
        """
        if not self.enabled:
            return None
        want = (site_domain or "").strip().lower()
        # from: = sender allowlist ∪ the site's own domain (de-duped, ordered).
        senders = tuple(dict.fromkeys([*(s for s in self.senders if s),
                                       *([want] if want else [])]))
        if not senders:
            return None
        try:
            hits = self.reader.verification_links(
                since_epoch=since_epoch, senders=senders
            )
            for hit in hits:
                if not self._host_allowed(hit.url, want):
                    continue
                if self.claim(_claim_key(hit.message_id, hit.url)):
                    return hit.url
            return None
        except Exception:
            # A broken Gmail read must never break the apply flow.
            return None

    def fetch_claimable_reset_link(
        self, *, since_epoch: float, site_domain: str
    ) -> Optional[str]:
        """Return the url of the first password-RESET link we can safely claim.

        Tighter than :meth:`fetch_claimable_link` because a reset link drives a
        destructive new-password write:

          * the Gmail ``from:`` filter is restricted to the reset-sender
            allowlist (``auth.reset_senders`` when set, else ``verify_senders``)
            AND the site's own registrable domain;
          * a candidate must be a reset link per :func:`gmail_links.is_reset_url`
            (a plain email-verify link is rejected — kept distinct from verify);
          * the link's OWN registrable domain must EQUAL ``site_domain`` exactly
            (stricter than ``_host_allowed``'s substring match), so a trusted
            sender can never redirect the reset to an unrelated host;
          * single-use: the first claimable link is returned (claim is per-URL,
            backed by the shared store so a peer session can't reopen it).

        Disabled or no ``site_domain`` -> None. Best-effort: any exception -> None.
        """
        if not self.enabled or not site_domain:
            return None
        want = site_domain.strip().lower()
        if not want:
            return None
        # from: = reset-sender allowlist ∪ the site's own domain (de-duped, ordered).
        # The reset allowlist is `auth.reset_senders` when the operator set it,
        # else it falls back to `verify_senders` (self.senders) — the historical
        # behaviour — so this knob is a live, OPTIONAL override, not dead config.
        base = self.reset_senders if self.reset_senders else self.senders
        senders = tuple(dict.fromkeys([*(s for s in base if s), want]))
        try:
            hits = self.reader.verification_links(
                since_epoch=since_epoch, senders=senders
            )
            for hit in hits:
                if not is_reset_url(hit.url, getattr(hit, "subject", "") or ""):
                    continue
                # STRICT: the reset link's registrable domain must equal the site's.
                if registrable_domain(hit.url) != want:
                    continue
                if self.claim(_claim_key(hit.message_id, hit.url)):
                    return hit.url
            return None
        except Exception:
            # A broken Gmail read must never break the apply flow.
            return None

    def fetch_code(
        self, *, since_epoch: float, sender_contains: str = ""
    ) -> Optional[str]:
        """Return the latest OTP code, or None.

        Like links, the code assist requires a sender allowlist so we don't
        surface a stray OTP from unrelated mail onto the wall card. When
        `sender_contains` is given it's used directly; otherwise each allowlisted
        sender is tried in turn. An OTP is not consumed by reading, so no claim
        is needed.

        Disabled or no allowlist -> None. Best-effort: any exception -> None.
        """
        if not self.enabled or not self.senders:
            return None
        try:
            sources = (sender_contains,) if sender_contains else self.senders
            for src in sources:
                code = self.reader.latest_code(
                    since_epoch=since_epoch, sender_contains=src
                )
                if code:
                    return code
            return None
        except Exception:
            return None
