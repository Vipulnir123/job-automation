"""Greenhouse adapter (boards.greenhouse.io / job-boards.greenhouse.io and
embedded Greenhouse forms). Single-page form, no login required.

Greenhouse forms are frequently EMBEDDED on a company's own domain — either via a
``gh_jid=`` URL (e.g. stripe.com/jobs/search?gh_jid=...) or as an ``<iframe
src="...greenhouse.io...">`` / ``#grnhse_app`` div. When the form lives in that
child iframe the generic whole-page extractor sees nothing, so this adapter runs
extraction/fill/submit INSIDE the Greenhouse frame (a Playwright Frame is
duck-compatible with the form_filler engine — it has .evaluate and .locator).
"""
from __future__ import annotations

from .. import form_filler
from .base import BaseAdapter


class GreenhouseAdapter(BaseAdapter):
    name = "greenhouse"

    @classmethod
    def matches(cls, url: str) -> bool:
        u = url.lower()
        return (
            "greenhouse.io" in u
            or "grnh.se" in u
            # Embedded on a company domain: the canonical Greenhouse job-id param
            # (and its source token) ride on the host URL even when the host is
            # e.g. stripe.com. Routing here lets open_form reveal the form and the
            # frame-aware get_fields read it.
            or "gh_jid=" in u
            or "gh_src=" in u
        )

    # -- frame handling ---------------------------------------------------
    def _gh_frame(self, browser):
        """The frame that actually holds the Greenhouse form. When Greenhouse is
        embedded as an <iframe src="...greenhouse.io...">, the fields live in that
        child frame; otherwise the main page frame is correct.

        Order matters: a CLASSIC host (job-boards.greenhouse.io/...) renders the
        form in the MAIN page, so check that first; only an EMBEDDED form (on a
        company domain) lives in the iframe. Resolving the iframe ELEMENT ->
        content_frame() is reliable even right after navigation, before
        page.frames is populated (the race that read the bare host page -> 0)."""
        page = browser.page
        _FORM_SEL = (
            "#application_form, #application-form, form.application--form, "
            ".application--form, input#first_name, input[name*='first_name'], "
            "input[autocomplete='given-name']"
        )
        # 1. Classic host or already-inline form: extract from the main page.
        try:
            if page.query_selector(_FORM_SEL) is not None:
                return page
        except Exception:
            pass
        # 2. Embedded: resolve the greenhouse iframe's content frame.
        try:
            el = page.query_selector("iframe[src*='greenhouse.io']")
            if el is not None:
                cf = el.content_frame()
                if cf is not None:
                    return cf
        except Exception:
            pass
        # 3. Fallback: any greenhouse frame already registered.
        try:
            for fr in page.frames:
                if "greenhouse.io" in (fr.url or ""):
                    return fr
        except Exception:
            pass
        return page

    def open_form(self, browser, job_url: str) -> None:
        browser.goto(job_url)
        # INVARIANT: an application is only ever sent inside submit(). Greenhouse's
        # "Apply" control only REVEALS (or navigates to) the application form; it
        # never submits, so clicking it is safe and doesn't bypass the human gate.
        # On company-hosted pages (e.g. Stripe) the gh_jid URL is the job POSTING
        # and "Apply now" is a LINK to a separate /apply/ page that embeds the
        # Greenhouse form in an <iframe>. Cover both the reveal and the navigate.
        self._click_first(
            browser,
            ["a:has-text('Apply Now')", "a:has-text('Apply now')",
             "a:has-text('Apply')", "button:has-text('Apply')", "#apply_button"],
            timeout=4000,
        )
        try:
            browser.page.wait_for_load_state("domcontentloaded")
        except Exception:
            pass
        # Wait for the application form container OR the embedded Greenhouse iframe.
        try:
            browser.page.wait_for_selector(
                "#grnhse_app, #application_form, form#application-form, "
                ".application--form, iframe[src*='greenhouse.io']",
                timeout=10000,
            )
        except Exception:
            pass
        # When the form is inside a Greenhouse iframe, its fields load ASYNC after
        # the iframe element exists — wait for the form INSIDE that frame, else
        # get_fields races it and reads zero fields (the Stripe-embed bug).
        frame = self._gh_frame(browser)
        if frame is not browser.page:
            try:
                frame.wait_for_selector(
                    "#application_form, form, input[id*='first_name'], "
                    "input[name*='first_name'], input[autocomplete='given-name']",
                    timeout=10000,
                )
            except Exception:
                pass

    # -- fields / fill run INSIDE the greenhouse frame --------------------
    def get_fields(self, browser):
        frame = self._gh_frame(browser)
        fields = form_filler.extract_fields(frame)
        # If we read the bare host page and got nothing, an embedded Greenhouse
        # iframe may still be resolving — wait briefly and retry via the frame.
        if not fields and frame is browser.page:
            try:
                browser.page.wait_for_selector(
                    "iframe[src*='greenhouse.io']", timeout=6000)
                browser.page.wait_for_timeout(1500)
            except Exception:
                pass
            frame = self._gh_frame(browser)
            if frame is not browser.page:
                fields = form_filler.extract_fields(frame)
        return fields

    def fill(self, browser, fields, answers, documents=None):
        return form_filler.apply_answers(
            self._gh_frame(browser), fields, answers, documents=documents
        )

    def submit(self, browser) -> None:
        frame = self._gh_frame(browser)
        selectors = [
            "#submit_app",
            "input[type=submit][value*='Submit']",
            "button:has-text('Submit Application')",
            "button:has-text('Submit application')",
        ]
        clicked = False
        for sel in selectors:
            try:
                loc = frame.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=5000)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            raise RuntimeError("Greenhouse: submit button not found.")
        try:
            browser.page.wait_for_load_state("networkidle")
        except Exception:
            pass
