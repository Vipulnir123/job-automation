"""Indeed adapter.

Indeed's 'Apply now' opens a multi-step smartapply flow (smartapply.indeed.com)
with contact info, screening questions, resume, and a review step. Indeed uses
strong bot detection, so run non-headless and human-paced. Login + OTP via code.
Selectors marked TODO should be verified on first live run.
"""
from __future__ import annotations

from .base import BaseAdapter


class IndeedAdapter(BaseAdapter):
    name = "indeed"
    env_prefix = "INDEED"
    is_multi_step = True
    auto_login = False  # login is reached through the Apply flow

    @classmethod
    def matches(cls, url: str) -> bool:
        u = url.lower()
        return "indeed.com" in u

    def login(self, browser, secrets) -> None:
        email, password = self._credentials(secrets)
        browser.goto("https://secure.indeed.com/auth")
        try:
            browser.type_secret("#ifl-InputFormField-ihl-useId, input[type=email]", email)
            self._click_first(browser, ["button:has-text('Continue')",
                                         "button[type=submit]"])
            browser.page.wait_for_timeout(1000)
            pw = browser.page.locator("input[type=password]").first
            if pw.count() and pw.is_visible():
                browser.type_secret("input[type=password]", password)
                self._click_first(browser, ["button[type=submit]",
                                             "button:has-text('Sign in')"])
            # Email code challenge:
            otp = browser.page.locator("input[autocomplete='one-time-code']").first
            if otp.count() and otp.is_visible():
                browser.submit_otp(
                    "input[autocomplete='one-time-code']",
                    sender_contains="indeed.com",
                    subject_contains="verification",
                )
        except Exception as exc:
            print(f"[indeed] login flow needs tuning: {exc}")
        browser.save_state()

    def open_form(self, browser, job_url: str) -> None:
        browser.goto(job_url)
        # INVARIANT: an application is only ever sent inside submit(). Indeed's
        # "Apply now" OPENS the smartapply multi-step form (contact info,
        # screening questions, resume, then a Review -> Submit step); it does not
        # itself submit, so clicking it here is safe. The final submit happens in
        # submit(), after the human approval gate + typed 'submit' confirmation.
        self._click_first(
            browser,
            ["button:has-text('Apply now')", "#indeedApplyButton",
             "button:has-text('Apply')"],
            timeout=8000,
        )
        browser.page.wait_for_timeout(1500)

    def advance(self, browser) -> bool:
        submit = browser.page.locator(
            "button:has-text('Submit application'), button:has-text('Submit')"
        ).first
        if submit.count() and submit.is_visible():
            return False
        if self._click_first(
            browser,
            ["button:has-text('Continue')", "button[type=submit]"],
            timeout=4000,
        ):
            browser.page.wait_for_timeout(900)
            return True
        return False

    def submit(self, browser) -> None:
        if not self._click_first(
            browser,
            ["button:has-text('Submit application')", "button:has-text('Submit')"],
        ):
            raise RuntimeError("Indeed: submit button not found.")
        browser.page.wait_for_timeout(1500)
