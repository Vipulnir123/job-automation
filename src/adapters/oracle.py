"""Oracle Recruiting Cloud adapter (Oracle HCM / 'Taleo' successor).

URLs look like https://<tenant>.fa.<dc>.oraclecloud.com/.../CandidateExperience/...
or careers pages ending in /job/apply. Multi-step wizard similar to Workday.
Account is per employer. Set ORACLE_EMAIL / ORACLE_PASSWORD (or per-company
ORACLE_<COMPANY>_*). Working skeleton — verify TODO selectors live.
"""
from __future__ import annotations

import os

from .base import BaseAdapter


class OracleAdapter(BaseAdapter):
    name = "oracle"
    env_prefix = "ORACLE"
    is_multi_step = True
    auto_login = False  # login/account is reached through the Apply flow

    @classmethod
    def matches(cls, url: str) -> bool:
        u = url.lower()
        return "oraclecloud.com" in u or "/candidateexperience" in u

    def _creds(self, secrets):
        company = os.environ.get("ORACLE_COMPANY", "").upper()
        if company:
            email = os.environ.get(f"ORACLE_{company}_EMAIL", "")
            pw = os.environ.get(f"ORACLE_{company}_PASSWORD", "")
            if email and pw:
                return email, pw
        return self._credentials(secrets)

    def login(self, browser, secrets) -> None:
        email, password = self._creds(secrets)
        self._click_first(browser, ["button:has-text('Sign In')",
                                     "a:has-text('Sign In')"], timeout=4000)
        try:
            browser.type_secret("input[type=email], input[name='userId']", email)
            browser.type_secret("input[type=password]", password)
            self._click_first(browser, ["button:has-text('Sign In')",
                                         "button[type=submit]"])
            browser.page.wait_for_timeout(1500)
            otp = browser.page.locator("input[autocomplete='one-time-code']").first
            if otp.count() and otp.is_visible():
                browser.submit_otp("input[autocomplete='one-time-code']",
                                   subject_contains="verification")
        except Exception as exc:
            print(f"[oracle] login needs tuning for this tenant: {exc}")
        browser.save_state()

    def open_form(self, browser, job_url: str) -> None:
        # INVARIANT: an application is only ever sent inside submit(). Oracle's
        # "Apply" OPENS the multi-step Candidate Experience wizard (which ends in
        # a Review -> Submit step); it does not itself submit, so clicking it here
        # is safe. The real submit is the wizard's final button, clicked in
        # submit() after the human approval gate + typed 'submit' confirmation.
        browser.goto(job_url)
        self._click_first(browser,
                          ["button:has-text('Apply')", "a:has-text('Apply')"],
                          timeout=8000)
        browser.page.wait_for_timeout(1500)

    def advance(self, browser) -> bool:
        page = browser.page
        submit = page.locator("button:has-text('Submit')").first
        if submit.count() and submit.is_visible():
            return False
        if self._click_first(
            browser,
            ["button:has-text('Continue')", "button:has-text('Next')",
             "button:has-text('Save and Continue')"],
        ):
            page.wait_for_timeout(1200)
            return True
        return False

    def submit(self, browser) -> None:
        if not self._click_first(browser, ["button:has-text('Submit')"]):
            raise RuntimeError("Oracle: submit button not found.")
        browser.page.wait_for_timeout(1500)
