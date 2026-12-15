"""Tests for the auth safety-rail guard (src/auth_guard.py): caps, credential
fingerprint idempotency, per-host rate-limit, account lockout, and the global
kill-switch. No browser, no secrets, no network."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.auth_guard import AuthGuard, KillSwitchActive, account_key, cred_fpr
from src.jobstore import JobStore


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "jobs.db"))
    yield s
    s.close()


def _settings(tmp_path, **auth):
    cfg = {
        "login_submits_max": 2,
        "min_seconds_between_logins": 30,
        "lockout_cooldown_h": 24,
        "kill_switch_file": str(tmp_path / "KILL"),
    }
    cfg.update(auth)
    return SimpleNamespace(auth=cfg)


def _guard(store, tmp_path, **auth):
    return AuthGuard(store, _settings(tmp_path, **auth))


# -- account_key / cred_fpr ------------------------------------------------
def test_account_key_normalizes_email_and_host():
    assert account_key("A@B.com", "https://jobs.acme.co.uk/x") == "a@b.com@acme.co.uk"
    # www. is stripped and the host lower-cased (eTLD+1)
    assert account_key("x@y.com", "WWW.Acme.COM") == "x@y.com@acme.com"


def test_cred_fpr_is_deterministic_one_way_and_short():
    f = cred_fpr("hunter2")
    assert f == cred_fpr("hunter2")          # deterministic
    assert f != cred_fpr("hunter3")          # different password -> different fpr
    assert len(f) == 16 and "hunter2" not in f  # short hex, never the plaintext


# -- login cap -------------------------------------------------------------
def test_login_cap_blocks_after_distinct_attempts(store, tmp_path):
    g = _guard(store, tmp_path, login_submits_max=2)
    acct = account_key("u@acme.com", "acme.com")
    assert g.may_attempt_login(acct, now=100.0) is True
    g.record_login(acct, cred_fpr("pw1"), now=100.0)
    assert g.may_attempt_login(acct, now=101.0) is True
    g.record_login(acct, cred_fpr("pw2"), now=101.0)
    # two distinct credentials tried -> cap reached
    assert g.may_attempt_login(acct, now=102.0) is False


def test_record_login_is_idempotent_by_fingerprint(store, tmp_path):
    g = _guard(store, tmp_path, login_submits_max=5)
    acct = account_key("u@acme.com", "acme.com")
    assert g.record_login(acct, cred_fpr("pw1"), now=1.0) is True   # new row
    assert g.record_login(acct, cred_fpr("pw1"), now=2.0) is False  # same cred -> ignored
    assert store.count_auth_attempts(acct, "login") == 1            # not double-counted


# -- reset / create caps ---------------------------------------------------
def test_reset_and_create_are_once_per_account(store, tmp_path):
    g = _guard(store, tmp_path)
    acct = account_key("u@acme.com", "acme.com")
    assert g.may_reset(acct) is True and g.may_create(acct) is True
    g.record_reset(acct, now=1.0)
    g.record_create(acct, now=1.0)
    assert g.may_reset(acct) is False
    assert g.may_create(acct) is False


# -- rate limit ------------------------------------------------------------
def test_rate_limit_enforces_min_seconds(store, tmp_path):
    g = _guard(store, tmp_path, min_seconds_between_logins=30)
    assert g.rate_limit("acme.com", now=1000.0) is True   # first login allowed
    assert g.rate_limit("acme.com", now=1005.0) is False  # too soon
    assert g.rate_limit("acme.com", now=1031.0) is True   # window elapsed


# -- lockout cooldown ------------------------------------------------------
def test_lockout_blocks_until_cooldown_elapses(store, tmp_path):
    g = _guard(store, tmp_path)
    acct = account_key("u@acme.com", "acme.com")
    g.note_lockout(acct, hours=1, now=1000.0)
    assert g.may_attempt_login(acct, now=1000.0) is False       # locked out now
    assert g.may_reset(acct, now=1000.0) is False
    assert g.may_attempt_login(acct, now=1000.0 + 3601) is True  # cooldown past


# -- kill-switch -----------------------------------------------------------
def test_ensure_live_raises_on_kill_file(store, tmp_path):
    kill = tmp_path / "KILL"
    g = _guard(store, tmp_path)
    g.ensure_live()            # no file yet -> fine
    kill.write_text("stop")
    with pytest.raises(KillSwitchActive):
        g.ensure_live()


def test_ensure_live_raises_on_env_var(store, tmp_path, monkeypatch):
    g = _guard(store, tmp_path)
    monkeypatch.setenv("JOB_AUTOMATION_KILL", "1")
    with pytest.raises(KillSwitchActive):
        g.ensure_live()
