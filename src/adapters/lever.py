"""Lever adapter (jobs.lever.co). Single-page form, no login required.

The job page is e.g. https://jobs.lever.co/<company>/<id>; the form is at that
URL + '/apply'.
"""
from __future__ import annotations

from .base import BaseAdapter


class LeverAdapter(BaseAdapter):
    name = "lever"

    @classmethod
    def matches(cls, url: str) -> bool:
        return "lever.co" in url.lower()

    def open_form(self, browser, job_url: str) -> None:
        url = job_url
        if not url.rstrip("/").endswith("/apply"):
            url = url.rstrip("/") + "/apply"
        browser.goto(url)
        browser.page.wait_for_load_state("domcontentloaded")

    def submit(self, browser) -> None:
        if not self._click_first(
            browser,
            [
                "button#btn-submit",
                "button:has-text('Submit application')",
                "button[type=submit]",
            ],
        ):
            raise RuntimeError("Lever: submit button not found.")
        browser.page.wait_for_load_state("networkidle")
