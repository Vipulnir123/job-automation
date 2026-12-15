"""Tests for the page "wall" detector (src/wall_detector.py).

Hermetic: a tiny FakeProbe stands in for a real Playwright page, so there is no
browser, no network, no secrets. Each reason the engine cares about is covered,
plus the key false-positive guard (a nav "Log in" link must not be read as a
login wall).
"""
from __future__ import annotations

from src import wall_detector as wd
from src.wall_detector import (
    ACCOUNT,
    CAPTCHA,
    CLEAR,
    CONSENT,
    EMAIL_VERIFY,
    LOGIN,
    TWO_FA,
    WallResult,
    classify,
)


class FakeProbe:
    """Minimal Probe implementation driven by plain data."""

    def __init__(self, url="https://example.com/apply", title="", text="",
                 selectors=None, visible=None):
        self.url = url
        self._title = title
        self._text = text
        self._selectors = set(selectors or ())
        # Visible selectors are also "present"; an element can exist without
        # being visible (e.g. an invisible reCAPTCHA v3 badge in the DOM).
        self._visible = set(visible or ())
        self._selectors |= self._visible

    def title(self) -> str:
        return self._title

    def text(self) -> str:
        return self._text

    def has(self, selector: str) -> bool:
        return selector in self._selectors

    def visible(self, selector: str) -> bool:
        return selector in self._visible


# ---- captcha ------------------------------------------------------------

def test_cloudflare_just_a_moment_is_captcha():
    p = FakeProbe(
        url="https://jobs.example.com/apply",
        title="Just a moment...",
        text="Checking your browser before accessing the site.",
    )
    assert classify(p).reason == CAPTCHA


def test_visible_recaptcha_challenge_is_captcha():
    # An actual challenge popup (image grid) is visible -> the user must solve it.
    p = FakeProbe(
        text="Please complete the step below.",
        visible={"iframe[src*='recaptcha/api2/bframe']"},
    )
    assert classify(p).reason == CAPTCHA


def test_visible_recaptcha_checkbox_widget_is_captcha():
    p = FakeProbe(text="", visible={".g-recaptcha:not([data-size='invisible'])"})
    assert classify(p).reason == CAPTCHA


def test_invisible_recaptcha_v3_badge_is_not_captcha():
    # Greenhouse (and most ATS) embed invisible reCAPTCHA v3: the badge + hidden
    # token field exist in the DOM but there is NOTHING for a human to solve.
    # This must read as a normal form, not a captcha wall (the false positive
    # that parked real applications on "verify you are human").
    p = FakeProbe(
        text="First name  Last name  Email  Submit application",
        selectors={
            "iframe[src*='recaptcha']",       # present but passive
            ".grecaptcha-badge",
            "textarea.g-recaptcha-response",
        },
        # nothing visible -> no challenge
    )
    assert classify(p).reason == CLEAR


def test_turnstile_challenge_form_is_captcha():
    p = FakeProbe(text="", selectors={"#challenge-form"})
    assert classify(p).reason == CAPTCHA


# ---- login --------------------------------------------------------------

def test_password_field_is_login():
    p = FakeProbe(
        url="https://careers.example.com/portal",
        text="Welcome back. Enter your credentials.",
        selectors={"input[type='password']"},
    )
    assert classify(p).reason == LOGIN


def test_login_url_is_login():
    p = FakeProbe(url="https://careers.example.com/login", text="Welcome back.")
    assert classify(p).reason == LOGIN


# ---- account ------------------------------------------------------------

def test_register_url_is_account():
    p = FakeProbe(
        url="https://careers.example.com/register",
        text="Join our talent community.",
    )
    assert classify(p).reason == ACCOUNT


def test_create_account_text_is_account():
    p = FakeProbe(text="Create an account to continue your application.")
    assert classify(p).reason == ACCOUNT


# ---- email_verify -------------------------------------------------------

def test_verify_your_email_is_email_verify():
    p = FakeProbe(text="Verify your email to continue. We sent a link to your inbox.")
    assert classify(p).reason == EMAIL_VERIFY


# ---- 2fa ----------------------------------------------------------------

def test_enter_the_code_is_2fa():
    p = FakeProbe(text="Enter the code we sent to your phone.")
    assert classify(p).reason == TWO_FA


def test_authenticator_app_is_2fa():
    p = FakeProbe(text="Open your authenticator app and enter the verification code.")
    assert classify(p).reason == TWO_FA


# ---- consent ------------------------------------------------------------

def test_consent_gate_is_consent_low_confidence():
    p = FakeProbe(
        text="I agree to the terms and the privacy policy before applying.",
        selectors={"input[type='checkbox'][required]"},
    )
    result = classify(p)
    assert result.reason == CONSENT
    assert result.confidence < 1.0


def test_privacy_policy_mention_without_gate_is_clear():
    # Privacy-policy text in a footer, no gate element -> not a consent wall.
    p = FakeProbe(
        text="By applying you accept our privacy policy. First name Last name Email",
        selectors={"input[type='text']"},
    )
    assert classify(p).reason == CLEAR


# ---- clear --------------------------------------------------------------

def test_plain_job_form_is_clear():
    p = FakeProbe(
        url="https://careers.example.com/apply/123",
        title="Apply - Software Engineer",
        text="First name Last name Email address Resume Cover letter Submit application",
        selectors={"input[type='text']", "input[type='email']"},
    )
    assert classify(p).reason == CLEAR


def test_nav_login_link_without_password_is_clear():
    # A page whose only "Log in" is a nav link, with a normal form and no
    # password field, must NOT be a false-positive login wall.
    p = FakeProbe(
        url="https://careers.example.com/apply/123",
        title="Apply - Data Analyst",
        text="Home Jobs Log in | Apply now. First name Last name Email Submit",
        selectors={"input[type='text']", "input[type='email']"},
    )
    assert classify(p).reason == CLEAR


# ---- shape --------------------------------------------------------------

def test_result_carries_prompt_and_is_wallresult():
    result = classify(FakeProbe(title="Just a moment..."))
    assert isinstance(result, WallResult)
    assert result.reason == CAPTCHA
    assert result.prompt  # non-empty human instruction


def test_every_reason_has_a_prompt():
    assert wd.REASONS == set(wd.PROMPTS)
