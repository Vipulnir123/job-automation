"""BaseAdapter — the contract every platform adapter follows.

Lifecycle the applicator drives (see src/applicator.py):

    adapter.login(browser, secrets)       # only if the site needs auth
    adapter.open_form(browser, job_url)   # navigate to the application form
    loop:
        fields  = adapter.get_fields(browser)
        answers = brain.answer_fields(...)
        <HUMAN REVIEW GATE>                # user approves/edits — not the adapter
        adapter.fill(browser, fields, approved)
        if not adapter.advance(browser):   # multi-step forms click Next
            break
    adapter.submit(browser)                # ONLY after approval
"""
from __future__ import annotations

from typing import Any

from .. import form_filler
from ..models import FieldAnswer, FormField


class BaseAdapter:
    name: str = "base"
    # Credentials env prefix in .env, e.g. "LINKEDIN". Empty = no login needed.
    env_prefix: str = ""
    is_multi_step: bool = False
    # True  -> the site has a dedicated login page; the code can sign in up front
    #          (LinkedIn, Naukri). login() navigates there itself.
    # False -> login is reached THROUGH the apply flow / needs an account created
    #          (Workday, Oracle, Indeed). The human signs in in the visible window;
    #          the code must NOT pre-login on a blank page.
    auto_login: bool = True

    def __init__(self, settings: dict[str, Any]):
        self.settings = settings

    # --- platform detection ---------------------------------------------
    @classmethod
    def matches(cls, url: str) -> bool:  # pragma: no cover - overridden
        return False

    # --- auth ------------------------------------------------------------
    def login(self, browser, secrets) -> None:
        """Log in if needed. Default: no-op (public form)."""
        return None

    def _credentials(self, secrets, env_prefix: str | None = None):
        """Fetch (email, password) with a friendly message if they're unset.

        secrets.credentials_for() raises RuntimeError when the env vars are
        missing; this wraps it so the user sees a clear one-line instruction
        instead of a bare traceback, then re-raises a clear error.
        """
        prefix = env_prefix or self.env_prefix
        try:
            return secrets.credentials_for(prefix)
        except RuntimeError:
            print(
                f"! Missing credentials for {self.name}. "
                f"Set {prefix}_EMAIL / {prefix}_PASSWORD in .env to sign in."
            )
            raise RuntimeError(
                f"{self.name}: set {prefix}_EMAIL / {prefix}_PASSWORD in .env"
            ) from None

    def logged_in(self, browser) -> bool:
        return True

    # --- navigation ------------------------------------------------------
    def open_form(self, browser, job_url: str) -> None:
        """Navigate to the page that holds the application form."""
        browser.goto(job_url)

    # --- fields (default = generic HTML extraction) ----------------------
    def get_fields(self, browser) -> list[FormField]:
        return form_filler.extract_fields(browser.page)

    def fill(
        self, browser, fields: list[FormField], answers: list[FieldAnswer],
        documents: dict[str, str] | None = None,
    ) -> list[str]:
        return form_filler.apply_answers(
            browser.page, fields, answers, documents=documents
        )

    # --- multi-step support ---------------------------------------------
    def advance(self, browser) -> bool:
        """Click Next/Continue on a multi-step form. Return True if a new step
        loaded (more fields to fill), False if we're on the final step."""
        return False

    # --- submit (only called after human approval) -----------------------
    def submit(self, browser) -> None:  # pragma: no cover - overridden
        raise NotImplementedError(
            f"{self.name}: submit() not implemented yet. Fill it in once you've "
            "tested this platform's final button."
        )

    # --- small shared helper --------------------------------------------
    def _click_first(self, browser, selectors: list[str], timeout: int = 5000) -> bool:
        for sel in selectors:
            loc = browser.page.locator(sel).first
            try:
                if loc.count() and loc.is_visible():
                    loc.click(timeout=timeout)
                    return True
            except Exception:
                continue
        return False
