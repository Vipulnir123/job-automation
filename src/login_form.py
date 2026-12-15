"""Generic login-form filler (Stage 4b, Phase 2).

A deterministic, **code-only** login layer. The AI/LLM never touches this file's
output: only code reads the stored credential and types the password (via
``browser.type_secret`` — see the HARD RULES in the Stage 4b design doc).

Two layers, mirroring ``wall_detector`` (pure classify + impure driver):

  * PURE, unit-testable with a fake :class:`~src.wall_detector.Probe`:
      - :func:`classify_login_form`   — single / two_step / signup / sso_only.
      - :func:`detect_login_outcome`  — SUCCESS / WRONG_PASSWORD_CONFIRMED /
        BAD_CREDENTIALS / NO_ACCOUNT / OTP_REQUIRED / CAPTCHA / SSO_ONLY /
        STILL_ON_LOGIN / UNKNOWN.
    These read ONLY the page (title / text / url / has-selector) — never a
    password — so they are safe to exercise with no browser and no secrets.

  * IMPURE :class:`LoginFiller` — drives a real :class:`~src.browser.Browser`:
    fills the identifier, (for two-step) clicks next and polls for the password,
    types the password with ``browser.type_secret`` **only** onto a locator
    re-verified as ``input[type=password]`` at fill time, then clicks submit
    EXPLICITLY (never presses Enter). It NEVER clicks an SSO button and NEVER
    submits an account-creation form (red-team #2: login-first must not create
    an account).

Safety invariants baked in here:
  * On a CAPTCHA-guarded page the filler acts on NOTHING (no identifier, no
    secret, no click) and reports ``CAPTCHA`` — delegating challenge detection
    to :func:`wall_detector.classify`.
  * A ``signup`` form returns with ``form_kind == SIGNUP`` and WITHOUT submitting.
  * An ``sso_only`` form returns ``SSO_ONLY`` without clicking anything.
  * The ambiguous "invalid email or password" always classifies as
    ``BAD_CREDENTIALS`` — NEVER ``NO_ACCOUNT`` (resetting on a no-account guess
    would be a lockout; creating on a bad-password guess would be duplication).
  * Only an UNAMBIGUOUS wrong-password phrase classifies as
    ``WRONG_PASSWORD_CONFIRMED``; that is the sole outcome Phase 4's destructive
    forgot-password reset may fire on (locked decision #3). Everything ambiguous,
    transient, or opaque (``BAD_CREDENTIALS``) parks to the human instead.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from . import wall_detector
from .wall_detector import Probe, PlaywrightProbe  # re-exported seam  # noqa: F401


# ---- Form kinds (the ONLY valid classify_login_form kinds) --------------

SINGLE = "single"       # email + password both visible
TWO_STEP = "two_step"   # identifier only; password appears after "next"
SIGNUP = "signup"       # has a new-password / confirm-password field
SSO_ONLY = "sso_only"   # only Google/Microsoft/Apple buttons, no native login

FORM_KINDS = frozenset({SINGLE, TWO_STEP, SIGNUP, SSO_ONLY})


# ---- Login outcomes (the ONLY valid detect_login_outcome results) -------

SUCCESS = "success"
#: An UNAMBIGUOUS wrong-password signal (the password itself was called out, with
#: no "email or" alternative). This is the ONLY outcome Phase 4 may key its
#: destructive forgot-password reset off (locked decision #3). It is distinct from
#: BAD_CREDENTIALS precisely so an ambiguous/transient failure can never reset.
WRONG_PASSWORD_CONFIRMED = "wrong_password_confirmed"
#: An AMBIGUOUS credential failure ("email or password", bare "credentials", or an
#: opaque "login failed"). These could equally be a server error, lockout, or
#: no-account, so they PARK to the human and must NEVER drive a reset (decision #3).
BAD_CREDENTIALS = "bad_credentials"
NO_ACCOUNT = "no_account"
OTP_REQUIRED = "otp_required"
CAPTCHA = "captcha"
# SSO_ONLY (string "sso_only") doubles as both a form kind and an outcome.
STILL_ON_LOGIN = "still_on_login"
UNKNOWN = "unknown"

OUTCOMES = frozenset({
    SUCCESS, WRONG_PASSWORD_CONFIRMED, BAD_CREDENTIALS, NO_ACCOUNT, OTP_REQUIRED,
    CAPTCHA, SSO_ONLY, STILL_ON_LOGIN, UNKNOWN,
})

#: Return type alias — an outcome is one of the OUTCOMES strings.
LoginOutcome = str


# ---- Selector tables (ordered; the driver tries them in order) ----------

IDENTIFIER_SELECTORS: tuple[str, ...] = (
    "input[type='email']",
    "input[name*='email' i]",
    "input[name*='user' i]",
    "input[autocomplete='username']",
)

PASSWORD_SELECTORS: tuple[str, ...] = (
    "input[type='password']",
    "input[autocomplete='current-password']",
)

#: One-time-code (OTP/2FA) inputs — a code, not a password (not stored/logged).
OTP_SELECTORS: tuple[str, ...] = (
    "input[autocomplete='one-time-code']",
    "input[name*='otp' i]",
    "input[name*='code' i]",
    "input[id*='otp' i]",
    "input[id*='code' i]",
    "input[inputmode='numeric']",
)

#: New-password inputs on a reset / set-password page. Re-verified as a live
#: ``input[type=password]`` at fill time, exactly like PASSWORD_SELECTORS.
NEW_PASSWORD_SELECTORS: tuple[str, ...] = (
    "input[autocomplete='new-password']",
    "input[name*='new' i]",
    "input[id*='new' i]",
    "input[name*='password' i]",
    "input[type='password']",
)

#: DEDICATED confirm/repeat password inputs — never the generic password field, so
#: on a single-field reset page confirm_password_selector() returns None (no field
#: is double-typed).
CONFIRM_PASSWORD_SELECTORS: tuple[str, ...] = (
    "input[name*='confirm' i]",
    "input[id*='confirm' i]",
    "input[name*='retype' i]",
    "input[id*='retype' i]",
    "input[name*='repeat' i]",
    "input[id*='repeat' i]",
)

#: CSS submit controls, tried before phrase buttons.
SUBMIT_CSS: tuple[str, ...] = (
    "button[type='submit']",
    "input[type='submit']",
)

#: Button *text* that means "log me in" — NEVER "sign up"/"create"/"register".
SUBMIT_PHRASES: tuple[str, ...] = ("sign in", "log in")

#: Button text for the first step of a two-step login.
NEXT_PHRASES: tuple[str, ...] = ("next", "continue", "sign in", "log in")

#: Button text that means "create my account" — clicked ONLY on the Phase-5
#: account-create path (never by login-first). SSO buttons are still never clicked.
CREATE_PHRASES: tuple[str, ...] = (
    "create account", "create an account", "create your account", "sign up",
    "signup", "register", "join now", "join", "get started", "create",
    "continue", "agree and join", "agree and continue",
)

#: Best-effort profile fields filled on a signup form, mapped to ordered selectors.
#: NEVER a password/secret selector (those go only through browser.type_secret).
PROFILE_SELECTORS: dict[str, tuple[str, ...]] = {
    "first_name": ("input[autocomplete='given-name']", "input[name*='first' i]",
                   "input[id*='first' i]", "input[name*='fname' i]"),
    "last_name": ("input[autocomplete='family-name']", "input[name*='last' i]",
                  "input[id*='last' i]", "input[name*='lname' i]"),
    "full_name": ("input[autocomplete='name']", "input[name='name']",
                  "input[name*='full' i]", "input[id*='fullname' i]"),
    "phone": ("input[type='tel']", "input[autocomplete='tel']",
              "input[name*='phone' i]", "input[id*='phone' i]"),
}

#: Link/button text that opens the forgot-password flow from a login page.
FORGOT_PHRASES: tuple[str, ...] = (
    "forgot password", "forgot your password", "forgot my password",
    "forgot", "reset password", "reset your password",
    "trouble signing in", "trouble logging in", "can't sign in",
    "cannot sign in", "lost password",
)

#: Words that mark a button as account-creation — the filler must never click it.
_SIGNUP_WORDS: tuple[str, ...] = (
    "sign up", "signup", "create", "register", "join",
)

#: Words that mark a button/link as federated SSO — never auto-driven.
_SSO_WORDS: tuple[str, ...] = (
    "google", "microsoft", "apple", "facebook", "github", "okta",
    "saml", "sso", "single sign", "linkedin", "continue with",
)

#: Structural signals of an account-creation form (new / confirm password).
_SIGNUP_SELECTORS: tuple[str, ...] = (
    "input[autocomplete='new-password']",
    "input[name*='confirm' i]",
    "input[id*='confirm' i]",
    "input[name*='new-password' i]",
    "input[name*='newpassword' i]",
    "input[name*='retype' i]",
    "input[name*='repeat' i]",
)

#: Text signals of an account-creation form. Deliberately specific — a plain
#: "Create an account" *link* on a normal login page must NOT trip this (that
#: would make us park instead of logging in).
_SIGNUP_TEXT: tuple[str, ...] = (
    "confirm password",
    "confirm your password",
    "re-enter password",
    "re-enter your password",
    "re-type password",
    "retype password",
    "create a password",
    "choose a password",
)

#: SSO buttons/links — a page with these but NO native email+password is sso_only.
_SSO_SELECTORS: tuple[str, ...] = (
    "a[href*='accounts.google.com']",
    "a[href*='login.microsoftonline.com']",
    "a[href*='appleid.apple.com']",
    "button[class*='google' i]",
    "button[class*='microsoft' i]",
    "button[class*='apple' i]",
    "button[aria-label*='google' i]",
    "button[aria-label*='microsoft' i]",
    "button[aria-label*='apple' i]",
)

_SSO_TEXT: tuple[str, ...] = (
    "continue with google",
    "sign in with google",
    "continue with microsoft",
    "sign in with microsoft",
    "continue with apple",
    "sign in with apple",
    "continue with sso",
    "sign in with sso",
)


# ---- Outcome marker tables ----------------------------------------------

#: UNAMBIGUOUS wrong-password markers — the password itself is named as wrong,
#: with NO "email or" / "username or" alternative and no bare "credentials". ONLY
#: these classify as WRONG_PASSWORD_CONFIRMED, and WRONG_PASSWORD_CONFIRMED is the
#: ONLY outcome Phase 4 may key its destructive reset off (locked decision #3).
#: Keep this list password-specific: never add an "email or password",
#: "credentials", or "login failed" phrase here — those are ambiguous and PARK.
_WRONG_PASSWORD_MARKERS: tuple[str, ...] = (
    "incorrect password",
    "wrong password",
    "password is incorrect",
    "password you entered is incorrect",
    "your password is incorrect",
    "invalid password",
    "that password isn't right",
)

#: AMBIGUOUS credential-failure markers — "email or password", a bare
#: "credentials", or an opaque "login failed" that could equally mean a server
#: error, lockout, or no-account. These resolve to BAD_CREDENTIALS, which PARKS to
#: the human and must NEVER drive a reset (decision #3). They are also checked
#: BEFORE the unambiguous set (see detect_login_outcome) so a phrase like
#: "email or password is incorrect" — which *contains* "password is incorrect" —
#: still parks as BAD_CREDENTIALS rather than confirming a wrong password.
_BAD_CRED_MARKERS: tuple[str, ...] = (
    "invalid email or password",
    "incorrect email or password",
    "wrong email or password",
    "email or password is incorrect",
    "email or password you entered",
    "invalid username or password",
    "incorrect username or password",
    "username or password is incorrect",
    "invalid login credentials",
    "incorrect credentials",
    "invalid credentials",
    "login failed",
)

#: Order-INDEPENDENT ambiguity markers. A page that names the password as wrong
#: but ALSO offers the email/username as the possibly-wrong alternative is
#: AMBIGUOUS regardless of word order. ``_BAD_CRED_MARKERS`` only lists the
#: "email/username or password" order; these cover the reversed "password or
#: email/username" order (e.g. "Invalid password or email", "wrong password or
#: username") AND re-cover the forward order defensively. When any of these
#: co-occurs with a wrong-password marker, the outcome must PARK as
#: BAD_CREDENTIALS, never fire the full-auto destructive reset (locked
#: decision #3). A pure "invalid password" (no alternative) is unaffected.
_AMBIGUOUS_ALT_MARKERS: tuple[str, ...] = (
    "or email", "or e-mail", "or username", "or user name", "or login",
    "email or", "e-mail or", "username or", "user name or", "login or",
)

#: Account-does-not-exist markers. UNAMBIGUOUS only — nothing mentioning a
#: password belongs here.
_NO_ACCOUNT_MARKERS: tuple[str, ...] = (
    "no account found",
    "account not found",
    "no account associated",
    "no account with that email",
    "no account exists",
    "there is no account",
    "couldn't find your account",
    "couldn't find an account",
    "could not find an account",
    "we can't find an account",
    "we couldn't find an account",
    "doesn't match any account",
    "no user found",
    "user not found",
    "user does not exist",
    "email is not registered",
    "email address is not recognized",
    "that email is not registered",
)

#: Generic failure/alert phrases that block a conservative SUCCESS verdict.
_ERROR_MARKERS: tuple[str, ...] = (
    _WRONG_PASSWORD_MARKERS + _BAD_CRED_MARKERS + _NO_ACCOUNT_MARKERS
) + (
    "something went wrong",
    "please try again",
    "could not sign you in",
    "couldn't sign you in",
    "unable to sign in",
    "unable to log in",
    "there was a problem",
    "an error occurred",
)

#: URL fragments that mean "still on an auth page".
_LOGIN_URL_PARTS: tuple[str, ...] = (
    "/login", "/signin", "/sign-in", "/log-in", "/logon", "/auth/",
)


# ---- Results ------------------------------------------------------------

@dataclass
class LoginForm:
    """What kind of login form a page is showing (pure classification)."""

    kind: str
    has_password: bool = False
    has_identifier: bool = False
    has_sso: bool = False
    has_signup_fields: bool = False


@dataclass
class LoginResult:
    """Outcome of one LoginFiller.login() attempt. Carries NO password."""

    outcome: str
    email_used: str
    form_kind: str


# ---- Pure probe helpers (guarded like wall_detector) --------------------

def _safe_text(probe: Probe) -> str:
    try:
        return (probe.text() or "").lower()
    except Exception:
        return ""


def _safe_url(probe: Probe) -> str:
    try:
        return (probe.url or "").lower()
    except Exception:
        return ""


def _has(probe: Probe, selector: str) -> bool:
    try:
        return bool(probe.has(selector))
    except Exception:
        return False


def _has_any(probe: Probe, selectors: tuple[str, ...]) -> bool:
    return any(_has(probe, s) for s in selectors)


def _is_login_url(url: str) -> bool:
    return any(part in url for part in _LOGIN_URL_PARTS)


def _has_signup_signal(probe: Probe, body: str) -> bool:
    return _has_any(probe, _SIGNUP_SELECTORS) or any(t in body for t in _SIGNUP_TEXT)


def _has_sso_signal(probe: Probe, body: str) -> bool:
    return _has_any(probe, _SSO_SELECTORS) or any(t in body for t in _SSO_TEXT)


# ---- PURE: classify the login form --------------------------------------

def classify_login_form(probe: Probe) -> LoginForm:
    """Classify the login form on a loaded page.

    Order matters. A new-password/confirm-password form is SIGNUP first of all
    (red-team #2: never let login-first submit an account creation). Then a
    visible password means SINGLE; an identifier with no password yet means
    TWO_STEP; SSO buttons with no native fields mean SSO_ONLY.
    """
    body = _safe_text(probe)
    has_pwd = _has(probe, "input[type='password']")
    has_id = _has_any(probe, IDENTIFIER_SELECTORS)
    has_signup = _has_signup_signal(probe, body)
    has_sso = _has_sso_signal(probe, body)

    if has_signup:
        kind = SIGNUP
    elif has_pwd:
        kind = SINGLE
    elif has_id:
        kind = TWO_STEP
    elif has_sso:
        kind = SSO_ONLY
    else:
        # Degenerate page (no recognizable control): treat as SINGLE so the
        # driver tries, finds nothing fillable, and reports back without harm.
        kind = SINGLE

    return LoginForm(
        kind=kind,
        has_password=has_pwd,
        has_identifier=has_id,
        has_sso=has_sso,
        has_signup_fields=has_signup,
    )


# ---- PURE: classify the post-submit outcome -----------------------------

def detect_login_outcome(before_url: str, probe: Probe) -> LoginOutcome:
    """Classify what happened after a login submit, reading ONLY the page.

    Conservative by design. SUCCESS requires the password field to be GONE, the
    URL to have LEFT the login page, and NO error/alert text — challenge and
    CAPTCHA detection is delegated to :func:`wall_detector.classify` (red-team
    #3: never gate success on a navigating logged_in() probe).
    """
    body = _safe_text(probe)
    url = _safe_url(probe)
    before = (before_url or "").lower()

    # --- hand challenge/2fa detection to the wall detector --------------------
    wall = wall_detector.classify(probe)
    if wall.reason == wall_detector.CAPTCHA:
        return CAPTCHA
    if wall.reason == wall_detector.TWO_FA:
        return OTP_REQUIRED

    # --- SSO-only page (no native fields) ------------------------------------
    if classify_login_form(probe).kind == SSO_ONLY:
        return SSO_ONLY

    # --- explicit error signals (most specific first) ------------------------
    # AMBIGUOUS credential failures are checked BEFORE the unambiguous
    # wrong-password set so a phrase such as "email or password is incorrect"
    # (which *contains* the substring "password is incorrect") PARKS as
    # BAD_CREDENTIALS and never confirms a wrong password — Phase 4 keys its
    # destructive reset off WRONG_PASSWORD_CONFIRMED alone (locked decision #3).
    # BAD_CREDENTIALS is also checked before NO_ACCOUNT so the ambiguous
    # "invalid email or password" never resolves to NO_ACCOUNT.
    if any(m in body for m in _BAD_CRED_MARKERS):
        return BAD_CREDENTIALS
    if any(m in body for m in _WRONG_PASSWORD_MARKERS):
        # Order-independent ambiguity guard: a wrong-password phrase that ALSO
        # offers the email/username as the possibly-wrong part — in EITHER word
        # order, e.g. "Invalid password or email" — is AMBIGUOUS and must PARK as
        # BAD_CREDENTIALS. ``_BAD_CRED_MARKERS`` above only catches the forward
        # "email or password" order; this catches the reversed "password or
        # email" order so it can never confirm a wrong password and fire the
        # full-auto destructive reset (locked decision #3). A pure "invalid
        # password" (no alternative named) still correctly confirms.
        if any(alt in body for alt in _AMBIGUOUS_ALT_MARKERS):
            return BAD_CREDENTIALS
        return WRONG_PASSWORD_CONFIRMED
    if any(m in body for m in _NO_ACCOUNT_MARKERS):
        return NO_ACCOUNT

    # --- conservative SUCCESS gate -------------------------------------------
    has_pwd = _has(probe, "input[type='password']")
    left_login = (not _is_login_url(url)) and (url != before)
    no_error = not any(m in body for m in _ERROR_MARKERS)
    if (not has_pwd) and left_login and no_error:
        return SUCCESS

    # --- still clearly on the login page -------------------------------------
    if has_pwd or _is_login_url(url):
        return STILL_ON_LOGIN

    return UNKNOWN


# ---- IMPURE: the action seam --------------------------------------------

@runtime_checkable
class LoginActions(Protocol):
    """Imperative page actions the filler needs. Implemented for real by
    :class:`_PlaywrightActions`; stubbed in tests. The password is NOT handled
    here — it goes through ``browser.type_secret`` onto a re-verified selector.
    """

    def fill_identifier(self, value: str) -> str | None: ...
    def password_selector(self) -> str | None: ...
    def click_next(self) -> bool: ...
    def click_submit(self) -> bool: ...
    def wait_for_password(self, timeout_s: float) -> bool: ...
    def settle(self) -> None: ...
    # Phase 4 — password-reset driver actions.
    def click_forgot_password(self) -> bool: ...
    def new_password_selector(self) -> str | None: ...
    def confirm_password_selector(self) -> str | None: ...
    # Phase 5 — account-create driver actions.
    def fill_profile(self, profile: dict) -> list[str]: ...
    def click_create_submit(self) -> bool: ...


class _PlaywrightActions:
    """Real Playwright implementation of :class:`LoginActions` over a Browser."""

    def __init__(self, browser):
        self.browser = browser

    @property
    def _page(self):
        return self.browser.page

    @staticmethod
    def _usable(loc) -> bool:
        try:
            return loc.count() > 0 and loc.is_visible()
        except Exception:
            return False

    def fill_identifier(self, value: str) -> str | None:
        for sel in IDENTIFIER_SELECTORS:
            loc = self._page.locator(sel).first
            if not self._usable(loc):
                continue
            try:
                loc.fill(value)
                return sel
            except Exception:
                continue
        return None

    def fill_otp(self, value: str) -> bool:
        """Fill the first visible OTP/one-time-code input. The code is not a
        password; it is not stored or logged, but it is still typed by code."""
        for sel in OTP_SELECTORS:
            loc = self._page.locator(sel).first
            if not self._usable(loc):
                continue
            try:
                loc.fill(value)
                return True
            except Exception:
                continue
        return False

    def password_selector(self) -> str | None:
        """Return a selector RE-VERIFIED as a visible ``input[type=password]``.

        Re-checking the live ``type`` at fill time means a show-password toggle
        that flipped the field to ``type=text`` can never receive the secret.
        """
        for sel in PASSWORD_SELECTORS:
            loc = self._page.locator(sel).first
            if not self._usable(loc):
                continue
            try:
                if (loc.get_attribute("type") or "").lower() == "password":
                    return sel
            except Exception:
                continue
        return None

    @staticmethod
    def _control_label(loc) -> str:
        """Best-effort accessible label of a control (inner text + value + aria-label).

        An ``input[type=submit]`` carries its caption in ``value`` (never inner
        text), a ``<button>`` in its inner text; either may carry ``aria-label``.
        We read all three so a signup/SSO caption cannot hide from the guard.
        """
        parts: list[str] = []
        for getter in (
            lambda: loc.inner_text(),
            lambda: loc.get_attribute("value"),
            lambda: loc.get_attribute("aria-label"),
        ):
            try:
                val = getter()
            except Exception:
                val = None
            if val:
                parts.append(val)
        return " ".join(parts).lower()

    @classmethod
    def _label_blocked(cls, loc, *, block_signup: bool = True) -> bool:
        """True if a control's caption marks it as account-creation OR federated SSO.

        Red-team #2: the CSS submit path must refuse a 'Create account' /
        'Register' / 'Continue with Google' control just like the phrase path,
        regardless of how :func:`classify_login_form` resolved the page. On the
        Phase-5 CREATE path (``block_signup=False``) a signup caption is ALLOWED
        (that is the create action), but an SSO button is still never clicked.
        """
        label = cls._control_label(loc)
        if not label:
            return False
        if any(w in label for w in _SSO_WORDS):
            return True
        return bool(block_signup and any(w in label for w in _SIGNUP_WORDS))

    def _click_css_submit(self, selectors: tuple[str, ...], *,
                          block_signup: bool = True) -> bool:
        """Click the first visible CSS submit control whose label is NOT blocked.

        Unlike a bare ``.first`` click, this inspects EVERY matching control's
        caption and skips any signup/SSO-labelled button, so a create-account
        submit present in the DOM can never be clicked even when it is first.
        With ``block_signup=False`` (the CREATE path) a signup-labelled submit is
        permitted, but an SSO button is still always skipped.
        """
        for sel in selectors:
            loc = self._page.locator(sel)
            try:
                candidates = list(loc.all())
            except Exception:
                candidates = [loc.first]
            for cand in candidates:
                if not self._usable(cand):
                    continue
                if self._label_blocked(cand, block_signup=block_signup):
                    continue
                try:
                    cand.click()
                    return True
                except Exception:
                    continue
        return False

    def _click_phrase(self, phrases: tuple[str, ...], *, block_signup: bool) -> bool:
        import re as _re

        for phrase in phrases:
            try:
                loc = self._page.get_by_role(
                    "button", name=_re.compile(_re.escape(phrase), _re.I)
                ).first
            except Exception:
                continue
            if not self._usable(loc):
                continue
            try:
                txt = (loc.inner_text() or "").lower()
            except Exception:
                txt = ""
            if any(w in txt for w in _SSO_WORDS):
                continue
            if block_signup and any(w in txt for w in _SIGNUP_WORDS):
                continue
            try:
                loc.click()
                return True
            except Exception:
                continue
        return False

    def click_submit(self) -> bool:
        # CSS path first, but with the SAME signup/SSO label guard the phrase
        # path uses (red-team #2) — never click a 'Create account' submit.
        if self._click_css_submit(SUBMIT_CSS):
            return True
        return self._click_phrase(SUBMIT_PHRASES, block_signup=True)

    def click_next(self) -> bool:
        if self._click_phrase(NEXT_PHRASES, block_signup=True):
            return True
        # Fall back to a plain submit control for the identifier step — again
        # guarded, so a signup/SSO-labelled control is skipped, not clicked.
        return self._click_css_submit(SUBMIT_CSS)

    def wait_for_password(self, timeout_s: float) -> bool:
        import time as _t

        deadline = _t.time() + timeout_s
        while _t.time() < deadline:
            if self.password_selector() is not None:
                return True
            try:
                self._page.wait_for_timeout(300)
            except Exception:
                break
        return False

    # -- Phase 4: password-reset driver actions ---------------------------
    def click_forgot_password(self) -> bool:
        """Click a 'Forgot password?' link/button to open the reset-request flow.

        Best-effort: returns False (not fatal) when none is present — the page may
        already be the reset-request page."""
        import re as _re

        for role in ("link", "button"):
            for phrase in FORGOT_PHRASES:
                try:
                    loc = self._page.get_by_role(
                        role, name=_re.compile(_re.escape(phrase), _re.I)
                    ).first
                except Exception:
                    continue
                if not self._usable(loc):
                    continue
                try:
                    loc.click()
                    return True
                except Exception:
                    continue
        return False

    def _password_sel_from(self, selectors: tuple[str, ...]) -> str | None:
        """First visible selector re-verified as a live ``input[type=password]``."""
        for sel in selectors:
            loc = self._page.locator(sel).first
            if not self._usable(loc):
                continue
            try:
                if (loc.get_attribute("type") or "").lower() == "password":
                    return sel
            except Exception:
                continue
        return None

    def new_password_selector(self) -> str | None:
        return self._password_sel_from(NEW_PASSWORD_SELECTORS)

    def confirm_password_selector(self) -> str | None:
        return self._password_sel_from(CONFIRM_PASSWORD_SELECTORS)

    # -- Phase 5: account-create driver actions ---------------------------
    def fill_profile(self, profile: dict) -> list[str]:
        """Best-effort fill of plain profile fields (name / phone) on a signup form.

        NEVER fills a password or secret field (those selectors are excluded and
        the secret only ever goes through ``browser.type_secret``). Returns the
        profile keys it actually filled."""
        filled: list[str] = []
        for key, selectors in PROFILE_SELECTORS.items():
            val = (profile or {}).get(key)
            if not val:
                continue
            for sel in selectors:
                loc = self._page.locator(sel).first
                if not self._usable(loc):
                    continue
                try:
                    loc.fill(str(val))
                    filled.append(key)
                    break
                except Exception:
                    continue
        return filled

    def _click_create_phrase(self, phrases: tuple[str, ...]) -> bool:
        """Click a signup-labelled button (SSO buttons are still never clicked)."""
        import re as _re

        for phrase in phrases:
            try:
                loc = self._page.get_by_role(
                    "button", name=_re.compile(_re.escape(phrase), _re.I)
                ).first
            except Exception:
                continue
            if not self._usable(loc):
                continue
            try:
                txt = (loc.inner_text() or "").lower()
            except Exception:
                txt = ""
            if any(w in txt for w in _SSO_WORDS):
                continue
            try:
                loc.click()
                return True
            except Exception:
                continue
        return False

    def click_create_submit(self) -> bool:
        """Click the account-CREATE submit on a signup form.

        The ONE place a signup submit is allowed (gated by the Phase-5 create
        flow). A signup-labelled phrase button is preferred; otherwise a generic
        CSS submit control is used WITHOUT the signup block (``block_signup=False``)
        but still never an SSO button.
        """
        if self._click_create_phrase(CREATE_PHRASES):
            return True
        return self._click_css_submit(SUBMIT_CSS, block_signup=False)

    def settle(self) -> None:
        try:
            self._page.wait_for_load_state("networkidle", timeout=4000)
        except Exception:
            pass


# ---- IMPURE: the login filler -------------------------------------------

class LoginFiller:
    """Deterministically drive a login form. Never generates or logs a password.

    The password is typed only by ``browser.type_secret`` onto a locator
    re-verified as ``input[type=password]``. Submit is clicked EXPLICITLY. SSO
    buttons and signup submits are never clicked.
    """

    def __init__(
        self,
        browser,
        *,
        probe: Probe | None = None,
        actions: LoginActions | None = None,
        password_timeout_s: float = 8.0,
    ):
        self.browser = browser
        self.probe = probe if probe is not None else PlaywrightProbe(browser.page)
        self.actions = actions if actions is not None else _PlaywrightActions(browser)
        self.password_timeout_s = password_timeout_s

    def login(self, credential) -> LoginResult:
        email = getattr(credential, "email", "") or ""
        before_url = _safe_url(self.probe)

        form = classify_login_form(self.probe)

        # Safety belt: a CAPTCHA-guarded page gets NO action at all.
        if wall_detector.classify(self.probe).reason == wall_detector.CAPTCHA:
            return LoginResult(CAPTCHA, email, form.kind)

        # Red-team #2: login-first must NEVER submit an account-creation form.
        if form.kind == SIGNUP:
            return LoginResult(STILL_ON_LOGIN, email, SIGNUP)

        # Never click an SSO button.
        if form.kind == SSO_ONLY:
            return LoginResult(SSO_ONLY, email, SSO_ONLY)

        # --- fill the identifier -------------------------------------------
        self.actions.fill_identifier(email)

        # --- two-step: advance, then wait (bounded) for the password -------
        if form.kind == TWO_STEP:
            self.actions.click_next()
            if not self.actions.wait_for_password(self.password_timeout_s):
                self.actions.settle()
                return LoginResult(
                    detect_login_outcome(before_url, self.probe), email, form.kind
                )

        # --- type the password onto a re-verified password field -----------
        sel = self.actions.password_selector()
        if sel is None:
            # No fillable password field: do not submit anything half-blind.
            self.actions.settle()
            return LoginResult(
                detect_login_outcome(before_url, self.probe), email, form.kind
            )
        self.browser.type_secret(sel, credential.password)

        # --- submit EXPLICITLY (never press Enter), then read the outcome --
        self.actions.click_submit()
        self.actions.settle()
        outcome = detect_login_outcome(before_url, self.probe)
        return LoginResult(outcome, email, form.kind)

    def submit_otp(self, code) -> LoginResult:
        """Type an OTP/2FA code into the code field and submit, then re-read the
        outcome. Used after a login returned OTP_REQUIRED and the code was fetched
        from email. Best-effort: if no code field is fillable we still re-probe."""
        before_url = _safe_url(self.probe)
        fill_otp = getattr(self.actions, "fill_otp", None)
        if callable(fill_otp) and fill_otp(str(code)):
            self.actions.click_submit()
        self.actions.settle()
        return LoginResult(detect_login_outcome(before_url, self.probe), "", "otp")

    # -- Phase 4: forgot-password reset driver --------------------------------
    def request_password_reset(self, email) -> bool:
        """Open the forgot-password flow, type the account email, and submit.

        Drives ONLY the reset *request*; it never types a password (there is no
        password on this page). Best-effort: returns True iff the request submit
        was clicked. A CAPTCHA-guarded page gets no action."""
        if wall_detector.classify(self.probe).reason == wall_detector.CAPTCHA:
            return False
        addr = getattr(email, "email", email) or ""
        self.actions.click_forgot_password()
        self.actions.settle()
        self.actions.fill_identifier(str(addr))
        submitted = self.actions.click_submit()
        self.actions.settle()
        return bool(submitted)

    def set_new_password(self, password) -> bool:
        """Type a NEW password onto a reset page and submit.

        The password is typed ONLY by ``browser.type_secret`` — never logged, never
        filled as plaintext — onto a locator re-verified as ``input[type=password]``
        (new field, and a DEDICATED confirm field when present). A CAPTCHA page or a
        page with no fillable new-password field gets no secret and returns False."""
        if wall_detector.classify(self.probe).reason == wall_detector.CAPTCHA:
            return False
        sel = self.actions.new_password_selector()
        if sel is None:
            self.actions.settle()
            return False
        self.browser.type_secret(sel, password)
        confirm = self.actions.confirm_password_selector()
        if confirm is not None and confirm != sel:
            self.browser.type_secret(confirm, password)
        submitted = self.actions.click_submit()
        self.actions.settle()
        return bool(submitted)

    # -- Phase 5: account-create driver ---------------------------------------
    def create_account(self, credential, *, profile=None, consent_log=None) -> bool:
        """Drive an account-creation (signup) form: fill email + a NEW password +
        optional profile fields, auto-tick a REQUIRED Terms/Privacy consent box
        (logged), then click the CREATE submit.

        This is the ONLY place the filler is permitted to submit a signup form —
        login-first NEVER does (red-team #2). It is called solely by the Phase-5
        create gate in :mod:`auth_flow`, after all its guards + the atomic claim.

        The password is typed ONLY by ``browser.type_secret`` onto a locator
        re-verified as ``input[type=password]`` (new field, plus a dedicated
        confirm field when present) — never logged, never filled as plaintext. A
        CAPTCHA page, or a page with no fillable new-password field, gets no
        secret and returns False.
        """
        if wall_detector.classify(self.probe).reason == wall_detector.CAPTCHA:
            return False
        email = getattr(credential, "email", "") or ""
        self.actions.fill_identifier(email)

        sel = self.actions.new_password_selector()
        if sel is None:
            self.actions.settle()
            return False
        self.browser.type_secret(sel, credential.password)
        confirm = self.actions.confirm_password_selector()
        if confirm is not None and confirm != sel:
            self.browser.type_secret(confirm, credential.password)

        # Best-effort profile (name/phone) — never a secret.
        if profile:
            fill_profile = getattr(self.actions, "fill_profile", None)
            if callable(fill_profile):
                try:
                    fill_profile(profile)
                except Exception:
                    pass

        # Auto-tick a REQUIRED Terms/Privacy box and LOG it (locked decision #6);
        # optional/marketing boxes are never ticked. Best-effort: a page without
        # the seam (unit test browser) just skips.
        page = getattr(self.browser, "page", None)
        if page is not None:
            try:
                from .form_filler import tick_required_consent  # lazy: avoid cycle
                tick_required_consent(page, log=consent_log)
            except Exception:
                pass

        submitted = self.actions.click_create_submit()
        self.actions.settle()
        return bool(submitted)
