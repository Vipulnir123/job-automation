"""Naukri.com adapter.

Many Naukri listings apply with a single click using your saved profile; others
open a chatbot-style Q&A ('Please answer a few questions') in a side panel. This
adapter logs you in; the generic engine fills any extra questions. Chatbot
questions render as inputs the generic extractor can usually read; tune selectors
(TODO) against the live panel on first run.

INVARIANT: an application is ONLY ever sent inside submit(), which the applicator
calls after the human approval gate + the typed 'submit' confirmation. Because a
Naukri "apply with saved profile" listing SUBMITS on the Apply click, and we
cannot reliably tell a one-click-submit listing from one that opens a Q&A panel,
open_form() does NOT click Apply — the Apply click is deferred to submit().
"""
from __future__ import annotations

from .base import BaseAdapter


class NaukriAdapter(BaseAdapter):
    name = "naukri"
    env_prefix = "NAUKRI"
    is_multi_step = True

    @classmethod
    def matches(cls, url: str) -> bool:
        return "naukri.com" in url.lower()

    #: Current-page URL fragments that mean Naukri is still demanding auth.
    _AUTH_URL_PARTS = ("/nlogin", "/login", "/register")
    #: DOM markers only a signed-in Naukri chrome renders (logged-in top nav /
    #: profile drawer). Presence => logged in.
    _SIGNED_IN_SELECTORS = (
        "div.nI-gNb-drawer__icon-my-naukri",
        "a[href*='/mnjuser/homepage']",
        "div.view-profile-wrapper",
    )

    def auth_logged_in_probe(self, browser) -> bool | None:
        """NON-navigating logged-in signal for AuthResolver's success gate
        (red-team #3): reads ONLY the page already loaded — never ``goto``.

        Returns True on a positive signed-in marker, False when the current page
        is still a Naukri login/register page, and None (no opinion) when it
        cannot tell — so the resolver falls back to its DOM/URL wall probe. Unlike
        :meth:`logged_in`, this NEVER navigates.
        """
        try:
            url = (browser.page.url or "").lower()
        except Exception:
            return None
        if "naukri.com" not in url:
            return None
        if any(part in url for part in self._AUTH_URL_PARTS):
            return False
        try:
            for sel in self._SIGNED_IN_SELECTORS:
                loc = browser.page.locator(sel).first
                if loc.count() and loc.is_visible():
                    return True
        except Exception:
            return None
        if "/mnjuser" in url or "homepage" in url:
            return True
        return None

    def logged_in(self, browser) -> bool:
        browser.goto("https://www.naukri.com/mnjuser/homepage")
        return "homepage" in browser.page.url

    def login(self, browser, secrets) -> None:
        if self.logged_in(browser):
            return
        email, password = self._credentials(secrets)
        browser.goto("https://www.naukri.com/nlogin/login")
        browser.type_secret("#usernameField", email)
        browser.type_secret("#passwordField", password)
        browser.page.locator("button[type=submit]").first.click()
        browser.page.wait_for_load_state("domcontentloaded")
        browser.save_state()

    # Apply-trigger selectors, clicked ONLY in submit() (see module docstring).
    _APPLY_SELECTORS = [
        "button#apply-button", "button:has-text('Apply')", "a:has-text('Apply')",
    ]

    def open_form(self, browser, job_url: str) -> None:
        # Do NOT click Apply here: on a one-click "apply with saved profile"
        # listing that would SUBMIT the application before the human gate. We
        # cannot reliably tell one-click-apply from an open-a-Q&A-panel listing,
        # so we stay conservative and defer the Apply click to submit().
        browser.goto(job_url)
        print(
            "! Naukri: this listing may be one-click apply. Nothing is sent now — "
            "the Apply button is clicked only after your final 'submit' confirmation."
        )
        browser.page.wait_for_timeout(500)

    def advance(self, browser) -> bool:
        # Chatbot panel uses a 'Save'/'Next' control per question.
        if self._click_first(
            browser,
            ["div.sendMsg", "button:has-text('Save')", "button:has-text('Next')"],
            timeout=3000,
        ):
            browser.page.wait_for_timeout(700)
            # Heuristic: more fields remain only if new inputs appeared.
            return browser.page.locator("[data-jaf-id]").count() == 0
        return False

    def submit(self, browser) -> None:
        # Only here (post-approval) do we trigger the actual apply. For a
        # one-click "apply with saved profile" listing, this Apply click IS the
        # submission; for a Q&A-panel listing it opens/completes the panel.
        self._click_first(browser, self._APPLY_SELECTORS, timeout=8000)
        browser.page.wait_for_timeout(1200)
        # Some flows end with an explicit submit/confirmation control.
        self._click_first(
            browser,
            ["button:has-text('Submit')", "div.sendMsg"],
            timeout=3000,
        )
        browser.page.wait_for_timeout(1200)
