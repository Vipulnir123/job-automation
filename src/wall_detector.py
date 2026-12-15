"""Page "wall" detector: classify what human-only obstacle (if any) a loaded
page is showing.

The worker drives a real browser through a job application. After navigating it
needs to know whether the page is a normal form ("clear") or a human-only WALL
it must hand to the phone: a CAPTCHA, a login page, an account-creation page, an
email-verification page, a 2FA/OTP prompt, or a consent/agreement gate.

This module is decoupled from Playwright (via the ``Probe`` protocol) so the
classification is pure and unit-testable with no real browser. ``PlaywrightProbe``
adapts a Playwright sync ``page`` to the protocol, guarding every call so a flaky
page never raises.

The ``reason`` strings returned here map 1:1 onto the engine's state machine
(src/fsm.py NEEDS_* states); do not invent new ones.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


# ---- Result -------------------------------------------------------------

@dataclass
class WallResult:
    """Outcome of classifying a page.

    reason:     one of the fixed strings below (maps to the engine's states).
    prompt:     a short human-facing instruction for the phone hand-off.
    confidence: rough 0..1 certainty; consent is deliberately low.
    """

    reason: str
    prompt: str
    confidence: float = 1.0


# ---- Reasons (the ONLY valid reason strings) ----------------------------

CLEAR = "clear"
CAPTCHA = "captcha"
LOGIN = "login"
ACCOUNT = "account"
EMAIL_VERIFY = "email_verify"
TWO_FA = "2fa"
CONSENT = "consent"

#: Every reason classify() may emit, for callers that want to validate.
REASONS = frozenset({CLEAR, CAPTCHA, LOGIN, ACCOUNT, EMAIL_VERIFY, TWO_FA, CONSENT})

#: Default human-facing prompt per reason.
PROMPTS = {
    CLEAR: "No obstacle detected; the page looks like a normal form.",
    CAPTCHA: "A 'verify you are human' check is up. Solve it in the live browser, then tap Done.",
    LOGIN: "Please sign in in the live browser, then tap Done.",
    ACCOUNT: "This site wants a new account. Create one in the live browser, then tap Done.",
    EMAIL_VERIFY: "The site sent a verification email. Confirm it, then tap Done.",
    TWO_FA: "A verification code is required. Enter it in the live browser, then tap Done.",
    CONSENT: "This page needs you to accept terms/consent. Review and accept in the live browser, then tap Done.",
}


# ---- Probe protocol -----------------------------------------------------

@runtime_checkable
class Probe(Protocol):
    """Minimal, synchronous view of a loaded page that classify() needs."""

    url: str

    def title(self) -> str: ...

    def text(self) -> str:
        """Visible body text (any case)."""
        ...

    def has(self, selector: str) -> bool:
        """True if >=1 element matches this CSS selector."""
        ...

    def visible(self, selector: str) -> bool:
        """True if the first match for this selector is actually visible.

        Distinguishes a real, interactive challenge the user must solve from a
        passive widget that merely exists in the DOM (e.g. an invisible
        reCAPTCHA v3 badge). Optional: classify() falls back to has() when a
        probe does not implement it."""
        ...


# ---- Classification -----------------------------------------------------

def _result(reason: str, confidence: float = 1.0) -> WallResult:
    return WallResult(reason=reason, prompt=PROMPTS[reason], confidence=confidence)


def classify(probe: Probe) -> WallResult:
    """Classify the obstacle (if any) a loaded page is showing.

    Order matters: check the stronger / less-ambiguous signals first
    (captcha, 2fa, email_verify, account, login) and the noisy consent gate
    last. When nothing matches, return "clear".
    """
    # Guard the probe reads so a flaky page can never break classification.
    try:
        title = (probe.title() or "").lower()
    except Exception:
        title = ""
    try:
        body = (probe.text() or "").lower()
    except Exception:
        body = ""
    try:
        url = (probe.url or "").lower()
    except Exception:
        url = ""

    def has(selector: str) -> bool:
        try:
            return bool(probe.has(selector))
        except Exception:
            return False

    def body_any(*needles: str) -> bool:
        return any(n in body for n in needles)

    def vis(selector: str) -> bool:
        # Prefer the probe's visibility check; fall back to existence for
        # minimal probes that don't implement visible().
        fn = getattr(probe, "visible", None)
        if callable(fn):
            try:
                return bool(fn(selector))
            except Exception:
                return False
        return has(selector)

    # --- captcha / interactive human-challenge ---------------------------
    # Two distinct things live here, and only one is a wall:
    #   1. A Cloudflare / Turnstile INTERSTITIAL blocks the whole page -> wall.
    #   2. A reCAPTCHA / hCaptcha WIDGET is a wall ONLY when it shows a VISIBLE
    #      challenge the user must act on. Greenhouse and many other ATS embed
    #      *invisible reCAPTCHA v3* -- a passive, score-only ".grecaptcha-badge"
    #      that never asks the user anything. Keying on the mere presence of a
    #      recaptcha iframe / .g-recaptcha (as before) flagged every such form as
    #      "solve the captcha" when there was nothing to solve. So require the
    #      active-challenge markers to be VISIBLE, and never match the badge or
    #      the hidden token field (.grecaptcha-badge / textarea.g-recaptcha-response).
    cf_interstitial = (
        "just a moment" in title
        or body_any(
            "verify you are human",
            "checking your browser",
            "needs to review the security of your connection",
            "security check",
            "are you a robot",
        )
        or has("#cf-challenge-running")
        or has("#challenge-form")
        or has("iframe[src*='turnstile']")
    )
    visible_challenge = (
        vis("iframe[src*='recaptcha/api2/bframe']")          # image-grid popup
        or vis("iframe[title*='recaptcha challenge' i]")     # challenge popup
        or vis(".g-recaptcha:not([data-size='invisible'])")  # explicit checkbox widget
        or vis(".h-captcha:not([data-size='invisible'])")
        or vis("iframe[src*='hcaptcha'][title*='checkbox' i]")
        or vis("iframe[src*='arkoselabs']")                  # always interactive
        or vis("iframe[src*='funcaptcha']")
    )
    if cf_interstitial or visible_challenge:
        return _result(CAPTCHA)

    # --- 2fa / OTP -------------------------------------------------------
    if body_any(
        "two-factor",
        "verification code",
        "authenticator app",
        "enter the code we sent",
        "one-time passcode",
        "otp",
    ):
        return _result(TWO_FA)

    # --- email verification ---------------------------------------------
    if body_any(
        "verify your email",
        "check your email",
        "confirmation link",
        "we sent a link",
    ):
        return _result(EMAIL_VERIFY)

    # --- account creation / sign-up -------------------------------------
    # Needs a STRUCTURAL signal, not bare text: an explicit sign-up URL, or an
    # anchored "create an account" phrase on a page that actually has a password
    # field. This avoids false positives on "Registered Nurse", "registration
    # number", or a "Sign up for job alerts" footer link on an ordinary form.
    has_password = has("input[type='password']")
    account_url = any(p in url for p in ("/register", "/signup", "/sign-up",
                                         "/create-account", "/createaccount"))
    # Anchored phrases only — NOT bare "register"/"sign up" (which match
    # "Registered Nurse", "registration number", "sign up for job alerts").
    account_text = body_any("create an account", "create your account",
                            "create a new account")
    if account_url or account_text:
        return _result(ACCOUNT)

    # --- login -----------------------------------------------------------
    # Require a password field OR a login-ish URL OR strong sign-in text --
    # a tiny "Log in" nav link alone must NOT trip this.
    loginish_url = any(part in url for part in ("/login", "/signin", "/sign-in"))
    strong_login_text = body_any("sign in", "log in") and (
        has_password or "password" in body
    )
    if has_password or loginish_url or strong_login_text:
        return _result(LOGIN)

    # --- consent / agreement gate (noisiest; keep LOW confidence, LAST) --
    consent_text = body_any(
        "i agree to the terms",
        "accept the terms",
        "privacy policy",
        "i consent",
    )
    looks_like_gate = (
        has("input[type='checkbox'][required]")
        or has("button[id*='accept']")
        or has("button[class*='accept']")
    )
    if consent_text and looks_like_gate:
        return _result(CONSENT, confidence=0.5)

    # --- nothing matched -------------------------------------------------
    return _result(CLEAR)


# ---- Playwright adapter -------------------------------------------------

class PlaywrightProbe:
    """Adapt a Playwright sync ``page`` to the Probe protocol.

    Every call is guarded so a flaky / navigating page never raises.
    """

    def __init__(self, page):
        self._page = page

    @property
    def url(self) -> str:
        try:
            return self._page.url
        except Exception:
            return ""

    def title(self) -> str:
        try:
            return self._page.title()
        except Exception:
            return ""

    def text(self) -> str:
        try:
            return self._page.inner_text("body")[:4000]
        except Exception:
            return ""

    def has(self, selector: str) -> bool:
        try:
            return self._page.locator(selector).count() > 0
        except Exception:
            return False

    def visible(self, selector: str) -> bool:
        try:
            loc = self._page.locator(selector)
            return loc.count() > 0 and loc.first.is_visible()
        except Exception:
            return False
