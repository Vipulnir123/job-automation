"""Tests for the generic login filler (src/login_form.py).

Hermetic: a dict-driven FakeProbe stands in for a real Playwright page, and a
FakeActions / FakeBrowser pair stands in for the imperative driver. No browser,
no network, no secrets reach any sink. Covers every classify_login_form branch,
every detect_login_outcome branch, the ambiguous "invalid email or password"
-> BAD_CREDENTIALS rule, and the hard rule that a signup form (and an SSO-only
form, and a CAPTCHA page) is NEVER submitted.
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from src import login_form as lf
from src.login_form import (
    BAD_CREDENTIALS,
    CAPTCHA,
    LoginFiller,
    LoginForm,
    LoginResult,
    NO_ACCOUNT,
    OTP_REQUIRED,
    SIGNUP,
    SINGLE,
    SSO_ONLY,
    STILL_ON_LOGIN,
    SUCCESS,
    TWO_STEP,
    UNKNOWN,
    WRONG_PASSWORD_CONFIRMED,
    classify_login_form,
    detect_login_outcome,
)


# ---- Fakes --------------------------------------------------------------

class FakeProbe:
    """Minimal Probe implementation driven by plain data (mirrors wall_detector)."""

    def __init__(self, url="https://site.example/login", title="", text="", selectors=None):
        self.url = url
        self._title = title
        self._text = text
        self._selectors = set(selectors or ())

    def title(self) -> str:
        return self._title

    def text(self) -> str:
        return self._text

    def has(self, selector: str) -> bool:
        return selector in self._selectors


@dataclass
class FakeCred:
    email: str = "you@example.com"
    password: str = "s3cr3t-never-logged"


class FakeBrowser:
    """Records type_secret calls so tests can assert a password was/was not typed."""

    def __init__(self):
        self.page = object()  # never touched when actions are injected
        self.secrets: list[tuple[str, str]] = []

    def type_secret(self, selector: str, value: str) -> None:
        self.secrets.append((selector, value))


class FakeActions:
    """Records every imperative action and lets a test steer the two-step poll."""

    def __init__(self, password_selector="input[type='password']", pwd_appears=True):
        self.calls: list[tuple] = []
        self._pwd_sel = password_selector
        self._pwd_appears = pwd_appears

    def fill_identifier(self, value):
        self.calls.append(("fill_identifier", value))
        return "input[type='email']"

    def password_selector(self):
        self.calls.append(("password_selector",))
        return self._pwd_sel

    def click_next(self):
        self.calls.append(("click_next",))
        return True

    def click_submit(self):
        self.calls.append(("click_submit",))
        return True

    def wait_for_password(self, timeout_s):
        self.calls.append(("wait_for_password", timeout_s))
        return self._pwd_appears

    def settle(self):
        self.calls.append(("settle",))

    def did(self, name) -> bool:
        return any(c[0] == name for c in self.calls)


def make_filler(probe, actions, browser=None):
    browser = browser or FakeBrowser()
    filler = LoginFiller(browser, probe=probe, actions=actions, password_timeout_s=8.0)
    return filler, browser


# ---- classify_login_form: every kind ------------------------------------

def test_classify_single_email_and_password():
    p = FakeProbe(
        text="Welcome back. Sign in.",
        selectors={"input[type='email']", "input[type='password']"},
    )
    form = classify_login_form(p)
    assert form.kind == SINGLE
    assert form.has_password and form.has_identifier


def test_classify_two_step_identifier_only():
    p = FakeProbe(text="Enter your email to continue.", selectors={"input[type='email']"})
    form = classify_login_form(p)
    assert form.kind == TWO_STEP
    assert form.has_identifier and not form.has_password


def test_classify_signup_from_confirm_password_field():
    # Has a confirm-password field -> SIGNUP even though a password box exists.
    p = FakeProbe(
        text="Create your account.",
        selectors={"input[type='password']", "input[name*='confirm' i]"},
    )
    form = classify_login_form(p)
    assert form.kind == SIGNUP
    assert form.has_signup_fields


def test_classify_signup_from_new_password_autocomplete():
    p = FakeProbe(selectors={"input[autocomplete='new-password']"})
    assert classify_login_form(p).kind == SIGNUP


def test_classify_signup_from_text():
    p = FakeProbe(text="Choose a password and confirm password to register.")
    assert classify_login_form(p).kind == SIGNUP


def test_classify_sso_only():
    p = FakeProbe(
        text="Continue with Google to sign in.",
        selectors={"a[href*='accounts.google.com']"},
    )
    form = classify_login_form(p)
    assert form.kind == SSO_ONLY
    assert form.has_sso and not form.has_password and not form.has_identifier


def test_classify_sso_button_beside_password_is_single():
    # Google button present, but a native password field exists -> SINGLE.
    p = FakeProbe(
        text="Sign in, or continue with Google.",
        selectors={"input[type='password']", "button[class*='google' i]"},
    )
    assert classify_login_form(p).kind == SINGLE


def test_classify_create_account_link_on_login_page_is_not_signup():
    # A plain "Create an account" link must NOT make us bail from a real login.
    p = FakeProbe(
        text="Sign in. New here? Create an account.",
        selectors={"input[type='email']", "input[type='password']"},
    )
    assert classify_login_form(p).kind == SINGLE


def test_classify_degenerate_page_defaults_single():
    p = FakeProbe(text="nothing useful here")
    assert classify_login_form(p).kind == SINGLE


# ---- detect_login_outcome: every branch ---------------------------------

def test_outcome_success_password_gone_and_left_login():
    p = FakeProbe(url="https://site.example/dashboard", text="Welcome to your dashboard.")
    assert detect_login_outcome("https://site.example/login", p) == SUCCESS


def test_outcome_unambiguous_wrong_password_is_confirmed():
    # An explicit, password-specific signal -> WRONG_PASSWORD_CONFIRMED, the ONLY
    # outcome Phase 4's destructive reset may fire on (locked decision #3).
    p = FakeProbe(
        url="https://site.example/login",
        text="Your password is incorrect. Try again.",
        selectors={"input[type='password']"},
    )
    assert detect_login_outcome("https://site.example/login", p) == WRONG_PASSWORD_CONFIRMED


def test_outcome_ambiguous_email_or_password_is_bad_credentials_never_no_account():
    # The locked rule: "invalid email or password" -> BAD_CREDENTIALS (parks),
    # never NO_ACCOUNT and never WRONG_PASSWORD_CONFIRMED (it is ambiguous).
    p = FakeProbe(
        url="https://site.example/login",
        text="Invalid email or password.",
        selectors={"input[type='password']"},
    )
    assert detect_login_outcome("https://site.example/login", p) == BAD_CREDENTIALS


def test_outcome_email_or_password_is_incorrect_parks_not_resets():
    # Tricky substring: "email or password is incorrect" CONTAINS the unambiguous
    # marker "password is incorrect", yet it is an email-OR-password phrase. It
    # must resolve to BAD_CREDENTIALS (park), NEVER WRONG_PASSWORD_CONFIRMED, so a
    # Phase-4 reset keyed off WRONG_PASSWORD_CONFIRMED can't fire on it.
    p = FakeProbe(
        url="https://site.example/login",
        text="The email or password is incorrect.",
        selectors={"input[type='password']"},
    )
    out = detect_login_outcome("https://site.example/login", p)
    assert out == BAD_CREDENTIALS
    assert out != WRONG_PASSWORD_CONFIRMED


@pytest.mark.parametrize("text", [
    "Invalid password or email",
    "Wrong password or username.",
    "Incorrect password or e-mail address.",
])
def test_outcome_reversed_password_or_email_parks_not_resets(text):
    # REVERSED word order: "password or email" (vs the forward "email or password").
    # These CONTAIN an unambiguous wrong-password substring ("invalid password",
    # "wrong password", ...) but ALSO name the email/username as the possibly-wrong
    # part, so they are AMBIGUOUS and must PARK as BAD_CREDENTIALS — NEVER
    # WRONG_PASSWORD_CONFIRMED, the sole trigger of the full-auto destructive reset
    # (locked decision #3). Order-independent guard in detect_login_outcome.
    p = FakeProbe(
        url="https://site.example/login",
        text=text,
        selectors={"input[type='password']"},
    )
    out = detect_login_outcome("https://site.example/login", p)
    assert out == BAD_CREDENTIALS
    assert out != WRONG_PASSWORD_CONFIRMED


def test_outcome_ambiguous_credentials_and_login_failed_park():
    # Bare "invalid credentials" / "login failed" are transient-or-ambiguous and
    # must park as BAD_CREDENTIALS, not confirm a wrong password.
    for phrase in ("Invalid credentials.", "Login failed.", "Incorrect credentials."):
        p = FakeProbe(
            url="https://site.example/login",
            text=phrase,
            selectors={"input[type='password']"},
        )
        assert detect_login_outcome("https://site.example/login", p) == BAD_CREDENTIALS


def test_outcome_no_account():
    p = FakeProbe(
        url="https://site.example/login",
        text="We couldn't find an account with that email.",
        selectors={"input[type='password']"},
    )
    assert detect_login_outcome("https://site.example/login", p) == NO_ACCOUNT


def test_outcome_otp_required_from_wall_detector():
    p = FakeProbe(
        url="https://site.example/login",
        text="Enter the verification code we sent to your email.",
    )
    assert detect_login_outcome("https://site.example/login", p) == OTP_REQUIRED


def test_outcome_captcha_from_wall_detector():
    p = FakeProbe(
        url="https://site.example/login",
        title="Just a moment...",
        text="Checking your browser before you continue.",
    )
    assert detect_login_outcome("https://site.example/login", p) == CAPTCHA


def test_outcome_sso_only():
    p = FakeProbe(
        url="https://site.example/login",
        text="Continue with Google.",
        selectors={"a[href*='accounts.google.com']"},
    )
    assert detect_login_outcome("https://site.example/login", p) == SSO_ONLY


def test_outcome_still_on_login_password_remains():
    p = FakeProbe(
        url="https://site.example/login",
        text="Please sign in.",
        selectors={"input[type='password']"},
    )
    assert detect_login_outcome("https://site.example/login", p) == STILL_ON_LOGIN


def test_outcome_unknown_no_move_no_error():
    # No password, not a login url, URL did not change, no error text -> UNKNOWN.
    p = FakeProbe(url="https://site.example/apply", text="Loading your application…")
    assert detect_login_outcome("https://site.example/apply", p) == UNKNOWN


def test_outcome_success_blocked_by_error_text():
    # Password gone + left login, but an error phrase blocks the SUCCESS verdict.
    p = FakeProbe(url="https://site.example/home", text="Something went wrong. Please try again.")
    assert detect_login_outcome("https://site.example/login", p) != SUCCESS


def test_outcome_success_blocked_when_url_unchanged():
    # No password field and no error, but URL never left where it started.
    p = FakeProbe(url="https://site.example/account", text="account")
    assert detect_login_outcome("https://site.example/account", p) == UNKNOWN


# ---- LoginFiller: refusals (never submit) -------------------------------

def test_signup_form_returns_without_submitting():
    p = FakeProbe(
        text="Create your account. Confirm password.",
        selectors={"input[type='password']", "input[autocomplete='new-password']"},
    )
    actions = FakeActions()
    filler, browser = make_filler(p, actions)
    res = filler.login(FakeCred())
    assert isinstance(res, LoginResult)
    assert res.form_kind == SIGNUP
    assert browser.secrets == []          # no password typed
    assert not actions.did("click_submit")  # never submitted
    assert not actions.did("fill_identifier")


def test_sso_only_form_returns_without_clicking():
    p = FakeProbe(
        text="Continue with Google.",
        selectors={"a[href*='accounts.google.com']"},
    )
    actions = FakeActions()
    filler, browser = make_filler(p, actions)
    res = filler.login(FakeCred())
    assert res.outcome == SSO_ONLY
    assert res.form_kind == SSO_ONLY
    assert browser.secrets == []
    assert not actions.did("click_submit")


def test_captcha_page_gets_no_action():
    p = FakeProbe(
        title="Just a moment...",
        text="Verify you are human.",
        selectors={"input[type='password']", "input[type='email']"},
    )
    actions = FakeActions()
    filler, browser = make_filler(p, actions)
    res = filler.login(FakeCred())
    assert res.outcome == CAPTCHA
    assert browser.secrets == []
    assert actions.calls == []  # nothing typed or clicked at all


# ---- LoginFiller: happy-path mechanics ----------------------------------

def test_single_form_types_password_and_clicks_submit():
    p = FakeProbe(
        url="https://site.example/login",
        text="Sign in.",
        selectors={"input[type='email']", "input[type='password']"},
    )
    actions = FakeActions(password_selector="input[type='password']")
    cred = FakeCred()
    filler, browser = make_filler(p, actions)
    res = filler.login(cred)
    # The ONLY code that types the password is browser.type_secret, onto the
    # re-verified password selector.
    assert browser.secrets == [("input[type='password']", cred.password)]
    assert actions.did("fill_identifier")
    assert actions.did("click_submit")
    assert res.form_kind == SINGLE


def test_two_step_waits_then_fills_password():
    p = FakeProbe(url="https://site.example/login", selectors={"input[type='email']"})
    actions = FakeActions(pwd_appears=True)
    cred = FakeCred()
    filler, browser = make_filler(p, actions)
    res = filler.login(cred)
    assert actions.did("fill_identifier")
    assert actions.did("click_next")
    assert actions.did("wait_for_password")
    assert browser.secrets == [("input[type='password']", cred.password)]
    assert actions.did("click_submit")
    assert res.form_kind == TWO_STEP


def test_two_step_password_never_appears_does_not_submit():
    # Password field never shows after "next" -> no secret, no submit; the
    # outcome comes from re-reading the page (here an OTP prompt).
    p = FakeProbe(
        url="https://site.example/login",
        text="Enter the verification code we sent you.",
        selectors={"input[type='email']"},
    )
    actions = FakeActions(pwd_appears=False)
    filler, browser = make_filler(p, actions)
    res = filler.login(FakeCred())
    assert actions.did("wait_for_password")
    assert browser.secrets == []
    assert not actions.did("click_submit")
    assert res.outcome == OTP_REQUIRED


def test_single_form_no_password_field_does_not_submit():
    # Classifies as SINGLE but the driver finds no re-verified password field.
    p = FakeProbe(
        url="https://site.example/login",
        text="Sign in.",
        selectors={"input[type='email']", "input[type='password']"},
    )
    actions = FakeActions(password_selector=None)
    filler, browser = make_filler(p, actions)
    res = filler.login(FakeCred())
    assert browser.secrets == []
    assert not actions.did("click_submit")


# ---- shape / vocabulary guards ------------------------------------------

def test_form_kind_values_are_the_valid_set():
    assert lf.FORM_KINDS == {SINGLE, TWO_STEP, SIGNUP, SSO_ONLY}


def test_outcome_values_are_the_valid_set():
    assert lf.OUTCOMES == {
        SUCCESS, WRONG_PASSWORD_CONFIRMED, BAD_CREDENTIALS, NO_ACCOUNT,
        OTP_REQUIRED, CAPTCHA, SSO_ONLY, STILL_ON_LOGIN, UNKNOWN,
    }


def test_wrong_password_markers_are_disjoint_from_ambiguous_bucket():
    # Decision #3 freeze: no unambiguous wrong-password marker may also appear in
    # the ambiguous park bucket, and no ambiguous phrase may be a bare substring
    # that would let the wrong-password check capture it. The "email or" /
    # "username or" / "credentials" / "login failed" phrases all contain such a
    # qualifier, so detect_login_outcome checks the ambiguous bucket FIRST.
    assert set(lf._WRONG_PASSWORD_MARKERS).isdisjoint(set(lf._BAD_CRED_MARKERS))
    for ambiguous in lf._BAD_CRED_MARKERS:
        # Every ambiguous phrase carries an "or"/"credentials"/"failed" qualifier
        # (so it is genuinely not a pure wrong-password statement).
        assert any(q in ambiguous for q in (" or ", "credential", "login failed"))


def test_result_dataclasses_shape():
    form = LoginForm(kind=SINGLE)
    assert form.kind == SINGLE
    res = LoginResult(outcome=SUCCESS, email_used="a@b.com", form_kind=SINGLE)
    assert (res.outcome, res.email_used, res.form_kind) == (SUCCESS, "a@b.com", SINGLE)


# ---- Driver-level tests: the REAL _PlaywrightActions over a fake page -----
#
# These lock the safety-critical layer that actually decides which control gets
# clicked (red-team #2): no signup/SSO-labelled submit is ever clicked, and the
# password is never typed into a field whose live type flipped away from
# 'password'. Every LoginFiller test above injects FakeActions, so without these
# the driver's CSS-submit / SSO / signup / password re-verification logic would
# be entirely untested.

import re as _re


class FakeControl:
    """One DOM control. Matches a set of CSS selectors; carries a caption via
    inner text, ``value`` and/or ``aria-label``, and a live ``type`` attribute.
    """

    def __init__(
        self,
        *,
        matches=(),
        text="",
        value=None,
        aria=None,
        type_attr=None,
        visible=True,
        clickable=True,
        role="button",
        role_name=None,
    ):
        self._matches = set(matches)
        self._text = text
        self._attrs = {}
        if value is not None:
            self._attrs["value"] = value
        if aria is not None:
            self._attrs["aria-label"] = aria
        if type_attr is not None:
            self._attrs["type"] = type_attr
        self.visible = visible
        self.clickable = clickable
        self.role = role
        self.role_name = role_name if role_name is not None else text
        self.clicked = False
        self.filled = None

    def matches_css(self, sel):
        return sel in self._matches

    def inner_text(self):
        return self._text

    def get_attribute(self, name):
        return self._attrs.get(name)

    def is_visible(self):
        return self.visible

    def click(self):
        if not self.clickable:
            raise RuntimeError("not clickable")
        self.clicked = True

    def fill(self, value):
        self.filled = value


class FakeLocator:
    """A Playwright-locator-shaped view over zero or more controls."""

    def __init__(self, controls):
        self._controls = list(controls)

    def all(self):
        return [FakeLocator([c]) for c in self._controls]

    @property
    def first(self):
        return FakeLocator(self._controls[:1])

    def count(self):
        return len(self._controls)

    def _one(self):
        return self._controls[0]

    def is_visible(self):
        return bool(self._controls) and self._one().is_visible()

    def inner_text(self):
        return self._one().inner_text()

    def get_attribute(self, name):
        return self._one().get_attribute(name)

    def click(self):
        self._one().click()

    def fill(self, value):
        self._one().fill(value)


class FakePage:
    """Enough of a Playwright page for _PlaywrightActions: locator + get_by_role."""

    def __init__(self, controls):
        self._controls = list(controls)

    def locator(self, sel):
        return FakeLocator([c for c in self._controls if c.matches_css(sel)])

    def get_by_role(self, role, name=None):
        matched = []
        for c in self._controls:
            if c.role != role:
                continue
            if name is not None and not name.search(c.role_name or ""):
                continue
            matched.append(c)
        return FakeLocator(matched)


class PageBrowser:
    def __init__(self, page):
        self.page = page


def make_actions(controls):
    page = FakePage(controls)
    return lf._PlaywrightActions(PageBrowser(page))


# ---- click_submit: the unguarded-CSS-hole regression --------------------

def test_click_submit_skips_create_account_submit_button():
    # A pure signup page that classify may read as SINGLE: the ONLY submit is a
    # 'Create account' button[type=submit]. The driver must NOT click it.
    create = FakeControl(matches={"button[type='submit']"}, text="Create account")
    actions = make_actions([create])
    assert actions.click_submit() is False
    assert create.clicked is False


def test_click_submit_skips_signup_submit_and_clicks_real_login_submit():
    # Signup submit appears FIRST in DOM order; a real 'Sign in' submit follows.
    create = FakeControl(matches={"button[type='submit']"}, text="Register")
    signin = FakeControl(matches={"button[type='submit']"}, text="Sign in")
    actions = make_actions([create, signin])
    assert actions.click_submit() is True
    assert create.clicked is False
    assert signin.clicked is True


def test_click_submit_skips_sso_submit_button():
    # 'Continue with Google' rendered as a submit control must be skipped.
    sso = FakeControl(matches={"button[type='submit']"}, text="Continue with Google")
    actions = make_actions([sso])
    assert actions.click_submit() is False
    assert sso.clicked is False


def test_click_submit_reads_input_submit_value_caption():
    # input[type=submit] carries its caption in `value`, not inner text.
    create = FakeControl(
        matches={"input[type='submit']"}, text="", value="Create your account"
    )
    actions = make_actions([create])
    assert actions.click_submit() is False
    assert create.clicked is False


def test_click_submit_clicks_plain_login_submit():
    ok = FakeControl(matches={"button[type='submit']"}, text="Log in")
    actions = make_actions([ok])
    assert actions.click_submit() is True
    assert ok.clicked is True


# ---- click_next CSS fallback: same guard --------------------------------

def test_click_next_css_fallback_skips_signup_submit():
    # No phrase button matches; the CSS fallback must still refuse a signup submit.
    create = FakeControl(
        matches={"button[type='submit']"}, text="Sign up", role_name="Sign up"
    )
    actions = make_actions([create])
    assert actions.click_next() is False
    assert create.clicked is False


def test_click_next_clicks_plain_next_submit():
    nxt = FakeControl(
        matches={"button[type='submit']"}, text="Next", role_name="Next"
    )
    actions = make_actions([nxt])
    assert actions.click_next() is True
    assert nxt.clicked is True


# ---- _click_phrase: SSO and signup blocking -----------------------------

def test_click_phrase_blocks_sso_button():
    # Matches the "continue" phrase by role name, but the label is SSO -> skip.
    sso = FakeControl(
        matches=set(), text="Continue with Google", role_name="Continue with Google"
    )
    actions = make_actions([sso])
    assert actions._click_phrase(("continue",), block_signup=True) is False
    assert sso.clicked is False


def test_click_phrase_blocks_signup_labelled_button():
    # Matches "sign in" by role name, but the label contains a signup word -> skip.
    btn = FakeControl(
        matches=set(),
        text="Sign in and create account",
        role_name="Sign in and create account",
    )
    actions = make_actions([btn])
    assert actions._click_phrase(("sign in",), block_signup=True) is False
    assert btn.clicked is False


def test_click_phrase_clicks_plain_login_button():
    btn = FakeControl(matches=set(), text="Sign in", role_name="Sign in")
    actions = make_actions([btn])
    assert actions._click_phrase(("sign in",), block_signup=True) is True
    assert btn.clicked is True


# ---- password_selector: live type re-verification -----------------------

def test_password_selector_refuses_field_whose_type_flipped_to_text():
    # Show-password toggle flipped the field to type=text: the secret must NOT
    # be typed into it, so password_selector returns None.
    field = FakeControl(matches={"input[type='password']"}, type_attr="text")
    actions = make_actions([field])
    assert actions.password_selector() is None


def test_password_selector_accepts_live_password_field():
    field = FakeControl(matches={"input[type='password']"}, type_attr="password")
    actions = make_actions([field])
    assert actions.password_selector() == "input[type='password']"


def test_fill_identifier_fills_first_usable_field():
    field = FakeControl(matches={"input[type='email']"}, type_attr="email")
    actions = make_actions([field])
    assert actions.fill_identifier("you@example.com") == "input[type='email']"
    assert field.filled == "you@example.com"


# ==========================================================================
# Phase 4 — forgot-password reset driver (request_password_reset / set_new_password)
# The new password is typed ONLY via browser.type_secret — never logged/filled.
# ==========================================================================
class ResetActions:
    """Fake driver for the reset flow. Records calls; steers field presence."""

    def __init__(self, *, forgot=True, new_pwd_sel="input[type='password']",
                 confirm_sel=None, submit=True):
        self.calls = []
        self._forgot = forgot
        self._new_pwd_sel = new_pwd_sel
        self._confirm_sel = confirm_sel
        self._submit = submit

    def fill_identifier(self, value):
        self.calls.append(("fill_identifier", value))
        return "input[type='email']"

    def click_submit(self):
        self.calls.append(("click_submit",))
        return self._submit

    def settle(self):
        self.calls.append(("settle",))

    def click_forgot_password(self):
        self.calls.append(("click_forgot_password",))
        return self._forgot

    def new_password_selector(self):
        self.calls.append(("new_password_selector",))
        return self._new_pwd_sel

    def confirm_password_selector(self):
        self.calls.append(("confirm_password_selector",))
        return self._confirm_sel

    def did(self, name):
        return any(c[0] == name for c in self.calls)


RESET_PROBE = FakeProbe(url="https://site.example/forgot", text="reset your password")


def test_request_password_reset_opens_flow_types_email_submits():
    actions = ResetActions()
    filler, browser = make_filler(RESET_PROBE, actions)
    assert filler.request_password_reset("u@acme.com") is True
    assert actions.did("click_forgot_password")
    assert ("fill_identifier", "u@acme.com") in actions.calls
    assert actions.did("click_submit")
    # a reset REQUEST never types a password
    assert browser.secrets == []


def test_request_password_reset_accepts_a_credential_object():
    actions = ResetActions()
    filler, browser = make_filler(RESET_PROBE, actions)
    cred = FakeCred()
    assert filler.request_password_reset(cred) is True
    assert ("fill_identifier", cred.email) in actions.calls


def test_set_new_password_types_only_via_type_secret():
    actions = ResetActions(new_pwd_sel="input[type='password']")
    filler, browser = make_filler(RESET_PROBE, actions)
    assert filler.set_new_password("GenPw!23456789abcd") is True
    # the ONLY sink for the new password is browser.type_secret
    assert browser.secrets == [("input[type='password']", "GenPw!23456789abcd")]
    assert actions.did("click_submit")


def test_set_new_password_also_fills_a_distinct_confirm_field():
    actions = ResetActions(new_pwd_sel="input[autocomplete='new-password']",
                           confirm_sel="input[name*='confirm' i]")
    filler, browser = make_filler(RESET_PROBE, actions)
    assert filler.set_new_password("GenPw!23456789abcd") is True
    assert browser.secrets == [
        ("input[autocomplete='new-password']", "GenPw!23456789abcd"),
        ("input[name*='confirm' i]", "GenPw!23456789abcd"),
    ]


def test_set_new_password_no_field_types_nothing_and_does_not_submit():
    actions = ResetActions(new_pwd_sel=None)
    filler, browser = make_filler(RESET_PROBE, actions)
    assert filler.set_new_password("GenPw!23456789abcd") is False
    assert browser.secrets == []
    assert not actions.did("click_submit")


def test_set_new_password_on_captcha_page_does_nothing():
    captcha_probe = FakeProbe(url="https://site.example/reset",
                              selectors={".g-recaptcha:not([data-size='invisible'])"})
    actions = ResetActions()
    filler, browser = make_filler(captcha_probe, actions)
    assert filler.set_new_password("GenPw!23456789abcd") is False
    assert browser.secrets == []
    assert not actions.did("new_password_selector")


def test_reset_request_on_captcha_page_does_nothing():
    captcha_probe = FakeProbe(url="https://site.example/forgot",
                              selectors={".g-recaptcha:not([data-size='invisible'])"})
    actions = ResetActions()
    filler, browser = make_filler(captcha_probe, actions)
    assert filler.request_password_reset("u@acme.com") is False
    assert not actions.did("click_forgot_password")
