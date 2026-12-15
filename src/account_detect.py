"""Classify the page a site shows AFTER an account-creation (signup) submit.

Phase 5 of Stage 4b. ``AuthResolver._handle_create`` drives a signup form (email
+ a code-generated password + profile + a required-consent tick) and then needs
to know, deterministically and WITHOUT the Brain, what the post-signup page is so
it can route:

    LOGGED_IN      — signup logged us straight in           -> mark verified, recover
    ALREADY_EXISTS — the email is already registered         -> roll back, pivot to reset
    EMAIL_VERIFY   — a "verify your email" link was sent      -> auto-open it, then re-login
    CAPTCHA        — a human-only challenge appeared          -> park (bot never solves)
    TWO_FA         — an OTP step appeared                     -> park / 2fa
    CONSENT        — an unticked agreement still blocks it    -> park
    RATE_LIMITED   — the site throttled the signup            -> park
    UNKNOWN        — anything else                            -> park

This module is PURE: it reads ONLY the page (title / text / url / has-selector)
through the same :class:`~src.wall_detector.Probe` protocol the rest of the auth
layer uses, so it is fully unit-testable with a fake probe and never touches a
real browser, Gmail, or a secret. It reuses :func:`wall_detector.classify` for the
captcha / 2fa / email-verify / consent signals and adds its own marker tables for
the two signup-specific outcomes (ALREADY_EXISTS, RATE_LIMITED) and a conservative
LOGGED_IN gate.
"""
from __future__ import annotations

from . import wall_detector
from .wall_detector import PlaywrightProbe, Probe  # re-exported seam  # noqa: F401

# ---- Results (the ONLY strings classify_result may emit) ----------------

LOGGED_IN = "logged_in"
ALREADY_EXISTS = "already_exists"
EMAIL_VERIFY = "email_verify"
CAPTCHA = "captcha"
TWO_FA = "2fa"
CONSENT = "consent"
RATE_LIMITED = "rate_limited"
UNKNOWN = "unknown"

RESULTS = frozenset({
    LOGGED_IN, ALREADY_EXISTS, EMAIL_VERIFY, CAPTCHA, TWO_FA, CONSENT,
    RATE_LIMITED, UNKNOWN,
})


# ---- Marker tables ------------------------------------------------------

#: "This email already has an account" signals — the explicit, unambiguous cue
#: that drives the create -> reset pivot. Kept specific so a generic "sign in"
#: link on a signup page never trips it.
_ALREADY_EXISTS_MARKERS: tuple[str, ...] = (
    "already registered",
    "already have an account",
    "account already exists",
    "an account already exists",
    "email is taken",
    "email address is taken",
    "email already in use",
    "e-mail already in use",
    "email already registered",
    "email address already",
    "already in use",
    "already associated with an account",
    "user already exists",
    "username already exists",
    "an account with this email",
    "account with that email already",
    "you already have an account",
)

#: Throttle / rate-limit signals (a transient block — park, never retry blindly).
_RATE_LIMIT_MARKERS: tuple[str, ...] = (
    "too many requests",
    "too many attempts",
    "too many signups",
    "rate limit",
    "rate-limited",
    "slow down",
    "try again later",
    "please try again in",
    "please wait a few minutes",
)

#: Email-verification body cues (in addition to wall_detector's EMAIL_VERIFY).
_EMAIL_VERIFY_MARKERS: tuple[str, ...] = (
    "verify your email",
    "verify your account",
    "check your email",
    "confirm your email",
    "confirmation link",
    "verification email",
    "we sent a link",
    "we've sent a link",
    "we have sent you an email",
    "almost there",
)

#: Generic failure phrases that block a conservative LOGGED_IN verdict.
_ERROR_MARKERS: tuple[str, ...] = (
    "something went wrong",
    "please try again",
    "an error occurred",
    "there was a problem",
    "could not create",
    "couldn't create",
    "unable to create",
    "password must",
    "password is too",
    "invalid email",
    "is required",
)

#: URL fragments that mean "still on a signup / login page" (NOT logged in).
_AUTH_URL_PARTS: tuple[str, ...] = (
    "/login", "/signin", "/sign-in", "/log-in", "/logon", "/auth/",
    "/register", "/signup", "/sign-up", "/create-account", "/createaccount",
    "/join",
)


# ---- Pure probe helpers (guarded exactly like login_form) ---------------

def _safe_text(probe: Probe) -> str:
    try:
        return (probe.text() or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _safe_url(probe: Probe) -> str:
    try:
        return (probe.url or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _any(body: str, markers: tuple[str, ...]) -> bool:
    return any(m in body for m in markers)


def _on_auth_url(url: str) -> bool:
    return any(part in url for part in _AUTH_URL_PARTS)


# ---- Classification -----------------------------------------------------

def classify_result(probe: Probe) -> str:
    """Classify the post-signup page. Reads ONLY the page; never a secret.

    Order matters, strongest / least-ambiguous first:
      1. CAPTCHA              (a human-only challenge — bot never solves it);
      2. ALREADY_EXISTS       (explicit "email is taken" — drives the reset pivot);
      3. TWO_FA               (an OTP step);
      4. EMAIL_VERIFY         (a verification link was emailed);
      5. RATE_LIMITED         (the site throttled us);
      6. CONSENT              (an agreement still blocks completion);
      7. LOGGED_IN            (a clear page that LEFT the signup/login URL, no error);
      8. UNKNOWN              (anything else — park).
    """
    body = _safe_text(probe)
    url = _safe_url(probe)
    wall = wall_detector.classify(probe)

    if wall.reason == wall_detector.CAPTCHA:
        return CAPTCHA

    # ALREADY_EXISTS is checked BEFORE the wall reasons because the signup page it
    # appears on still looks like an ACCOUNT/LOGIN wall to wall_detector.
    if _any(body, _ALREADY_EXISTS_MARKERS):
        return ALREADY_EXISTS

    if wall.reason == wall_detector.TWO_FA:
        return TWO_FA

    if wall.reason == wall_detector.EMAIL_VERIFY or _any(body, _EMAIL_VERIFY_MARKERS):
        return EMAIL_VERIFY

    if _any(body, _RATE_LIMIT_MARKERS):
        return RATE_LIMITED

    if wall.reason == wall_detector.CONSENT:
        return CONSENT

    # Conservative LOGGED_IN gate: the page is clear (no wall), it LEFT the
    # signup/login URL, and it carries no error/validation text. Anything short of
    # that is UNKNOWN and parks — we never report a logged-in account on a page
    # that might still be the (failed) signup form.
    if (
        wall.reason == wall_detector.CLEAR
        and not _on_auth_url(url)
        and not _any(body, _ERROR_MARKERS)
    ):
        return LOGGED_IN

    return UNKNOWN
