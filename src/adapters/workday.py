"""Workday adapter (*.myworkdayjobs.com / *.myworkdaysite.com).

Workday is a multi-step wizard (My Information -> My Experience -> Application
Questions -> Voluntary Disclosures -> Review -> Submit) and each company is a
separate tenant with its OWN account. Because of that, credentials are per
company: set WORKDAY_<COMPANY>_EMAIL / WORKDAY_<COMPANY>_PASSWORD in .env and
pass company=... when constructing the applicator, or set a default
WORKDAY_EMAIL / WORKDAY_PASSWORD.

This is a working skeleton: login, account creation, and the Next/Submit loop are
wired, but Workday's DOM varies per tenant — verify the TODO selectors on first
run. Workday inputs often use data-automation-id attributes, which the generic
extractor reads via their labels.
"""
from __future__ import annotations

import os
from urllib.parse import urlparse

from .base import BaseAdapter


class WorkdayAdapter(BaseAdapter):
    name = "workday"
    env_prefix = "WORKDAY"
    is_multi_step = True
    auto_login = False  # login/account is reached through the Apply flow

    # TUNED selectors (verified against a live myworkdayjobs.com tenant). Workday
    # renders every control with a stable ``data-automation-id``; we target those
    # and NEVER a generic ``input[type=text]`` / first-text-input heuristic — the
    # sign-in form plants an ``input[data-automation-id='beecatcher']`` HONEYPOT
    # (type=text, empty autocomplete) that flags the session as a bot if filled.
    _EMAIL_SELECTOR = "input[data-automation-id='email']"
    _PASSWORD_SELECTOR = "input[data-automation-id='password']"
    _SIGNIN_SUBMIT_SELECTOR = "button[data-automation-id='signInSubmitButton']"
    _OTP_SELECTOR = "input[data-automation-id='verificationCode']"
    #: Controls that REVEAL the sign-in form (the apply page can default to a
    #: Create-Account view, so a "Sign In" switch is needed to show the login form).
    _SIGNIN_SWITCH_SELECTORS = (
        "button[data-automation-id='signInLink']",
        "a[data-automation-id='signInLink']",
        "button:has-text('Sign In')",
    )
    #: Visible markers that the sign-in form itself is on screen (=> NOT logged in).
    _SIGNIN_FORM_SELECTORS = (
        _EMAIL_SELECTOR,
        _PASSWORD_SELECTOR,
        _SIGNIN_SUBMIT_SELECTOR,
    )
    #: Visible markers that the multi-step apply wizard is showing (=> logged in).
    _WIZARD_SELECTORS = (
        "button[data-automation-id='pageFooterNextButton']",
        "[data-automation-id='progressBar']",
    )

    @classmethod
    def matches(cls, url: str) -> bool:
        u = url.lower()
        return "myworkdayjobs.com" in u or "myworkdaysite.com" in u

    def _creds(self, secrets):
        company = os.environ.get("WORKDAY_COMPANY", "").upper()
        if company:
            email = os.environ.get(f"WORKDAY_{company}_EMAIL", "")
            pw = os.environ.get(f"WORKDAY_{company}_PASSWORD", "")
            if email and pw:
                return email, pw
        return self._credentials(secrets)

    def login(self, browser, secrets) -> None:
        # Resolve creds FIRST (outside the try) so a missing-credentials
        # RuntimeError propagates to the caller (the applicator degrades to its
        # generic auth path / human park); it is never swallowed as "tuning".
        email, password = self._creds(secrets)
        # The apply page can DEFAULT to a Create-Account view; click a "Sign In"
        # switch so the login form is visible before we fill it.
        self._click_first(browser, list(self._SIGNIN_SWITCH_SELECTORS), timeout=4000)
        try:
            # TUNED selectors ONLY. NEVER a generic input[type=text] / first-input
            # heuristic: that would fill the beecatcher honeypot and flag the bot.
            # (The email field is type=text/autocomplete=email, not type=email.)
            browser.type_secret(self._EMAIL_SELECTOR, email)
            browser.type_secret(self._PASSWORD_SELECTOR, password)
            self._click_first(browser, [self._SIGNIN_SUBMIT_SELECTOR])
            browser.page.wait_for_timeout(1500)
            # Email verification code challenge (code read from Gmail by the code):
            otp = browser.page.locator(self._OTP_SELECTOR).first
            if otp.count() and otp.is_visible():
                browser.submit_otp(self._OTP_SELECTOR, subject_contains="verification")
                self._click_first(browser, ["button:has-text('Submit')",
                                             "button[type=submit]"])
        except Exception as exc:
            print(f"[workday] login needs tuning for this tenant: {exc}")
        browser.save_state()

    def auth_logged_in_probe(self, browser) -> bool | None:
        """NON-navigating logged-in signal for AuthResolver's success gate
        (red-team #3): reads ONLY the page already loaded — never ``goto``.

        Returns False while the Workday sign-in form is still on screen, True once
        it is gone / the apply wizard is showing, and None (no opinion) when it
        cannot tell — so the resolver falls back to its DOM/URL wall probe.
        """
        page = getattr(browser, "page", None)
        if page is None:
            return None

        def _visible(sel: str) -> bool:
            try:
                loc = page.locator(sel).first
                return bool(loc.count() and loc.is_visible())
            except Exception:
                return False

        try:
            if any(_visible(sel) for sel in self._SIGNIN_FORM_SELECTORS):
                return False  # sign-in form still showing => not logged in
            if any(_visible(sel) for sel in self._WIZARD_SELECTORS):
                return True   # the apply wizard is on screen => logged in
        except Exception:
            return None
        return None

    def open_form(self, browser, job_url: str) -> None:
        # INVARIANT: an application is only ever sent inside submit(). Workday's
        # "Apply" / "Apply Manually" only OPEN the multi-step wizard (My
        # Information -> ... -> Review -> Submit); neither submits an application,
        # so clicking them here is safe. The real submit is the final wizard
        # button, clicked in submit() after human approval + 'submit'.
        #
        # RESUME IDEMPOTENCY: in service mode the worker re-runs open_form from the
        # top every time the phone taps "Done" (needs_login -> opening -> re-open).
        # If the human already signed in on the live browser, the apply wizard is
        # on screen. Navigating back to the posting (goto below) and re-revealing
        # the sign-in form would WIPE that and manufacture a fresh login wall on
        # every resume — the job loops needs_login -> opening -> needs_login until
        # it runs out of tries and fails ("application returned not-ok"). So if we
        # are already inside the wizard, stay put and let the wall loop see a clear
        # page. (auth_logged_in_probe reads only the current page, never navigates.)
        #
        # SAME-HOST GUARD (review #1): only skip when the wizard on screen belongs to
        # THIS job's Workday tenant. A leftover wizard from a *previous* job would
        # otherwise make us silently work the wrong posting — so if the host differs
        # (or we can't tell) we fall through and navigate to job_url as usual.
        cur = getattr(browser, "page", None)
        if cur is not None and self.auth_logged_in_probe(browser) is True:
            try:
                same_host = urlparse(getattr(cur, "url", "") or "").netloc \
                    == urlparse(job_url).netloc
            except Exception:
                same_host = False
            if same_host:
                return
        browser.goto(job_url)
        page = browser.page
        _am_sel = "[data-automation-id='applyManually']"
        # Let the page's JS wire up the "Apply" menu handler before we click, else
        # the click fires on a dead button and nothing opens.
        try:
            page.wait_for_selector("a[data-automation-id='adventureButton']",
                                   state="visible", timeout=10000)
        except Exception:
            pass
        page.wait_for_timeout(1200)
        # Click "Apply" (opens a small async menu) and WAIT for the "Apply Manually"
        # item to render. The menu can fail to open on the first click, so retry the
        # Apply click until the item appears (or we run out of tries). Some tenants
        # navigate straight to the apply page with no menu — then applyManually never
        # shows and we just fall through.
        for _ in range(3):
            self._click_first(browser,
                              ["a[data-automation-id='adventureButton']",
                               "button:has-text('Apply')",
                               "a:has-text('Apply')"], timeout=8000)
            try:
                page.wait_for_selector(_am_sel, state="visible", timeout=3500)
                break
            except Exception:
                page.wait_for_timeout(700)
        # The reliable "Apply Manually" control is the data-automation-id; the old
        # text selectors stay only as extra fallbacks AFTER it. It navigates to
        # .../apply/applyManually (the sign-in / create-account page).
        page.wait_for_timeout(700)  # let the menu finish animating before clicking
        try:
            # force=True: the menu item is "visible" but Workday's overlay/animation
            # blocks the normal actionability (pointer-events) check, so a plain click
            # times out. A forced click dispatches at the element center and works.
            page.locator(_am_sel).first.click(timeout=5000, force=True)
        except Exception:
            self._click_first(browser,
                              ["a:has-text('Apply Manually')",
                               "button:has-text('Apply Manually')"], timeout=4000)
        # Wait for the apply (sign-in/account) page to load.
        try:
            page.wait_for_url("**/apply/**", timeout=8000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        # If an existing Workday session cookie already signed us in, "Apply
        # Manually" lands straight on the wizard (no sign-in page). Revealing a
        # sign-in form here would manufacture a login wall on an authenticated
        # session, so bail out the moment the wizard is on screen.
        if self.auth_logged_in_probe(browser) is True:
            return
        # The apply page DEFAULTS to a Create-Account view (no visible password), so
        # the wall detector would call it "clear" and skip the tuned login. Reveal
        # the SIGN-IN form so email+password are on screen and the page classifies as
        # a login/account wall. (If we are already on the sign-in form, this is a
        # harmless no-op; login() re-checks before typing.)
        try:
            pw_visible = page.locator(self._PASSWORD_SELECTOR).first.is_visible()
        except Exception:
            pw_visible = False
        if not pw_visible:
            self._click_first(browser,
                              ["button[data-automation-id='signInLink']",
                               "a[data-automation-id='signInLink']",
                               "button:has-text('Sign In')",
                               "a:has-text('Sign In')"], timeout=4000)
            page.wait_for_timeout(1500)

    def _wait_for_step(self, browser, timeout_ms: int = 15000) -> None:
        """Workday loads each wizard step's fields ASYNCHRONOUSLY behind a
        "Loading" spinner. Reading fields during that window yields zero, which
        makes the applicator think the step is empty and wrongly advance past it
        (the "Step 1: no fillable fields" failure). Wait for the step's own form
        controls to render before extracting."""
        page = browser.page
        # 1. Let the loading spinner clear, if one is up.
        try:
            page.wait_for_selector(
                "[data-automation-id='activityRingLoader'], "
                "[data-automation-id='loadingPanel']",
                state="hidden", timeout=timeout_ms,
            )
        except Exception:
            pass
        # 2. Wait for at least one real, visible form control of the step. Workday
        #    renders every field with a data-automation-id; a wizard step always
        #    has one once it has loaded. (Review / disclosure steps may have none;
        #    the timeout then simply elapses and we extract what is there.)
        try:
            page.wait_for_selector(
                "input[data-automation-id]:not([data-automation-id='beecatcher']), "
                "select[data-automation-id], textarea[data-automation-id], "
                "button[data-automation-id='multiselectInputContainer'], "
                "div[data-automation-id='selectShell'] button",
                state="visible", timeout=timeout_ms,
            )
        except Exception:
            pass
        page.wait_for_timeout(600)  # let async widgets settle

    def get_fields(self, browser):
        self._wait_for_step(browser)
        return super().get_fields(browser)

    def advance(self, browser) -> bool:
        page = browser.page
        submit = page.locator(
            "button[data-automation-id='pageFooterNextButton']:has-text('Submit'), "
            "button:has-text('Submit')"
        ).first
        if submit.count() and submit.is_visible():
            return False
        if self._click_first(
            browser,
            ["button[data-automation-id='pageFooterNextButton']",
             "button:has-text('Save and Continue')",
             "button:has-text('Next')", "button:has-text('Continue')"],
        ):
            page.wait_for_timeout(1200)
            return True
        return False

    def submit(self, browser) -> None:
        if not self._click_first(
            browser,
            ["button[data-automation-id='pageFooterNextButton']:has-text('Submit')",
             "button:has-text('Submit')"],
        ):
            raise RuntimeError("Workday: submit button not found.")
        browser.page.wait_for_timeout(1500)
