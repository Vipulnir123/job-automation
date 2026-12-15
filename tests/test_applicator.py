"""Tests for Applicator's submit-safety ordering (confirmed finding #12).

Uses a spy gate + spy adapter + stub brain so no real browser/Claude is involved.
Asserts the at-most-once contract at the code level: before_submit() is called
BEFORE adapter.submit(), and after_submit(False) fires (and the error re-raises)
when the submit itself throws.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.applicator import Applicator
from src.human_loop import ReviewResult
from src.models import FieldAnswer, FormField


class SpyGate:
    def __init__(self, calls):
        self.calls = calls

    def review(self, answers, *, threshold=0.75):
        return ReviewResult(approved=True, answers=answers)

    def wall(self, reason, prompt):
        return True

    def confirm_submit(self):
        return True

    def before_submit(self):
        self.calls.append("before_submit")

    def after_submit(self, ok):
        self.calls.append(f"after_submit:{ok}")


def _make_adapter(calls, submit_raises=False):
    class SpyAdapter:
        name = "spy"
        env_prefix = ""      # no login branch
        auto_login = True
        is_multi_step = False

        def __init__(self, cfg):
            pass

        def open_form(self, browser, url):
            pass

        def get_fields(self, browser):
            return [FormField("f1", "Full name", "text", "#f1")]

        def fill(self, browser, fields, answers, documents=None):
            return []

        def advance(self, browser):
            return False

        def submit(self, browser):
            if submit_raises:
                raise RuntimeError("submit exploded")
            calls.append("adapter.submit")

    return SpyAdapter


def _make_applicator(tmp_path, monkeypatch, calls, submit_raises=False):
    settings = SimpleNamespace(
        brain={"backend": "cli", "cli_model": "sonnet"},
        browser={},
        review={"confidence_threshold": 0.75, "always_ask_topics": []},
        output={"screenshots": False, "applications_dir": "apps"},
    )
    app = Applicator(settings, secrets={})
    # Keep the saved application record inside tmp (ROOT is used by _save_record).
    monkeypatch.setattr("src.applicator.ROOT", tmp_path)
    monkeypatch.setattr("src.applicator.pick_adapter",
                        lambda url: _make_adapter(calls, submit_raises))
    monkeypatch.setattr(app.brain, "answer_fields",
                        lambda fields, profile, ctx: [
                            FieldAnswer("f1", "Vipul", 0.9, False, label="Full name")])
    return app


def test_before_submit_precedes_the_click(tmp_path, monkeypatch):
    calls = []
    app = _make_applicator(tmp_path, monkeypatch, calls)
    ok = app.apply(object(), "https://jobs.lever.co/acme/x", gate=SpyGate(calls))
    assert ok is True
    assert calls == ["before_submit", "adapter.submit", "after_submit:True"]


def test_after_submit_false_on_exception_and_reraises(tmp_path, monkeypatch):
    calls = []
    app = _make_applicator(tmp_path, monkeypatch, calls, submit_raises=True)
    with pytest.raises(RuntimeError, match="submit exploded"):
        app.apply(object(), "https://jobs.lever.co/acme/x", gate=SpyGate(calls))
    # committed 'submitting' (before_submit), then marked failed (after_submit:False)
    assert calls == ["before_submit", "after_submit:False"]


def test_dry_run_never_submits(tmp_path, monkeypatch):
    calls = []
    app = _make_applicator(tmp_path, monkeypatch, calls)
    ok = app.apply(object(), "https://jobs.lever.co/acme/x", gate=SpyGate(calls),
                   dry_run=True)
    assert ok is True
    assert calls == []  # no before_submit, no adapter.submit in a dry run


# -- _clear_walls: PREFER a tuned adapter login on a login/account wall -------
# A known (non-generic) adapter whose login() is tuned (auto_login False +
# env_prefix) is tried FIRST, honeypot-safe; only a cred-missing / raising login
# falls through to the generic auth_resolver. Mocked — no real browser.

from src.wall_detector import WallResult  # noqa: E402


class _WallBrowser:
    def __init__(self):
        self.page = SimpleNamespace(url="https://acme.myworkdayjobs.com/apply")

    def screenshot(self, path):
        pass


class _WallGate:
    def __init__(self):
        self.walls = []
        self.skips = []

    def wall(self, reason, prompt, screenshot=None):
        self.walls.append((reason, prompt))
        return True

    def skip(self, reason, note=""):
        self.skips.append((reason, note))


class _TunedAdapter:
    name = "workday"
    env_prefix = "WORKDAY"
    auto_login = False

    def __init__(self, raises=False, calls=None):
        self._raises = raises
        self.calls = calls if calls is not None else []

    def login(self, browser, secrets):
        self.calls.append("login")
        if self._raises:
            raise RuntimeError("workday: set WORKDAY_EMAIL / WORKDAY_PASSWORD in .env")


class _ResolverSpy:
    def __init__(self, outcome="recovered", can_create=True):
        self.outcome = outcome
        self.calls = 0
        self._can_create = can_create

    def resolve(self, browser, gate, adapter, reason, host, *, since_epoch):
        self.calls += 1
        return self.outcome

    def can_create(self, host):
        return self._can_create


def _wall_applicator():
    app = Applicator.__new__(Applicator)          # skip Brain/Profile construction
    app.settings = SimpleNamespace(output={"screenshots": False})
    return app


def test_tuned_login_preferred_and_clears_wall(monkeypatch):
    # login wall -> tuned adapter.login runs -> re-probe clears. The generic
    # resolver is NEVER consulted and the human is never parked.
    seq = iter([WallResult("login", "sign in"), WallResult("clear", "")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    adapter = _TunedAdapter()
    resolver = _ResolverSpy()
    gate = _WallGate()
    ok = _wall_applicator()._clear_walls(
        _WallBrowser(), gate, adapter, secrets={}, auth_resolver=resolver,
        since_epoch=0.0)
    assert ok is True
    assert adapter.calls == ["login"]
    assert resolver.calls == 0       # tuned login handled it; resolver untouched
    assert gate.walls == []          # human never parked


def test_tuned_login_tried_once_then_falls_to_generic_if_wall_persists(monkeypatch):
    # login persists after the tuned login -> try the generic resolver next round.
    seq = iter([WallResult("login", "a"), WallResult("login", "b"),
                WallResult("clear", "")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    adapter = _TunedAdapter()
    resolver = _ResolverSpy(outcome="recovered")
    ok = _wall_applicator()._clear_walls(
        _WallBrowser(), _WallGate(), adapter, secrets={}, auth_resolver=resolver,
        since_epoch=0.0)
    assert ok is True
    assert adapter.calls == ["login"]   # tuned login attempted exactly once
    assert resolver.calls == 1          # then the generic resolver cleared it


def test_tuned_login_raise_falls_through_to_generic(monkeypatch):
    # A raising / cred-missing tuned login degrades to the generic resolver in the
    # SAME round (never crashes the job).
    seq = iter([WallResult("login", "a"), WallResult("clear", "")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    adapter = _TunedAdapter(raises=True)
    resolver = _ResolverSpy(outcome="recovered")
    gate = _WallGate()
    ok = _wall_applicator()._clear_walls(
        _WallBrowser(), gate, adapter, secrets={}, auth_resolver=resolver,
        since_epoch=0.0)
    assert ok is True
    assert adapter.calls == ["login"]   # attempted, raised
    assert resolver.calls == 1          # fell through to the generic resolver
    assert gate.walls == []


def test_login_wall_cleared_when_adapter_reports_logged_in(monkeypatch):
    # THE AMADEUS LOOP FIX: after the human signs in and taps Done, classify() can
    # still read 'login' from residual heuristics (a "Sign In" header link, a hidden
    # password node, a login-ish URL). If the adapter's non-navigating
    # auth_logged_in_probe confirms we're in the apply wizard, _clear_walls proceeds
    # instead of re-walling every round until max_rounds fails the job. Tuned login,
    # the resolver and the human gate are NEVER touched.
    seq = iter([WallResult("login", "sign in")])  # classify stubbornly says login
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))

    class _LoggedInAdapter(_TunedAdapter):
        def auth_logged_in_probe(self, browser):
            return True

    adapter = _LoggedInAdapter()
    resolver = _ResolverSpy()
    gate = _WallGate()
    ok = _wall_applicator()._clear_walls(
        _WallBrowser(), gate, adapter, secrets={}, auth_resolver=resolver,
        since_epoch=0.0)
    assert ok is True
    assert adapter.calls == []    # already in -> tuned login never ran
    assert resolver.calls == 0    # resolver never consulted
    assert gate.walls == []       # human never parked


def test_login_wall_not_overridden_when_adapter_reports_not_logged_in(monkeypatch):
    # The override must NOT fire when the adapter says we're NOT logged in (the
    # sign-in form is genuinely still up) — the normal tuned-login path runs.
    seq = iter([WallResult("login", "a"), WallResult("clear", "")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))

    class _NotInAdapter(_TunedAdapter):
        def auth_logged_in_probe(self, browser):
            return False

    adapter = _NotInAdapter()
    resolver = _ResolverSpy(outcome="recovered")
    ok = _wall_applicator()._clear_walls(
        _WallBrowser(), _WallGate(), adapter, secrets={}, auth_resolver=resolver,
        since_epoch=0.0)
    assert ok is True
    assert adapter.calls == ["login"]   # override skipped -> tuned login ran


def test_account_wall_auto_skipped_when_creation_impossible(monkeypatch):
    # An 'account' wall the resolver can't clear ('stuck'), on a host where creation
    # is impossible (can_create False) -> AUTO-SKIP: gate.skip() fires, the human is
    # NEVER parked (gate.wall untouched), and _clear_walls returns False so apply()
    # aborts. This keeps the single worker from blocking on a dead-end park.
    seq = iter([WallResult("account", "create an account")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    adapter = _TunedAdapter(raises=True)          # tuned login falls through
    resolver = _ResolverSpy(outcome="stuck", can_create=False)
    gate = _WallGate()
    ok = _wall_applicator()._clear_walls(
        _WallBrowser(), gate, adapter, secrets={}, auth_resolver=resolver,
        since_epoch=0.0)
    assert ok is False
    assert len(gate.skips) == 1 and gate.skips[0][0] == "account"
    assert gate.walls == []                        # human never parked


def test_account_wall_parks_when_creation_possible(monkeypatch):
    # Same 'stuck' account wall but creation IS possible here (can_create True) ->
    # do NOT auto-skip; fall through to the normal human park (gate.wall).
    seq = iter([WallResult("account", "create an account")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    adapter = _TunedAdapter(raises=True)
    resolver = _ResolverSpy(outcome="stuck", can_create=True)
    gate = _WallGate()
    ok = _wall_applicator()._clear_walls(
        _WallBrowser(), gate, adapter, secrets={}, auth_resolver=resolver,
        since_epoch=0.0)
    assert gate.skips == []                         # NOT auto-skipped
    assert len(gate.walls) == 1 and gate.walls[0][0] == "account"  # parked instead


def test_login_wall_never_auto_skipped(monkeypatch):
    # A 'login' wall is NEVER auto-skipped even when creation is impossible — a human
    # may still be able to sign in, so it parks.
    seq = iter([WallResult("login", "sign in")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    adapter = _TunedAdapter(raises=True)
    resolver = _ResolverSpy(outcome="stuck", can_create=False)
    gate = _WallGate()
    _wall_applicator()._clear_walls(
        _WallBrowser(), gate, adapter, secrets={}, auth_resolver=resolver,
        since_epoch=0.0)
    assert gate.skips == []
    assert len(gate.walls) == 1 and gate.walls[0][0] == "login"


def test_tuned_login_skipped_for_auto_login_adapter(monkeypatch):
    # An auto_login=True adapter is NOT a tuned-login candidate: the generic
    # resolver path is used directly (no adapter.login preference).
    seq = iter([WallResult("login", "a"), WallResult("clear", "")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    adapter = _TunedAdapter()
    adapter.auto_login = True
    resolver = _ResolverSpy(outcome="recovered")
    ok = _wall_applicator()._clear_walls(
        _WallBrowser(), _WallGate(), adapter, secrets={}, auth_resolver=resolver,
        since_epoch=0.0)
    assert ok is True
    assert adapter.calls == []          # tuned login never preferred
    assert resolver.calls == 1
