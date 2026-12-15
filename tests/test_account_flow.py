"""Phase 5 — account creation (Stage 4b). ALL mocked: no real browser, Gmail,
vault, or network, and no secret ever reaches a sink.

Covers:
  * src/account_detect.py  — classify_result() for every post-signup outcome.
  * src/form_filler.py      — tick_required_consent(): required Terms/Privacy box
    is auto-ticked + LOGGED; optional/marketing boxes are NEVER ticked.
  * src/login_form.py       — LoginFiller.create_account(): types the secret only
    via browser.type_secret, ticks consent, clicks the CREATE submit.
  * src/auth_flow.py        — the S10 CREATE branch end to end:
      NO_ACCOUNT -> create -> email_verify -> verified -> recovered;
      NO_ACCOUNT -> create -> logged_in -> recovered;
      ALREADY_EXISTS -> vault rollback -> pivot to reset -> recovered;
      not-in-allowlist / master-off / cap / lost-claim -> park (no mutation).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src import account_detect
from src.account_detect import (
    ALREADY_EXISTS, CAPTCHA, CONSENT, EMAIL_VERIFY, LOGGED_IN, RATE_LIMITED,
    TWO_FA, UNKNOWN, classify_result,
)
from src.auth_flow import AuthResolver
from src.auth_guard import AuthGuard, account_key
from src.form_filler import is_required_consent_label, tick_required_consent
from src.jobstore import JobStore
from src.login_form import (
    LoginFiller, LoginResult, NO_ACCOUNT, SUCCESS,
)

HOST = "acme.com"
EMAIL = "u@acme.com"
ACCT = account_key(EMAIL, HOST)
RESET_KEY = "ACME"
ADAPTER = SimpleNamespace(env_prefix="ACME")
GENPW = "GenPw!23456789abcd"


# ==========================================================================
# Fake probe (the real wall_detector / account_detect classifiers read it).
# ==========================================================================
class FakeProbe:
    def __init__(self, url="", title="", text="", selectors=()):
        self.url = url
        self._title = title
        self._text = text
        self._sel = set(selectors)

    def title(self):
        return self._title

    def text(self):
        return self._text

    def has(self, sel):
        return sel in self._sel


SIGNUP_PROBE = FakeProbe(
    url="https://acme.com/signup", text="create your account",
    selectors={"input[type='email']", "input[type='password']",
               "input[autocomplete='new-password']"},
)
CLEAR_PROBE = FakeProbe(url="https://acme.com/dashboard", title="Dashboard",
                        text="welcome back, you are signed in")
VERIFY_PROBE = FakeProbe(url="https://acme.com/signup/done",
                         text="please verify your email to continue")
EXISTS_PROBE = FakeProbe(
    url="https://acme.com/signup", text="that email is taken — please sign in",
    selectors={"input[type='email']", "input[type='password']"},
)


# ==========================================================================
# account_detect.classify_result — every branch
# ==========================================================================
def test_classify_logged_in_on_clear_dashboard():
    assert classify_result(CLEAR_PROBE) == LOGGED_IN


def test_classify_already_exists_beats_the_login_wall():
    # The page still looks like a login/account wall, but the explicit
    # "email is taken" marker wins and routes to the reset pivot.
    assert classify_result(EXISTS_PROBE) == ALREADY_EXISTS


def test_classify_email_verify():
    assert classify_result(VERIFY_PROBE) == EMAIL_VERIFY


def test_classify_captcha():
    p = FakeProbe(url="https://acme.com/signup",
                  selectors={".g-recaptcha:not([data-size='invisible'])"})
    assert classify_result(p) == CAPTCHA


def test_classify_two_fa():
    p = FakeProbe(text="enter the verification code we sent to your phone")
    assert classify_result(p) == TWO_FA


def test_classify_rate_limited():
    p = FakeProbe(text="too many attempts, please try again later")
    assert classify_result(p) == RATE_LIMITED


def test_classify_consent():
    p = FakeProbe(text="you must accept the terms and privacy policy",
                  selectors={"input[type='checkbox'][required]"})
    assert classify_result(p) == CONSENT


def test_classify_unknown_when_still_on_signup_form():
    # A signup form with a validation error is NOT logged-in -> park (UNKNOWN).
    p = FakeProbe(url="https://acme.com/signup", text="password must be longer",
                  selectors={"input[type='password']"})
    assert classify_result(p) == UNKNOWN


def test_classify_clear_but_error_text_is_not_logged_in():
    p = FakeProbe(url="https://acme.com/welcome", text="something went wrong")
    assert classify_result(p) == UNKNOWN


# ==========================================================================
# form_filler.tick_required_consent — auto-tick REQUIRED terms, never marketing
# ==========================================================================
class FakeLocator:
    def __init__(self, page, sel):
        self._page = page
        self._sel = sel
        self.first = self

    def check(self):
        self._page.checked.append(self._sel)


class FakeConsentPage:
    """A page whose evaluate() returns canned checkbox descriptors and whose
    locator().check() records which selectors were ticked."""

    def __init__(self, boxes):
        self._boxes = boxes
        self.checked: list[str] = []

    def evaluate(self, _js):
        return self._boxes

    def locator(self, sel):
        return FakeLocator(self, sel)


def test_is_required_consent_label_pure():
    assert is_required_consent_label("I agree to the Terms of Service", required=True)
    assert is_required_consent_label("Accept the Privacy Policy", required=True)
    # optional (not required) never qualifies
    assert not is_required_consent_label("I agree to the Terms", required=False)
    # marketing wins even if the site marks it required
    assert not is_required_consent_label(
        "Subscribe to our newsletter and offers", required=True)
    # a plain functional box is not an agreement
    assert not is_required_consent_label("Remember me", required=True)


def test_tick_required_consent_ticks_terms_logs_and_skips_marketing():
    logged: list[str] = []
    page = FakeConsentPage([
        {"id": "c0", "label": "I agree to the Terms & Privacy Policy",
         "required": True, "checked": False},
        {"id": "c1", "label": "Email me product updates and special offers",
         "required": True, "checked": False},      # marketing + required -> SKIP
        {"id": "c2", "label": "Subscribe to the newsletter",
         "required": False, "checked": False},     # optional -> SKIP
        {"id": "c3", "label": "Remember me on this device",
         "required": False, "checked": False},     # functional -> SKIP
    ])
    ticked = tick_required_consent(page, log=logged.append)

    assert ticked == ["I agree to the Terms & Privacy Policy"]
    assert page.checked == ['[data-jaf-consent="c0"]']   # ONLY the terms box
    assert len(logged) == 1 and "auto-ticked" in logged[0]
    assert "Terms" in logged[0]


def test_tick_required_consent_skips_already_checked_terms():
    logged: list[str] = []
    page = FakeConsentPage([
        {"id": "c0", "label": "I accept the Terms of Use", "required": True,
         "checked": True},   # already satisfied -> no tick, no log
    ])
    assert tick_required_consent(page, log=logged.append) == []
    assert page.checked == []
    assert logged == []


def test_tick_required_consent_swallows_a_broken_page():
    class Boom:
        def evaluate(self, _js):
            raise RuntimeError("page blew up")
    assert tick_required_consent(Boom(), log=lambda _l: None) == []


# ==========================================================================
# login_form.LoginFiller.create_account — secret only via type_secret
# ==========================================================================
class SecretBrowser:
    """Records type_secret calls; exposes a consent page for the create flow."""

    def __init__(self, page):
        self.page = page
        self.secrets: list[tuple[str, str]] = []

    def type_secret(self, selector, value):
        self.secrets.append((selector, value))


class CreateActions:
    def __init__(self, *, new_pw_sel="input[autocomplete='new-password']",
                 confirm_sel=None, create_ok=True):
        self.calls: list[tuple] = []
        self._new = new_pw_sel
        self._confirm = confirm_sel
        self._create_ok = create_ok

    def fill_identifier(self, value):
        self.calls.append(("fill_identifier", value))
        return "input[type='email']"

    def new_password_selector(self):
        self.calls.append(("new_password_selector",))
        return self._new

    def confirm_password_selector(self):
        self.calls.append(("confirm_password_selector",))
        return self._confirm

    def fill_profile(self, profile):
        self.calls.append(("fill_profile", dict(profile)))
        return list(profile)

    def click_create_submit(self):
        self.calls.append(("click_create_submit",))
        return self._create_ok

    def settle(self):
        self.calls.append(("settle",))

    def did(self, name):
        return any(c[0] == name for c in self.calls)


def _consent_page_one_required():
    return FakeConsentPage([
        {"id": "c0", "label": "I agree to the Terms and Privacy Policy",
         "required": True, "checked": False},
    ])


def test_create_account_types_secret_ticks_consent_and_submits():
    page = _consent_page_one_required()
    browser = SecretBrowser(page)
    actions = CreateActions()
    filler = LoginFiller(browser, probe=SIGNUP_PROBE, actions=actions)
    cred = SimpleNamespace(email=EMAIL, password=GENPW)

    logged: list[str] = []
    ok = filler.create_account(cred, profile={"first_name": "Vipul"},
                               consent_log=logged.append)

    assert ok is True
    # the secret was typed ONLY via browser.type_secret, onto the new-pw field
    assert browser.secrets == [("input[autocomplete='new-password']", GENPW)]
    assert actions.did("fill_identifier") and actions.did("click_create_submit")
    assert actions.did("fill_profile")
    # the required consent box was ticked and a line logged
    assert page.checked == ['[data-jaf-consent="c0"]']
    assert len(logged) == 1


def test_create_account_no_password_field_types_no_secret_and_returns_false():
    page = _consent_page_one_required()
    browser = SecretBrowser(page)
    actions = CreateActions(new_pw_sel=None)   # no fillable new-password field
    filler = LoginFiller(browser, probe=SIGNUP_PROBE, actions=actions)
    cred = SimpleNamespace(email=EMAIL, password=GENPW)

    assert filler.create_account(cred) is False
    assert browser.secrets == []                 # never typed a secret half-blind
    assert not actions.did("click_create_submit")
    assert page.checked == []                    # no consent ticked either


def test_create_account_also_types_a_dedicated_confirm_field():
    page = _consent_page_one_required()
    browser = SecretBrowser(page)
    actions = CreateActions(confirm_sel="input[name='confirm']")
    filler = LoginFiller(browser, probe=SIGNUP_PROBE, actions=actions)
    cred = SimpleNamespace(email=EMAIL, password=GENPW)

    assert filler.create_account(cred) is True
    assert browser.secrets == [
        ("input[autocomplete='new-password']", GENPW),
        ("input[name='confirm']", GENPW),
    ]


# ==========================================================================
# auth_flow — the S10 CREATE branch (fully automatic; fakes only)
# ==========================================================================
class FlowBrowser:
    def __init__(self):
        self.page = object()
        self.goto_calls: list[str] = []

    def goto(self, url):
        self.goto_calls.append(url)


class FlowVault:
    def __init__(self):
        self.sites: dict = {}
        self.saves = 0

    def set(self, site, email, password, *, source="manual", verified=True):
        self.sites[site.upper()] = {
            "email": email, "password": password, "source": source,
            "verified": verified,
        }

    def save(self):
        self.saves += 1

    def get(self, site):
        return self.sites.get(site.upper())

    def remove(self, site):
        return self.sites.pop(site.upper(), None) is not None

    def credentials(self, site):
        e = self.sites.get(site.upper())
        if not e or not e.get("email") or not e.get("password"):
            return None
        return e["email"], e["password"]

    def mark_verified(self, site):
        e = self.sites.get(site.upper())
        if not e:
            return False
        e["verified"] = True
        self.saves += 1
        return True

    def generate_password(self):
        return GENPW


class CreateSecrets:
    def __init__(self, cred, vault, *, gmail=EMAIL):
        self._cred = cred
        self._vault = vault
        self.gmail_address = gmail
        self.store_calls: list[tuple] = []

    def resolve(self, key, *, allow_global=True):
        return self._cred

    def can_persist_reset(self):
        return self._vault is not None

    def store_reset_password(self, site_key, email, password, *, source="reset"):
        self.store_calls.append((site_key, email, password, source))
        if self._vault is not None:
            self._vault.set(site_key, email, password, source=source, verified=False)
            self._vault.save()


class FlowAssist:
    def __init__(self, *, verify_link=None, reset_link=None):
        self.verify_link = verify_link
        self.reset_link = reset_link
        self.verify_calls = 0
        self.reset_calls = 0

    def fetch_claimable_link(self, *, since_epoch, site_domain=None):
        self.verify_calls += 1
        self.verify_site_domain = site_domain
        return self.verify_link

    def fetch_claimable_reset_link(self, *, since_epoch, site_domain):
        self.reset_calls += 1
        return self.reset_link


class FlowFiller:
    """Fake driver: scripts login outcomes, records create/reset actions, and —
    like a real browser — flips the page to 'clear' after a SUCCESS login and to
    the post-signup page after create_account."""

    def __init__(self, login_outcomes, *, stage, post_probe, clear_probe=CLEAR_PROBE):
        self._outcomes = list(login_outcomes)
        self.stage = stage
        self.post_probe = post_probe
        self.clear_probe = clear_probe
        self.login_called = 0
        self.create_called = 0
        self.reset_requested = 0
        self.set_pw_called = 0
        self.profiles: list = []

    def login(self, cred):
        self.login_called += 1
        outcome = self._outcomes.pop(0)
        if outcome == SUCCESS:
            self.stage["probe"] = self.clear_probe
        return LoginResult(outcome, getattr(cred, "email", ""), "single")

    def create_account(self, cred, *, profile=None, consent_log=None):
        self.create_called += 1
        self.profiles.append(profile)
        self.stage["probe"] = self.post_probe
        return True

    def request_password_reset(self, email):
        self.reset_requested += 1
        return True

    def set_new_password(self, password):
        self.set_pw_called += 1
        return True


def _csettings(*, allow_create=True, allowlist=("acme.com",)):
    return SimpleNamespace(auth={
        "enabled": True, "auto_login_hosts": [], "login_submits_max": 2,
        "min_seconds_between_logins": 30, "lockout_cooldown_h": 24,
        "allow_account_creation": allow_create,
        "create_allowlist": list(allowlist),
    })


def _create_cred():
    return SimpleNamespace(email=EMAIL, password="oldpw", site_key=RESET_KEY,
                           source="env", shared=False, resettable=True)


def _create_resolver(store, *, filler, vault, secrets, assist, stage, settings=None):
    settings = settings or _csettings()
    guard = AuthGuard(store, settings)
    return AuthResolver(
        secrets, store, vault=vault, email_assist=assist, guard=guard,
        settings=settings, filler_factory=lambda b: filler,
        probe_factory=lambda b: stage["probe"],
    )


def _run(res, browser):
    return res.resolve(browser, None, ADAPTER, "account", HOST,
                       since_epoch=50.0, now=1000.0)


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "jobs.db"))
    yield s
    s.close()


def test_no_account_create_email_verify_then_verified_recovered(store):
    stage = {"probe": SIGNUP_PROBE}
    vault = FlowVault()
    secrets = CreateSecrets(_create_cred(), vault)
    assist = FlowAssist(verify_link="https://acme.com/verify?t=1")
    filler = FlowFiller([NO_ACCOUNT, SUCCESS], stage=stage, post_probe=VERIFY_PROBE)
    res = _create_resolver(store, filler=filler, vault=vault, secrets=secrets,
                           assist=assist, stage=stage)
    browser = FlowBrowser()

    assert _run(res, browser) == "recovered"
    assert filler.create_called == 1
    assert assist.verify_calls == 1
    assert browser.goto_calls == ["https://acme.com/verify?t=1"]
    assert filler.login_called == 2        # resolve NO_ACCOUNT + the confirm re-login
    # write-ahead stored as 'created', then promoted to verified after confirm
    entry = vault.get(RESET_KEY)
    assert entry["source"] == "created" and entry["verified"] is True
    assert entry["password"] == GENPW
    # exactly one create consumed; the account is now claimed
    assert store.count_auth_attempts(ACCT, "create") == 1
    assert store.claim_account(ACCT) is False


def test_write_ahead_created_entry_is_unverified_until_confirmed(store):
    # If the verification link never arrives, we park with the created password
    # safely in the vault but still UNVERIFIED (never usable blindly).
    stage = {"probe": SIGNUP_PROBE}
    vault = FlowVault()
    secrets = CreateSecrets(_create_cred(), vault)
    assist = FlowAssist(verify_link=None)   # Gmail yields no verification link
    filler = FlowFiller([NO_ACCOUNT], stage=stage, post_probe=VERIFY_PROBE)
    res = _create_resolver(store, filler=filler, vault=vault, secrets=secrets,
                           assist=assist, stage=stage)

    assert _run(res, FlowBrowser()) == "stuck"
    assert filler.create_called == 1
    entry = vault.get(RESET_KEY)
    assert entry is not None and entry["verified"] is False
    assert entry["source"] == "created"
    assert store.count_auth_attempts(ACCT, "create") == 1   # slot consumed, no re-fire


def test_no_account_create_logged_in_straight_through(store):
    stage = {"probe": SIGNUP_PROBE}
    vault = FlowVault()
    secrets = CreateSecrets(_create_cred(), vault)
    assist = FlowAssist()
    filler = FlowFiller([NO_ACCOUNT], stage=stage, post_probe=CLEAR_PROBE)
    res = _create_resolver(store, filler=filler, vault=vault, secrets=secrets,
                           assist=assist, stage=stage)

    assert _run(res, FlowBrowser()) == "recovered"
    assert filler.create_called == 1
    assert filler.login_called == 1          # no re-login needed; signup logged us in
    entry = vault.get(RESET_KEY)
    assert entry["source"] == "created" and entry["verified"] is True


def test_already_exists_rolls_back_and_pivots_to_reset(store):
    stage = {"probe": SIGNUP_PROBE}
    vault = FlowVault()
    secrets = CreateSecrets(_create_cred(), vault)
    assist = FlowAssist(reset_link="https://acme.com/password_reset?t=9")
    # login #1 = NO_ACCOUNT (resolve); login #2 = SUCCESS (reset re-login)
    filler = FlowFiller([NO_ACCOUNT, SUCCESS], stage=stage, post_probe=EXISTS_PROBE)
    res = _create_resolver(store, filler=filler, vault=vault, secrets=secrets,
                           assist=assist, stage=stage)
    browser = FlowBrowser()

    assert _run(res, browser) == "recovered"
    # create was attempted, then the reset branch drove request -> set pw -> relogin
    assert filler.create_called == 1
    assert filler.reset_requested == 1
    assert filler.set_pw_called == 1
    assert assist.reset_calls == 1
    assert browser.goto_calls == ["https://acme.com/password_reset?t=9"]
    # the write-ahead 'created' entry was rolled back and replaced by a 'reset' one
    entry = vault.get(RESET_KEY)
    assert entry["source"] == "reset" and entry["verified"] is True
    assert entry["password"] == GENPW
    # the single claim covered BOTH create and the reset pivot
    assert store.count_auth_attempts(ACCT, "create") == 1
    assert store.count_auth_attempts(ACCT, "reset") == 1
    # 'created' write-ahead then 'reset' write-ahead were both recorded
    assert [c[3] for c in secrets.store_calls] == ["created", "reset"]


def test_not_in_allowlist_parks_without_mutation(store):
    stage = {"probe": SIGNUP_PROBE}
    vault = FlowVault()
    secrets = CreateSecrets(_create_cred(), vault)
    filler = FlowFiller([NO_ACCOUNT], stage=stage, post_probe=CLEAR_PROBE)
    res = _create_resolver(store, filler=filler, vault=vault, secrets=secrets,
                           assist=FlowAssist(), stage=stage,
                           settings=_csettings(allowlist=()))   # empty allowlist

    assert _run(res, FlowBrowser()) == "stuck"
    assert filler.create_called == 0
    assert secrets.store_calls == []
    assert store.count_auth_attempts(ACCT, "create") == 0
    assert store.claim_account(ACCT) is True   # never claimed


def test_master_switch_off_parks_without_mutation(store):
    stage = {"probe": SIGNUP_PROBE}
    vault = FlowVault()
    secrets = CreateSecrets(_create_cred(), vault)
    filler = FlowFiller([NO_ACCOUNT], stage=stage, post_probe=CLEAR_PROBE)
    res = _create_resolver(store, filler=filler, vault=vault, secrets=secrets,
                           assist=FlowAssist(), stage=stage,
                           settings=_csettings(allow_create=False))

    assert _run(res, FlowBrowser()) == "stuck"
    assert filler.create_called == 0
    assert secrets.store_calls == []


def test_create_once_cap_parks_with_no_second_create(store):
    # a create is already on record for this account -> may_create() is False
    store.record_auth_attempt(ACCT, "create", cred_fpr="prior", now=1.0)
    stage = {"probe": SIGNUP_PROBE}
    vault = FlowVault()
    secrets = CreateSecrets(_create_cred(), vault)
    filler = FlowFiller([NO_ACCOUNT], stage=stage, post_probe=CLEAR_PROBE)
    res = _create_resolver(store, filler=filler, vault=vault, secrets=secrets,
                           assist=FlowAssist(), stage=stage)

    assert _run(res, FlowBrowser()) == "stuck"
    assert filler.create_called == 0
    assert secrets.store_calls == []
    assert store.count_auth_attempts(ACCT, "create") == 1   # still just the one


def test_lost_claim_blocks_a_second_create(store):
    # A peer already claimed this account -> we park BEFORE any mutation.
    store.claim_account(ACCT, owner="peer", now=1.0)
    stage = {"probe": SIGNUP_PROBE}
    vault = FlowVault()
    secrets = CreateSecrets(_create_cred(), vault)
    filler = FlowFiller([NO_ACCOUNT], stage=stage, post_probe=CLEAR_PROBE)
    res = _create_resolver(store, filler=filler, vault=vault, secrets=secrets,
                           assist=FlowAssist(), stage=stage)

    assert _run(res, FlowBrowser()) == "stuck"
    assert filler.create_called == 0
    assert secrets.store_calls == []
    assert vault.get(RESET_KEY) is None


def test_create_degrades_to_park_when_vault_cannot_persist(store):
    # No vault to write-ahead into -> park (never a plaintext side-store).
    stage = {"probe": SIGNUP_PROBE}
    secrets = CreateSecrets(_create_cred(), vault=None)
    filler = FlowFiller([NO_ACCOUNT], stage=stage, post_probe=CLEAR_PROBE)
    res = _create_resolver(store, filler=filler, vault=None, secrets=secrets,
                           assist=FlowAssist(), stage=stage)

    assert _run(res, FlowBrowser()) == "stuck"
    assert filler.create_called == 0
    assert secrets.store_calls == []
    assert store.count_auth_attempts(ACCT, "create") == 0
