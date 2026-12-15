"""Platform adapters. Each knows how to log in, reach the form, and submit for
one job site. Generic HTML form handling lives in src/form_filler.py and is the
default for sites without special handling.
"""
from __future__ import annotations

from .base import BaseAdapter
from .generic import GenericAdapter
from .greenhouse import GreenhouseAdapter
from .lever import LeverAdapter
from .indeed import IndeedAdapter
from .linkedin import LinkedInAdapter
from .naukri import NaukriAdapter
from .workday import WorkdayAdapter
from .oracle import OracleAdapter

# Order matters: most specific first, GenericAdapter last (it matches anything).
REGISTRY: list[type[BaseAdapter]] = [
    GreenhouseAdapter,
    LeverAdapter,
    LinkedInAdapter,
    NaukriAdapter,
    IndeedAdapter,
    WorkdayAdapter,
    OracleAdapter,
    GenericAdapter,
]


def pick_adapter(url: str) -> type[BaseAdapter]:
    for adapter in REGISTRY:
        if adapter.matches(url):
            return adapter
    return GenericAdapter


# DOM signals that a Greenhouse form is embedded on this (non-greenhouse) page.
_GH_DOM_PROBE = (
    "#grnhse_app, div[id*='grnhse'], iframe[src*='greenhouse.io'], "
    "form[action*='greenhouse'], script[src*='greenhouse.io/embed'], "
    "script[src*='job-boards.greenhouse.io']"
)


def redetect_adapter(adapter: BaseAdapter, browser) -> BaseAdapter:
    """After the page has loaded, upgrade a GENERIC match to a specific adapter
    when the DOM reveals an embedded ATS form (e.g. a Greenhouse iframe/div on a
    company's own domain, where the URL gave no hint). Only the catch-all generic
    adapter is ever overridden — a confident URL match (lever, workday, …) stands.
    Returns the same instance when nothing changes."""
    if getattr(adapter, "name", "") != "generic":
        return adapter
    try:
        if browser.page.locator(_GH_DOM_PROBE).count():
            return GreenhouseAdapter(adapter.settings)
    except Exception:
        pass
    return adapter
