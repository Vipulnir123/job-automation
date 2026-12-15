"""Tests for AuthResolver orchestration (src/auth_flow.py) with FAKES — no real
browser, no secrets, no Gmail, no Brain. Plus a proof that the auto-login path in
the applicator NEVER invokes the Brain on an auth page."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.auth_flow import AuthResolver
from src.auth_guard import AuthGuard, account_key, cred_fpr
from src.jobstore import JobStore
from src.login_form import (
    BAD_CREDENTIALS, LoginResult, OTP_REQUIRED, SUCCESS,
)

HOST = "acme.com"
EMAIL = "u@acme.com"
ACCT = account_key(EMAIL, HOST)


# -- fakes ------------------------------------------------------------------
class FakeProbe:
    """Minimal Probe the real wall_detector/login_form classifiers can read."""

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


CLEAR_PROBE = FakeProbe(url="https://acme.com/dashboard", title="Dashboard",
                        text="welcome back, you are signed in")
CAPTCHA_PROBE = FakeProbe(url="https://acme.com/login",
                          selectors={".g-recaptcha:not([data-size='invisible'])"})


class FakeFiller:
    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.login_called = 0
        self.otp_called = 0

    def login(self, cred):
        self.login_called += 1
        return LoginResult(self._outcomes.pop(0), getattr(cred, "email", ""), "single")

    def submit_otp(self, code):
        self.otp_called += 1
        return LoginResult(self._outcomes.pop(0), "", "otp")


class FakeSecrets:
    def __init__(self, cred):
        self._cred = cred

    def resolve(self, key, *, allow_global=True):
        return self._cred


class FakeAssist:
    def __init__(self, code=None):
        self._code = code

    def fetch_code(self, *, since_epoch):
        return self._code


def _cred():
    return SimpleNamespace(email=EMAIL, password="hunter2", site_key="ACME", source="env")


def _settings(*, allow_password_reset=True):
    return SimpleNamespace(auth={
        "enabled": True, "auto_login_hosts": [], "login_submits_max": 2,
        "min_seconds_between_logins": 30, "lockout_cooldown_h": 24,
        "allow_password_reset": allow_password_reset,
    })


def _resolver(store, *, filler=None, probe=CLEAR_PROBE, assist=None, secrets=None):
    settings = _settings()
    guard = AuthGuard(store, settings)
    return AuthResolver(
        secrets or FakeSecrets(_cred()), store, vault=None, email_assist=assist,
        guard=guard, settings=settings,
        filler_factory=lambda b: filler, probe_factory=lambda b: probe,
    )


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "jobs.db"))
    yield s
    s.close()


ADAPTER = SimpleNamespace(env_prefix="ACME")   # known adapter -> host allowed


def _resolve(res, store):
    return res.resolve(object(), None, ADAPTER, "login", HOST,
                       since_epoch=0.0, now=1000.0)


# -- outcomes ---------------------------------------------------------------
def test_success_returns_recovered_and_records_attempt(store):
    filler = FakeFiller([SUCCESS])
    res = _resolver(store, filler=filler, probe=CLEAR_PROBE)
    assert _resolve(res, store) == "recovered"
    assert filler.login_called == 1
    assert store.count_auth_attempts(ACCT, "login") == 1   # ledger recorded by fpr


def test_bad_credentials_parks_stuck(store):
    filler = FakeFiller([BAD_CREDENTIALS])
    res = _resolver(store, filler=filler, probe=CLEAR_PROBE)
    assert _resolve(res, store) == "stuck"


def test_pre_type_captcha_returns_captcha_without_typing(store):
    filler = FakeFiller([])   # login must NOT be called
    res = _resolver(store, filler=filler, probe=CAPTCHA_PROBE)
    assert _resolve(res, store) == "captcha"
    assert filler.login_called == 0
    assert store.count_auth_attempts(ACCT, "login") == 0   # no attempt consumed


def test_otp_fetched_and_typed_reaches_recovered(store):
    filler = FakeFiller([OTP_REQUIRED, SUCCESS])
    res = _resolver(store, filler=filler, probe=CLEAR_PROBE, assist=FakeAssist(code="314159"))
    assert _resolve(res, store) == "recovered"
    assert filler.otp_called == 1


def test_otp_without_code_parks_2fa(store):
    filler = FakeFiller([OTP_REQUIRED])
    res = _resolver(store, filler=filler, probe=CLEAR_PROBE, assist=FakeAssist(code=None))
    assert _resolve(res, store) == "2fa"
    assert filler.otp_called == 0


def test_cap_exhausted_parks_stuck_without_attempting(store):
    # Two distinct credentials already tried -> the cap (2) is spent.
    store.record_auth_attempt(ACCT, "login", cred_fpr="aa", now=1.0)
    store.record_auth_attempt(ACCT, "login", cred_fpr="bb", now=2.0)
    filler = FakeFiller([SUCCESS])   # must not be reached
    res = _resolver(store, filler=filler, probe=CLEAR_PROBE)
    assert _resolve(res, store) == "stuck"
    assert filler.login_called == 0


def test_kill_switch_parks_stuck(store, monkeypatch):
    monkeypatch.setenv("JOB_AUTOMATION_KILL", "1")
    filler = FakeFiller([SUCCESS])
    res = _resolver(store, filler=filler, probe=CLEAR_PROBE)
    assert _resolve(res, store) == "stuck"
    assert filler.login_called == 0


def test_unknown_host_not_allowlisted_parks_stuck(store):
    filler = FakeFiller([SUCCESS])
    res = _resolver(store, filler=filler, probe=CLEAR_PROBE)
    unknown = SimpleNamespace(env_prefix="")   # not a known adapter
    out = res.resolve(object(), None, unknown, "login", "random-site.example",
                      since_epoch=0.0, now=1000.0)
    assert out == "stuck"
    assert filler.login_called == 0


def test_resolver_never_imports_the_brain():
    import src.auth_flow as mod
    assert "brain" not in dir(mod)          # the module does not pull in the Brain


# -- red-team #3: the non-navigating per-adapter logged-in signal -----------
# The conservative SUCCESS gate must honor an adapter's explicit True/False from a
# NON-navigating probe. These exercise both safety-critical branches that the
# None-only default (ADAPTER has no probe) never reaches.

def test_adapter_signal_false_parks_stuck_even_on_clear_page(store):
    # The page re-probes clear, but the adapter's non-navigating probe says we are
    # NOT actually logged in -> the gate must refuse SUCCESS and park.
    filler = FakeFiller([SUCCESS])
    res = _resolver(store, filler=filler, probe=CLEAR_PROBE)
    adapter = SimpleNamespace(env_prefix="ACME",
                              auth_logged_in_probe=lambda browser: False)
    out = res.resolve(object(), None, adapter, "login", HOST,
                      since_epoch=0.0, now=1000.0)
    assert out == "stuck"
    assert filler.login_called == 1          # we did attempt before the gate


def test_adapter_signal_true_reaches_recovered(store):
    filler = FakeFiller([SUCCESS])
    res = _resolver(store, filler=filler, probe=CLEAR_PROBE)
    adapter = SimpleNamespace(env_prefix="ACME",
                              auth_logged_in_probe=lambda browser: True)
    out = res.resolve(object(), None, adapter, "login", HOST,
                      since_epoch=0.0, now=1000.0)
    assert out == "recovered"


def test_adapter_signal_none_when_no_probe_falls_back_to_dom(store):
    # No probe on the adapter -> _adapter_signal is None -> the DOM/URL wall probe
    # (CLEAR_PROBE) alone decides, and a clear page recovers.
    res = _resolver(store, filler=FakeFiller([SUCCESS]), probe=CLEAR_PROBE)
    assert res._adapter_signal(SimpleNamespace(env_prefix="ACME"), object()) is None
    assert _resolve(res, store) == "recovered"


def test_adapter_signal_swallows_a_raising_probe(store):
    # A broken probe must not raise into the gate; it degrades to None (no signal).
    def boom(browser):
        raise RuntimeError("probe blew up")
    res = _resolver(store, filler=FakeFiller([SUCCESS]), probe=CLEAR_PROBE)
    adapter = SimpleNamespace(env_prefix="ACME", auth_logged_in_probe=boom)
    assert res._adapter_signal(adapter, object()) is None


# -- locked decision: per-site-first-then-global credential ladder ----------
# FakeSecrets above ignores allow_global, so these use a ladder-aware fake that
# returns None for allow_global=False on the site keys and a DISTINCT global
# credential only for allow_global=True — making the ordering non-vacuous.

SITE_EMAIL = "per-site@acme.com"
GLOBAL_EMAIL = "shared-for-all@gmail.com"


class LadderSecrets:
    """Honors allow_global and the key, unlike FakeSecrets. Per-site creds are
    returned only for allow_global=False lookups of their exact key; the shared
    global pair is returned only for an allow_global=True lookup."""

    def __init__(self, per_site=None, global_cred=None):
        self._per_site = dict(per_site or {})
        self._global = global_cred

    def resolve(self, key, *, allow_global=True):
        if allow_global:
            return self._global
        return self._per_site.get(key)


def _ladder_resolver(store, secrets):
    settings = _settings()
    guard = AuthGuard(store, settings)
    return AuthResolver(secrets, store, vault=None, email_assist=None,
                        guard=guard, settings=settings)


def test_credential_ladder_uses_global_pair_when_no_per_site_key(store):
    glob = SimpleNamespace(email=GLOBAL_EMAIL, password="g", site_key="*", source="global")
    res = _ladder_resolver(store, LadderSecrets(per_site={}, global_cred=glob))
    cred = res._resolve_credential(ADAPTER, HOST)
    assert cred is not None and cred.email == GLOBAL_EMAIL


def test_credential_ladder_prefers_per_site_over_global(store):
    site = SimpleNamespace(email=SITE_EMAIL, password="s", site_key="ACME", source="env")
    glob = SimpleNamespace(email=GLOBAL_EMAIL, password="g", site_key="*", source="global")
    # ADAPTER.env_prefix == "ACME" -> first candidate key is "ACME".
    res = _ladder_resolver(store, LadderSecrets(per_site={"ACME": site}, global_cred=glob))
    cred = res._resolve_credential(ADAPTER, HOST)
    assert cred is not None and cred.email == SITE_EMAIL


def test_credential_ladder_none_when_neither_resolves(store):
    res = _ladder_resolver(store, LadderSecrets(per_site={}, global_cred=None))
    assert res._resolve_credential(ADAPTER, HOST) is None


# ==========================================================================
# Applicator proof: the auto-login path NEVER calls the Brain on an auth page.
# ==========================================================================
from src.applicator import Applicator  # noqa: E402
from src.human_loop import ReviewResult  # noqa: E402
from src.models import FieldAnswer, FormField  # noqa: E402
from src.wall_detector import WallResult  # noqa: E402


class SpyBrain:
    def __init__(self, events):
        self.events = events

    def answer_fields(self, fields, profile, ctx):
        self.events.append("brain")
        return [FieldAnswer("f1", "Vipul", 0.9, False, label="Name")]


class FakeResolver:
    def __init__(self, events, verdict, clear_state):
        self.events = events
        self.verdict = verdict
        self._clear = clear_state

    def resolve(self, browser, gate, adapter, reason, host, *, since_epoch):
        self.events.append("resolve")
        if self.verdict == "recovered":
            self._clear["clear"] = True
        return self.verdict


class GateStub:
    def __init__(self, wall_ret):
        self._wall = wall_ret

    def wall(self, reason, prompt, screenshot=None):
        return self._wall

    def review(self, answers, *, threshold=0.75):
        return ReviewResult(approved=True, answers=answers)

    def confirm_submit(self):
        return True

    def before_submit(self):
        pass

    def after_submit(self, ok):
        pass


class FakeBrowser:
    def __init__(self):
        self.page = object()

    def screenshot(self, path):
        pass

    def goto(self, url):
        pass


class FakeAdapter:
    name = "fake"
    env_prefix = "ACME"
    auto_login = False
    is_multi_step = False

    def __init__(self, cfg):
        pass

    def open_form(self, browser, url):
        pass

    def get_fields(self, browser):
        return [FormField("f1", "Name", "text", "#f1")]

    def fill(self, browser, fields, answers, documents=None):
        return []

    def advance(self, browser):
        return False


def _make_app(tmp_path):
    events = []
    app = Applicator.__new__(Applicator)        # skip Brain/Profile construction
    app.settings = SimpleNamespace(
        browser={},
        review={"confidence_threshold": 0.75, "always_ask_topics": []},
        output={"screenshots": False, "applications_dir": "apps"},
    )
    app.secrets = SimpleNamespace()
    app.profile = SimpleNamespace(data={"documents": {}})
    app.brain = SpyBrain(events)
    return app, events


def test_auto_login_recovered_then_brain_runs_only_after_clear(tmp_path, monkeypatch):
    clear = {"clear": False}
    monkeypatch.setattr(
        "src.wall_detector.classify",
        lambda probe: WallResult("clear", "") if clear["clear"] else WallResult("login", "sign in"),
    )
    monkeypatch.setattr("src.applicator.pick_adapter", lambda url: FakeAdapter)
    monkeypatch.setattr("src.applicator.ROOT", tmp_path)
    app, events = _make_app(tmp_path)
    resolver = FakeResolver(events, "recovered", clear)

    ok = app.apply(FakeBrowser(), "https://acme.com/apply", dry_run=True,
                   gate=GateStub(True), detect_walls=True, auth_resolver=resolver)

    assert ok is True
    # The resolver (auto-login) ran FIRST; the Brain was reached only once the page
    # was clear — never on the login page.
    assert events == ["resolve", "brain"]


def test_auto_login_stuck_parks_and_never_calls_brain(tmp_path, monkeypatch):
    clear = {"clear": False}
    monkeypatch.setattr("src.wall_detector.classify",
                        lambda probe: WallResult("login", "sign in"))
    monkeypatch.setattr("src.applicator.pick_adapter", lambda url: FakeAdapter)
    monkeypatch.setattr("src.applicator.ROOT", tmp_path)
    app, events = _make_app(tmp_path)
    resolver = FakeResolver(events, "stuck", clear)

    ok = app.apply(FakeBrowser(), "https://acme.com/apply", dry_run=True,
                   gate=GateStub(False), detect_walls=True, auth_resolver=resolver)

    assert ok is False
    assert "brain" not in events       # the Brain never ran behind an unverified login
    assert events == ["resolve"]


# ==========================================================================
# Phase 4 — forgot-password RESET branch (fully automatic; fakes only).
# No real browser / Gmail / vault. Keyed off WRONG_PASSWORD_CONFIRMED ALONE.
# ==========================================================================
from src.login_form import WRONG_PASSWORD_CONFIRMED  # noqa: E402

RESET_KEY = "ACME"  # site_key_for(host=acme.com, adapter ACME) -> "ACME"


class ResetFiller:
    """Fake driver exposing login + the two reset actions. Captures a snapshot of
    the vault entry at set_new_password time so a test can prove the write-ahead
    happened BEFORE the new password was typed."""

    def __init__(self, login_outcomes, *, vault=None):
        self._outcomes = list(login_outcomes)
        self._vault = vault
        self.login_called = 0
        self.reset_requested = 0
        self.set_pw_called = 0
        self.events = []
        self.vault_at_set = None

    def login(self, cred):
        self.login_called += 1
        self.events.append("login")
        return LoginResult(self._outcomes.pop(0), getattr(cred, "email", ""), "single")

    def request_password_reset(self, email):
        self.reset_requested += 1
        self.events.append("request_reset")
        return True

    def set_new_password(self, password):
        self.set_pw_called += 1
        self.events.append("set_pw")
        if self._vault is not None:
            entry = self._vault.get(RESET_KEY)
            self.vault_at_set = dict(entry) if entry else None
        return True


class FakeVault:
    def __init__(self):
        self.sites = {}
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
        return "GenPw!23456789abcd"


class ResetSecrets:
    """Vault-backed secrets stand-in with the Phase-4 seams."""

    def __init__(self, cred, vault, *, gmail=EMAIL):
        self._cred = cred
        self._vault = vault
        self.gmail_address = gmail
        self.store_calls = []

    def resolve(self, key, *, allow_global=True):
        return self._cred

    def can_persist_reset(self):
        return self._vault is not None

    def store_reset_password(self, site_key, email, password, *, source="reset"):
        self.store_calls.append((site_key, email, password, source))
        self._vault.set(site_key, email, password, source=source, verified=False)
        self._vault.save()


class ResetAssist:
    def __init__(self, link):
        self._link = link
        self.calls = []

    def fetch_claimable_reset_link(self, *, since_epoch, site_domain):
        self.calls.append((since_epoch, site_domain))
        return self._link


class ResetBrowser:
    def __init__(self):
        self.page = object()
        self.goto_calls = []

    def goto(self, url):
        self.goto_calls.append(url)


def _reset_cred(resettable=True, email=EMAIL):
    return SimpleNamespace(email=email, password="oldpw", site_key=RESET_KEY,
                           source="env", shared=False, resettable=resettable)


def _reset_resolver(store, *, filler, vault, secrets, assist, probe=CLEAR_PROBE,
                    allow_password_reset=True):
    settings = _settings(allow_password_reset=allow_password_reset)
    guard = AuthGuard(store, settings)
    return AuthResolver(
        secrets, store, vault=vault, email_assist=assist, guard=guard,
        settings=settings,
        filler_factory=lambda b: filler, probe_factory=lambda b: probe,
    )


def _run_reset(res, browser=None):
    return res.resolve(browser or ResetBrowser(), None, ADAPTER, "login", HOST,
                       since_epoch=50.0, now=1000.0)


def test_wrong_password_resets_then_recovers_and_verifies(store):
    vault = FakeVault()
    cred = _reset_cred()
    secrets = ResetSecrets(cred, vault)
    filler = ResetFiller([WRONG_PASSWORD_CONFIRMED, SUCCESS], vault=vault)
    assist = ResetAssist("https://accounts.acme.com/password_reset?t=1")
    res = _reset_resolver(store, filler=filler, vault=vault, secrets=secrets, assist=assist)

    assert _run_reset(res) == "recovered"
    # the reset drove: request -> set new pw -> re-login (2 logins total)
    assert filler.reset_requested == 1
    assert filler.set_pw_called == 1
    assert filler.login_called == 2
    # the vault entry is now the per-site key, promoted to verified=True
    entry = vault.get(RESET_KEY)
    assert entry["source"] == "reset" and entry["verified"] is True
    assert entry["password"] == "GenPw!23456789abcd"  # the code-generated pw
    # ledger + atomic claim consumed exactly one reset
    assert store.count_auth_attempts(ACCT, "reset") == 1
    assert store.claim_account(ACCT) is False  # already claimed by the reset


def test_write_ahead_entry_is_unverified_before_set_new_password(store):
    vault = FakeVault()
    cred = _reset_cred()
    secrets = ResetSecrets(cred, vault)
    filler = ResetFiller([WRONG_PASSWORD_CONFIRMED, SUCCESS], vault=vault)
    assist = ResetAssist("https://accounts.acme.com/password_reset?t=1")
    res = _reset_resolver(store, filler=filler, vault=vault, secrets=secrets, assist=assist)

    assert _run_reset(res) == "recovered"
    # At the moment set_new_password ran, the vault ALREADY held the new password
    # as verified=False (write-ahead BEFORE typing) — red-team #4.
    assert filler.vault_at_set is not None
    assert filler.vault_at_set["verified"] is False
    assert filler.vault_at_set["password"] == "GenPw!23456789abcd"


def test_reset_no_link_parks_and_entry_stays_unverified(store):
    vault = FakeVault()
    cred = _reset_cred()
    secrets = ResetSecrets(cred, vault)
    filler = ResetFiller([WRONG_PASSWORD_CONFIRMED], vault=vault)
    assist = ResetAssist(None)  # Gmail yields no claimable reset link
    browser = ResetBrowser()
    res = _reset_resolver(store, filler=filler, vault=vault, secrets=secrets, assist=assist)

    assert _run_reset(res, browser) == "stuck"
    # we requested the reset but, with no link, never typed a new password / navigated
    assert filler.reset_requested == 1
    assert filler.set_pw_called == 0
    assert browser.goto_calls == []
    # the write-ahead password is safely parked in the vault, still UNVERIFIED
    entry = vault.get(RESET_KEY)
    assert entry is not None and entry["verified"] is False
    assert store.count_auth_attempts(ACCT, "reset") == 1  # slot consumed, no re-fire


def test_ambiguous_bad_credentials_parks_and_never_resets(store):
    vault = FakeVault()
    cred = _reset_cred()
    secrets = ResetSecrets(cred, vault)
    filler = ResetFiller([BAD_CREDENTIALS], vault=vault)
    assist = ResetAssist("https://accounts.acme.com/password_reset?t=1")
    res = _reset_resolver(store, filler=filler, vault=vault, secrets=secrets, assist=assist)

    assert _run_reset(res) == "stuck"
    # the ambiguous bucket must NEVER drive a reset
    assert filler.reset_requested == 0
    assert filler.set_pw_called == 0
    assert secrets.store_calls == []
    assert vault.get(RESET_KEY) is None
    assert store.count_auth_attempts(ACCT, "reset") == 0
    assert store.claim_account(ACCT) is True  # the account was never claimed


def test_allow_password_reset_false_parks_without_any_reset(store):
    # The master kill-switch `auth.allow_password_reset: false` must PARK a
    # confirmed wrong password (fail CLOSED) — never generate/store a new password,
    # request a reset, claim the account, or consume the once-per-site reset slot.
    vault = FakeVault()
    cred = _reset_cred()
    secrets = ResetSecrets(cred, vault)
    filler = ResetFiller([WRONG_PASSWORD_CONFIRMED], vault=vault)
    assist = ResetAssist("https://accounts.acme.com/password_reset?t=1")
    res = _reset_resolver(store, filler=filler, vault=vault, secrets=secrets,
                          assist=assist, allow_password_reset=False)

    assert _run_reset(res) == "stuck"
    assert secrets.store_calls == []        # nothing written to the vault
    assert vault.get(RESET_KEY) is None
    assert filler.reset_requested == 0      # the reset form was never driven
    assert filler.set_pw_called == 0
    assert store.count_auth_attempts(ACCT, "reset") == 0  # slot untouched
    assert store.claim_account(ACCT) is True              # account never claimed


def test_reset_cap_parks_with_no_second_reset(store):
    # a reset is already on record for this account -> may_reset() is False
    store.record_auth_attempt(ACCT, "reset", cred_fpr="prior", now=1.0)
    vault = FakeVault()
    cred = _reset_cred()
    secrets = ResetSecrets(cred, vault)
    filler = ResetFiller([WRONG_PASSWORD_CONFIRMED], vault=vault)
    assist = ResetAssist("https://accounts.acme.com/password_reset?t=1")
    res = _reset_resolver(store, filler=filler, vault=vault, secrets=secrets, assist=assist)

    assert _run_reset(res) == "stuck"
    # no second reset: nothing was generated, stored, requested, or typed
    assert secrets.store_calls == []
    assert filler.reset_requested == 0
    assert filler.set_pw_called == 0
    assert store.count_auth_attempts(ACCT, "reset") == 1


def test_reset_lost_claim_parks_without_writing_vault(store):
    # A peer already claimed this account's single reset -> we park BEFORE writing
    # the vault, so a losing peer can never clobber the winner's new password.
    store.claim_account(ACCT, owner="peer", now=1.0)
    vault = FakeVault()
    cred = _reset_cred()
    secrets = ResetSecrets(cred, vault)
    filler = ResetFiller([WRONG_PASSWORD_CONFIRMED], vault=vault)
    assist = ResetAssist("https://accounts.acme.com/password_reset?t=1")
    res = _reset_resolver(store, filler=filler, vault=vault, secrets=secrets, assist=assist)

    assert _run_reset(res) == "stuck"
    assert secrets.store_calls == []        # never wrote the vault
    assert vault.get(RESET_KEY) is None
    assert filler.reset_requested == 0


def test_reset_degrades_to_park_when_vault_cannot_persist(store):
    # No vault to write-ahead into -> can_persist_reset() False -> park (never a
    # plaintext side-store), before anything is generated or typed.
    cred = _reset_cred()
    secrets = ResetSecrets(cred, vault=None)  # can_persist_reset -> False
    filler = ResetFiller([WRONG_PASSWORD_CONFIRMED])
    assist = ResetAssist("https://accounts.acme.com/password_reset?t=1")
    res = _reset_resolver(store, filler=filler, vault=None, secrets=secrets, assist=assist)

    assert _run_reset(res) == "stuck"
    assert secrets.store_calls == []
    assert filler.reset_requested == 0
    assert store.count_auth_attempts(ACCT, "reset") == 0


def test_reset_parks_when_login_email_not_in_readable_mailbox(store):
    # The login email does not match the Gmail inbox we can read -> we could never
    # fetch the reset link AND we'd lock the account, so we must park (no reset).
    vault = FakeVault()
    cred = _reset_cred(email="someone@work-corp.com")
    secrets = ResetSecrets(cred, vault, gmail="u@acme.com")
    filler = ResetFiller([WRONG_PASSWORD_CONFIRMED], vault=vault)
    assist = ResetAssist("https://accounts.acme.com/password_reset?t=1")
    res = _reset_resolver(store, filler=filler, vault=vault, secrets=secrets, assist=assist)

    assert _run_reset(res) == "stuck"
    assert secrets.store_calls == []
    assert filler.reset_requested == 0
    assert store.count_auth_attempts(ACCT, "reset") == 0
