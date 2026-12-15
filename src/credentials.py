"""Credential model and site-key derivation (Stage 4b, Phase 1).

The single identity seam every auth step shares. A `Credential` bundles the
(email, password) pair with where it came from and what the auth layer is
allowed to do with it:

  * ``shared``     — True when it came from the global ``EMAIL_for_ALL`` pair
                     (one identity reused across sites). Code must NOT reset the
                     *shared* password itself; a reset writes a per-site password.
  * ``resettable`` — whether the auth layer may drive a forgot-password / create
                     flow for this site at all.

INVARIANT (never bends): the AI/LLM never sees, types, or generates a password.
This module is deterministic, dependency-free code — only the worker/CLI touches
it. The `__repr__`/`__str__` here REDACT the password so an accidental log,
f-string, or exception traceback can never leak it.

Site keys
---------
``site_key_for`` / ``candidate_keys`` turn a URL (+ optional adapter) into the
env/vault key(s) used to look up credentials:

  * a known adapter contributes its ``env_prefix`` (e.g. ``LINKEDIN``), plus a
    per-company suffix for multi-tenant ATSes (``WORKDAY_<CO>`` / ``ORACLE_<CO>``)
    when the adapter exposes one;
  * otherwise we fall back to the registrable domain (eTLD+1), upper-cased with
    dots -> underscores, e.g. ``https://jobs.acme.com`` -> ``ACME_COM``.

The eTLD+1 derivation is a small built-in heuristic (no ``tldextract`` dep). It
knows a hand-maintained set of multi-label public suffixes (``co.uk`` etc.) and
treats everything else as a single-label TLD. LIMITATION: it is not the full
Public Suffix List, so an unlisted multi-label suffix (or an ATS host such as
``greenhouse.io`` that puts the company in a subdomain/path rather than the
registrable domain) can yield a coarser key than ideal — that only affects which
*fallback* key is tried, never password handling.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(repr=False)
class Credential:
    """A login identity for one site. Its string forms REDACT the password."""

    email: str
    password: str
    site_key: str
    source: str
    shared: bool = False
    resettable: bool = True

    def __repr__(self) -> str:  # password is NEVER rendered
        return (
            "Credential(email={0!r}, password='***', site_key={1!r}, "
            "source={2!r}, shared={3!r}, resettable={4!r})".format(
                self.email, self.site_key, self.source, self.shared, self.resettable
            )
        )

    __str__ = __repr__


# -- public-suffix heuristic (hand-maintained, not the full PSL) -------------
# Two- and three-label suffixes under which the registrable name is the label
# immediately to their left. Includes common ccTLD second levels and a couple of
# ATS hosts documented as a known limitation above.
_MULTI_SUFFIXES: frozenset[str] = frozenset(
    {
        # United Kingdom
        "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk",
        "net.uk", "sch.uk", "nhs.uk",
        # Australia
        "com.au", "net.au", "org.au", "edu.au", "gov.au", "id.au",
        # India
        "co.in", "net.in", "org.in", "gen.in", "firm.in", "ind.in",
        # Japan
        "co.jp", "or.jp", "ne.jp", "go.jp", "ac.jp",
        # misc. country second levels
        "co.nz", "co.za", "com.br", "com.sg", "com.mx", "com.cn", "co.kr",
        # ATS hosts that put the company in a subdomain/path (see LIMITATION)
        "greenhouse.io",
    }
)


def _host_of(url: str) -> str:
    """Hostname of a URL, lower-cased, port stripped. Tolerates a bare host."""
    u = (url or "").strip()
    if not u:
        return ""
    if "://" not in u:
        u = "//" + u  # let urlsplit treat it as a netloc
    return (urlsplit(u).hostname or "").lower().strip(".")


def registrable_domain(url: str) -> str:
    """eTLD+1 of a URL's host, e.g. 'jobs.acme.com' -> 'acme.com'. '' if none."""
    host = _host_of(url)
    if not host:
        return ""
    labels = [p for p in host.split(".") if p]
    if len(labels) <= 1:
        return host
    # Longest known multi-label suffix wins (3-label before 2-label).
    if len(labels) >= 3:
        last3 = ".".join(labels[-3:])
        if last3 in _MULTI_SUFFIXES:
            return ".".join(labels[-4:]) if len(labels) >= 4 else last3
    last2 = ".".join(labels[-2:])
    if last2 in _MULTI_SUFFIXES:
        return ".".join(labels[-3:]) if len(labels) >= 3 else last2
    return last2


def domain_key(url: str) -> str:
    """Registrable domain as an env/vault key: UPPER, dots -> underscores."""
    reg = registrable_domain(url)
    return reg.replace(".", "_").replace("-", "_").upper()


# -- adapter-derived keys ----------------------------------------------------
def _adapter_prefix(adapter: object | None) -> str:
    prefix = getattr(adapter, "env_prefix", "") if adapter is not None else ""
    return (prefix or "").strip().upper()


def _company_suffix(adapter: object | None, prefix: str) -> str:
    """Per-company suffix for a multi-tenant ATS, or '' when there isn't one.

    Preference order:
      1. an explicit adapter hook ``company_key()`` (future-proof seam);
      2. the ``{PREFIX}_COMPANY`` env var the existing Workday/Oracle adapters
         already read to pick a per-tenant account.
    """
    if adapter is not None:
        hook = getattr(adapter, "company_key", None)
        if callable(hook):
            try:
                company = hook()
            except Exception:  # noqa: BLE001 — a bad hook must not crash lookups
                company = ""
            if company:
                return str(company).strip().upper().replace(" ", "_")
    if prefix:
        company = os.environ.get(f"{prefix}_COMPANY", "")
        if company:
            return company.strip().upper().replace(" ", "_")
    return ""


def site_key_for(url: str, adapter: object | None = None) -> str:
    """The primary env/vault key for a site.

    A known adapter's ``env_prefix`` (with a per-company suffix when exposed)
    wins; otherwise the registrable-domain key.
    """
    prefix = _adapter_prefix(adapter)
    if prefix:
        suffix = _company_suffix(adapter, prefix)
        return f"{prefix}_{suffix}" if suffix else prefix
    return domain_key(url)


def candidate_keys(url: str, adapter: object | None = None) -> list[str]:
    """Ordered, de-duplicated keys to try: company-specific, base prefix, domain.

    Empty keys are dropped; order is preserved so the most specific match is
    consulted first.
    """
    keys: list[str] = []
    prefix = _adapter_prefix(adapter)
    if prefix:
        suffix = _company_suffix(adapter, prefix)
        if suffix:
            keys.append(f"{prefix}_{suffix}")
        keys.append(prefix)
    keys.append(domain_key(url))

    seen: set[str] = set()
    ordered: list[str] = []
    for key in keys:
        if key and key not in seen:
            seen.add(key)
            ordered.append(key)
    return ordered
