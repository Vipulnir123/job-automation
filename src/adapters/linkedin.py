"""LinkedIn 'Easy Apply' adapter.

Login: code types your email + password (from .env), and reads the OTP from
Gmail if LinkedIn challenges the sign-in. Cookies are saved so later runs skip
login.

NOTE: LinkedIn actively discourages automation and changes its DOM often. This
adapter is a working skeleton — run it once non-headless with the review gate on,
and tune the selectors marked TODO against what you see. Keep volume low and
human-paced to stay within acceptable use.

Easy Apply is a modal wizard: fill a step, click Next, repeat, then Review ->
Submit. advance() drives the Next/Review steps; submit() clicks the final Submit.
"""
from __future__ import annotations

from .base import BaseAdapter


class LinkedInAdapter(BaseAdapter):
    name = "linkedin"
    env_prefix = "LINKEDIN"
    is_multi_step = True

    @classmethod
    def matches(cls, url: str) -> bool:
        return "linkedin.com" in url.lower()

    # --- auth ------------------------------------------------------------
    #: Current-page URL fragments that mean LinkedIn is still demanding auth.
    _AUTH_URL_PARTS = ("/login", "/uas/login", "/checkpoint", "/authwall")
    #: DOM markers only a signed-in LinkedIn chrome renders (the global nav "Me"
    #: menu / profile photo). Presence => logged in.
    _SIGNED_IN_SELECTORS = (
        "img.global-nav__me-photo",
        "div.global-nav__me",
        "button.global-nav__primary-link-me-menu-trigger",
    )

    def auth_logged_in_probe(self, browser) -> bool | None:
        """NON-navigating logged-in signal for AuthResolver's success gate
        (red-team #3): reads ONLY the page already loaded — never ``goto``.

        Returns True on a positive signed-in marker, False when the current page
        is still a LinkedIn login/checkpoint/authwall, and None (no opinion) when
        it cannot tell — so the resolver falls back to its DOM/URL wall probe.
        Unlike :meth:`logged_in`, this NEVER navigates, so it is safe to call to
        confirm a login succeeded without bouncing the page to /feed.
        """
        try:
            url = (browser.page.url or "").lower()
        except Exception:
            return None
        if "linkedin.com" not in url:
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
        if "/feed" in url:
            return True
        return None

    def logged_in(self, browser) -> bool:
        browser.goto("https://www.linkedin.com/feed/")
        return "feed" in browser.page.url

    def login(self, browser, secrets) -> None:
        if self.logged_in(browser):
            return
        email, password = self._credentials(secrets)
        browser.goto("https://www.linkedin.com/login")
        browser.type_secret("#username", email)
        browser.type_secret("#password", password)
        browser.page.locator("button[type=submit]").first.click()
        browser.page.wait_for_load_state("domcontentloaded")

        # Handle an email/SMS verification challenge if it appears.
        otp_box = browser.page.locator(
            "input[name='pin'], input#input__email_verification_pin"
        ).first
        try:
            if otp_box.count() and otp_box.is_visible():
                browser.submit_otp(
                    "input[name='pin'], input#input__email_verification_pin",
                    sender_contains="linkedin.com",
                    subject_contains="verification code",
                )
                self._click_first(
                    browser,
                    ["button[type=submit]", "button:has-text('Submit')",
                     "button:has-text('Verify')"],
                )
        except Exception:
            pass
        browser.save_state()

    # --- navigation / wizard --------------------------------------------
    def open_form(self, browser, job_url: str) -> None:
        browser.goto(job_url)
        # Open the Easy Apply modal.
        if not self._click_first(
            browser,
            ["button.jobs-apply-button",
             "button:has-text('Easy Apply')"],
            timeout=8000,
        ):
            raise RuntimeError(
                "Easy Apply button not found — this job may use an external apply "
                "flow. Open it manually or use the generic adapter."
            )
        browser.page.wait_for_timeout(1000)

    def advance(self, browser) -> bool:
        """Click Next / Review. Return False when the Submit button is showing."""
        page = browser.page
        submit = page.locator(
            "button[aria-label*='Submit application'], "
            "button:has-text('Submit application')"
        ).first
        if submit.count() and submit.is_visible():
            return False  # final step reached
        if self._click_first(
            browser,
            ["button[aria-label*='Continue to next step']",
             "button:has-text('Next')",
             "button[aria-label*='Review your application']",
             "button:has-text('Review')"],
        ):
            page.wait_for_timeout(800)
            return True
        return False

    def submit(self, browser) -> None:
        # Unfollow company checkbox is often pre-ticked; leave it to the user.
        if not self._click_first(
            browser,
            ["button[aria-label*='Submit application']",
             "button:has-text('Submit application')"],
        ):
            raise RuntimeError("LinkedIn: Submit application button not found.")
        browser.page.wait_for_timeout(1500)
