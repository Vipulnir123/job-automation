"""Tests for src/adapters :: pick_adapter — platform detection by URL."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.adapters import pick_adapter

CASES = [
    ("https://boards.greenhouse.io/acme/jobs/123", "greenhouse"),
    ("https://job-boards.greenhouse.io/acme/jobs/456", "greenhouse"),
    ("https://jobs.lever.co/acme/abc-123", "lever"),
    ("https://jobs.lever.co/acme/abc-123/apply", "lever"),
    ("https://www.linkedin.com/jobs/view/123456", "linkedin"),
    ("https://www.naukri.com/job-listings-backend-dev", "naukri"),
    ("https://www.indeed.com/viewjob?jk=deadbeef", "indeed"),
    ("https://acme.myworkdayjobs.com/en-US/careers/job/123", "workday"),
    ("https://acme.wd5.myworkdaysite.com/recruiting/acme/careers", "workday"),
    ("https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/job/1", "oracle"),
    ("https://careers.example.com/CandidateExperience/apply", "oracle"),
    # Unknown ATS -> generic catch-all.
    ("https://careers.acme.com/job/123/apply", "generic"),
    ("https://example.org/", "generic"),
]


@pytest.mark.parametrize("url,expected", CASES)
def test_pick_adapter(url, expected):
    assert pick_adapter(url).name == expected


def test_generic_matches_anything():
    from src.adapters.generic import GenericAdapter

    assert GenericAdapter.matches("https://literally-anything.example") is True


# -- auth_logged_in_probe: NON-navigating success signal (red-team #3) -------
# These lock that the probe reads ONLY the already-loaded page: it must never
# call goto(), and must return True/False/None from pure URL + DOM inspection.

class _FakeLoc:
    def __init__(self, present=False, visible=True):
        self._present = present
        self._visible = visible

    @property
    def first(self):
        return self

    def count(self):
        return 1 if self._present else 0

    def is_visible(self):
        return self._visible


class _FakePage:
    def __init__(self, url, present_selectors=()):
        self.url = url
        self._present = set(present_selectors)

    def locator(self, sel):
        return _FakeLoc(present=sel in self._present)


class _FakeBrowser:
    """A browser whose goto() FAILS the test if the probe ever navigates."""

    def __init__(self, page):
        self.page = page

    def goto(self, url):  # pragma: no cover - must never be called
        raise AssertionError("auth_logged_in_probe must not navigate")


def _probe_adapter(adapter_cls):
    return adapter_cls({})


def test_linkedin_probe_true_from_signed_in_dom():
    from src.adapters.linkedin import LinkedInAdapter

    a = _probe_adapter(LinkedInAdapter)
    page = _FakePage("https://www.linkedin.com/jobs/view/123",
                     present_selectors={"img.global-nav__me-photo"})
    assert a.auth_logged_in_probe(_FakeBrowser(page)) is True


def test_linkedin_probe_true_from_feed_url():
    from src.adapters.linkedin import LinkedInAdapter

    a = _probe_adapter(LinkedInAdapter)
    page = _FakePage("https://www.linkedin.com/feed/")
    assert a.auth_logged_in_probe(_FakeBrowser(page)) is True


def test_linkedin_probe_false_on_login_page():
    from src.adapters.linkedin import LinkedInAdapter

    a = _probe_adapter(LinkedInAdapter)
    page = _FakePage("https://www.linkedin.com/login")
    assert a.auth_logged_in_probe(_FakeBrowser(page)) is False


def test_linkedin_probe_false_on_checkpoint():
    from src.adapters.linkedin import LinkedInAdapter

    a = _probe_adapter(LinkedInAdapter)
    page = _FakePage("https://www.linkedin.com/checkpoint/challenge/")
    assert a.auth_logged_in_probe(_FakeBrowser(page)) is False


def test_linkedin_probe_none_when_unsure_and_offsite():
    from src.adapters.linkedin import LinkedInAdapter

    a = _probe_adapter(LinkedInAdapter)
    # Off LinkedIn entirely -> no opinion.
    assert a.auth_logged_in_probe(_FakeBrowser(_FakePage("https://acme.com/x"))) is None
    # On a LinkedIn page with no marker and no telltale URL -> no opinion.
    page = _FakePage("https://www.linkedin.com/jobs/view/999")
    assert a.auth_logged_in_probe(_FakeBrowser(page)) is None


def test_naukri_probe_true_and_false_and_none():
    from src.adapters.naukri import NaukriAdapter

    a = _probe_adapter(NaukriAdapter)
    signed_in = _FakePage("https://www.naukri.com/job-listings-x",
                          present_selectors={"a[href*='/mnjuser/homepage']"})
    assert a.auth_logged_in_probe(_FakeBrowser(signed_in)) is True
    assert a.auth_logged_in_probe(
        _FakeBrowser(_FakePage("https://www.naukri.com/mnjuser/homepage"))) is True
    assert a.auth_logged_in_probe(
        _FakeBrowser(_FakePage("https://www.naukri.com/nlogin/login"))) is False
    assert a.auth_logged_in_probe(
        _FakeBrowser(_FakePage("https://www.naukri.com/job-listings-x"))) is None
    assert a.auth_logged_in_probe(
        _FakeBrowser(_FakePage("https://example.com/"))) is None


# -- Workday: TUNED data-automation-id selectors (honeypot-safe) -------------
# A recording fake browser/page: clicks and typed-into selectors are captured so
# we can assert open_form clicks the right controls and login NEVER touches the
# beecatcher honeypot or any generic text-input selector.

class _RecLoc:
    def __init__(self, sel, page):
        self._sel = sel
        self._page = page

    @property
    def first(self):
        return self

    def _present(self):
        return any(s in self._sel for s in self._page.visible)

    def count(self):
        return 1 if self._present() else 0

    def is_visible(self):
        return self._present()

    def click(self, timeout=None, force=None, **kwargs):
        self._page.clicks.append(self._sel)


class _RecPage:
    def __init__(self, url, visible):
        self.url = url
        self.visible = set(visible)
        self.clicks = []

    def locator(self, sel):
        return _RecLoc(sel, self)

    def wait_for_timeout(self, ms):
        pass

    def wait_for_selector(self, sel, state=None, timeout=None):
        # Mirrors Playwright: resolve when the selector is "visible", else time out.
        if any(s in sel for s in self.visible):
            return _RecLoc(sel, self)
        raise TimeoutError(f"wait_for_selector timeout: {sel}")

    def wait_for_url(self, pattern, timeout=None):
        return None


class _RecBrowser:
    def __init__(self, page):
        self.page = page
        self.typed = []        # (selector, value) pairs — code-typed secrets
        self.goto_calls = []
        self.saved = False
        self.otp_selectors = []

    def goto(self, url):
        self.goto_calls.append(url)

    def type_secret(self, selector, value):
        self.typed.append((selector, value))

    def submit_otp(self, selector, **kwargs):
        self.otp_selectors.append(selector)

    def save_state(self):
        self.saved = True


def _workday():
    from src.adapters.workday import WorkdayAdapter
    return WorkdayAdapter({})


def test_workday_open_form_clicks_adventure_then_apply_manually():
    # adventureButton (the visible Apply trigger) then the applyManually
    # data-automation-id — the reliable control, clicked BEFORE the text fallbacks.
    page = _RecPage("https://acme.myworkdayjobs.com/job/1",
                    visible={"data-automation-id='adventureButton'",
                             "data-automation-id='applyManually'"})
    br = _RecBrowser(page)
    _workday().open_form(br, "https://acme.myworkdayjobs.com/job/1")
    assert br.goto_calls == ["https://acme.myworkdayjobs.com/job/1"]
    assert page.clicks == [
        "a[data-automation-id='adventureButton']",
        "[data-automation-id='applyManually']",
    ]


def test_workday_open_form_reveals_signin_when_password_hidden():
    # The apply page defaults to Create-Account (no visible password); open_form must
    # click a "Sign In" switch so the login form (and thus the login wall) is shown.
    page = _RecPage("https://acme.myworkdayjobs.com/job/1",
                    visible={"data-automation-id='adventureButton'",
                             "data-automation-id='applyManually'",
                             "data-automation-id='signInLink'"})  # password NOT visible
    _workday().open_form(_RecBrowser(page), "https://acme.myworkdayjobs.com/job/1")
    assert "button[data-automation-id='signInLink']" in page.clicks


def test_workday_open_form_skips_signin_reveal_when_password_already_shown():
    # If the sign-in form (password) is already visible, do NOT click Sign In again.
    page = _RecPage("https://acme.myworkdayjobs.com/job/1",
                    visible={"data-automation-id='adventureButton'",
                             "data-automation-id='applyManually'",
                             "data-automation-id='password'"})
    _workday().open_form(_RecBrowser(page), "https://acme.myworkdayjobs.com/job/1")
    assert not any("signInLink" in c or "Sign In" in c for c in page.clicks)


def test_workday_open_form_noop_when_already_in_wizard():
    # RESUME IDEMPOTENCY (the Amadeus bug): in service mode the worker re-runs
    # open_form from the top every time the phone taps "Done". If the human already
    # signed in on the live browser, the apply wizard is on screen. open_form must
    # then NOT navigate away (goto) or re-reveal a sign-in form — doing so wipes the
    # login and re-manufactures a login wall on every resume, looping the job to a
    # "not-ok" failure. It must return immediately and leave the wizard intact.
    page = _RecPage("https://acme.myworkdayjobs.com/en-US/apply/applyManually",
                    visible={"data-automation-id='pageFooterNextButton'"})  # wizard
    br = _RecBrowser(page)
    _workday().open_form(br, "https://acme.myworkdayjobs.com/job/1")
    assert br.goto_calls == []   # did NOT navigate away from the logged-in wizard
    assert page.clicks == []     # did NOT re-click Apply / Apply Manually / Sign In


def test_workday_open_form_navigates_when_wizard_is_a_different_tenant():
    # SAME-HOST GUARD: a leftover wizard from a PREVIOUS job on a DIFFERENT Workday
    # tenant must NOT make open_form skip this job — the host differs, so it must
    # still navigate to job_url (otherwise the worker silently works the wrong post).
    page = _RecPage("https://other.myworkdayjobs.com/en-US/apply/applyManually",
                    visible={"data-automation-id='pageFooterNextButton'"})  # wizard
    br = _RecBrowser(page)
    _workday().open_form(br, "https://acme.myworkdayjobs.com/job/1")
    assert br.goto_calls == ["https://acme.myworkdayjobs.com/job/1"]  # DID navigate


def test_workday_login_uses_tuned_selectors_and_never_beecatcher():
    # The sign-in switch, the two tuned data-automation-id fields, the tuned
    # submit button — and NEVER the beecatcher honeypot nor a generic text input.
    page = _RecPage(
        "https://acme.myworkdayjobs.com/apply/applyManually",
        visible={"data-automation-id='signInLink'",
                 "data-automation-id='email'",
                 "data-automation-id='password'",
                 "data-automation-id='signInSubmitButton'"},
    )
    br = _RecBrowser(page)
    secrets = SimpleNamespace(
        credentials_for=lambda prefix: ("you@example.com", "s3cr3t"))
    _workday().login(br, secrets)

    # ONLY the two tuned selectors were typed into, in order.
    assert br.typed == [
        ("input[data-automation-id='email']", "you@example.com"),
        ("input[data-automation-id='password']", "s3cr3t"),
    ]
    # The honeypot and any generic text-input heuristic were NEVER touched.
    joined = " ".join(sel for sel, _ in br.typed)
    assert "beecatcher" not in joined
    assert "input[type=text]" not in joined and "type=email" not in joined
    # Sign-in switch + the tuned submit were clicked; state saved.
    assert "button[data-automation-id='signInLink']" in page.clicks
    assert "button[data-automation-id='signInSubmitButton']" in page.clicks
    assert br.saved is True


def test_workday_auth_probe_false_on_signin_true_on_wizard_none_otherwise():
    a = _workday()
    signin = _RecBrowser(_RecPage(
        "https://acme.myworkdayjobs.com/apply",
        visible={"data-automation-id='email'"}))
    assert a.auth_logged_in_probe(signin) is False
    wizard = _RecBrowser(_RecPage(
        "https://acme.myworkdayjobs.com/apply/applyManually",
        visible={"data-automation-id='pageFooterNextButton'"}))
    assert a.auth_logged_in_probe(wizard) is True
    blank = _RecBrowser(_RecPage("https://acme.myworkdayjobs.com/x", visible=set()))
    assert a.auth_logged_in_probe(blank) is None


# -- Greenhouse embedded detection + adapter re-detection ----------------------

def test_greenhouse_matches_embedded_gh_params():
    from src.adapters.greenhouse import GreenhouseAdapter as GH
    assert GH.matches("https://stripe.com/jobs/search?gh_jid=8130876")   # embed on company domain
    assert GH.matches("https://acme.com/careers?gh_src=abc123")
    assert GH.matches("https://boards.greenhouse.io/foo/jobs/1")          # classic
    assert GH.matches("https://grnh.se/abc")
    assert not GH.matches("https://careers.qualcomm.com/careers?pid=123")  # unrelated


class _ProbeLoc:
    def __init__(self, n): self._n = n
    def count(self): return self._n

class _ProbePage:
    def __init__(self, n): self._n = n
    def locator(self, sel): return _ProbeLoc(self._n)

class _ProbeBrowser:
    def __init__(self, n): self.page = _ProbePage(n)


def test_redetect_upgrades_generic_when_greenhouse_embed_present():
    from src.adapters import redetect_adapter, GenericAdapter
    out = redetect_adapter(GenericAdapter({}), _ProbeBrowser(1))  # DOM probe hits
    assert out.name == "greenhouse"


def test_redetect_keeps_generic_when_no_embed():
    from src.adapters import redetect_adapter, GenericAdapter
    gen = GenericAdapter({})
    assert redetect_adapter(gen, _ProbeBrowser(0)) is gen           # nothing changes


def test_redetect_never_overrides_a_specific_adapter():
    from src.adapters import redetect_adapter
    from src.adapters.workday import WorkdayAdapter
    wd = WorkdayAdapter({})
    assert redetect_adapter(wd, _ProbeBrowser(1)) is wd             # URL match stands
