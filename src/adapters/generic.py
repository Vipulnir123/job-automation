"""Generic adapter — fallback for any standard HTML application form.

Matches any URL. Uses the generic field extractor and a best-effort guess at the
submit button. Good first target for most company career pages.
"""
from __future__ import annotations

from .base import BaseAdapter

SUBMIT_SELECTORS = [
    "button[type=submit]",
    "input[type=submit]",
    "button:has-text('Submit application')",
    "button:has-text('Submit Application')",
    "button:has-text('Submit')",
    "button:has-text('Apply')",
    "a:has-text('Submit application')",
]


class GenericAdapter(BaseAdapter):
    name = "generic"

    @classmethod
    def matches(cls, url: str) -> bool:
        return True  # last in the registry — the catch-all

    def submit(self, browser) -> None:
        if not self._click_first(browser, SUBMIT_SELECTORS):
            raise RuntimeError(
                "Could not find a submit button automatically. Submit manually in "
                "the open browser, or add this site's selector to an adapter."
            )
        browser.page.wait_for_load_state("networkidle")
