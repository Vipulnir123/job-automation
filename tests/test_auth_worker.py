"""Worker-level Stage 4b wiring: the kill-switch halts the loop without mutation,
and the auth resolver is built only when auth is enabled."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src import fsm
from src.jobstore import JobStore
from src.worker import Worker


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "jobs.db"))
    yield s
    s.close()


def _settings(tmp_path, *, enabled=True):
    return SimpleNamespace(
        browser={},
        auth={
            "enabled": enabled,
            "auto_login_hosts": [],
            "login_submits_max": 2,
            "kill_switch_file": str(tmp_path / "KILL"),
        },
    )


class FakeApplicator:
    def __init__(self):
        self.calls = []

    def apply(self, browser, url, *, dry_run=False, gate=None, detect_walls=False,
              email_assist=None, auth_resolver=None):
        self.calls.append(url)
        return True


def _worker(store, settings, app):
    return Worker(store, settings=settings, secrets={}, email_assist=SimpleNamespace(),
                  applicator=app, browser_factory=lambda: SimpleNamespace(close=lambda: None),
                  gate_factory=lambda jid: SimpleNamespace(job_id=jid))


def test_auth_resolver_built_when_enabled(store, tmp_path):
    w = _worker(store, _settings(tmp_path, enabled=True), FakeApplicator())
    assert w.auth_resolver is not None


def test_auth_resolver_absent_when_disabled(store, tmp_path):
    w = _worker(store, _settings(tmp_path, enabled=False), FakeApplicator())
    assert w.auth_resolver is None


def test_auth_resolver_gets_open_vault_from_secrets(store, tmp_path):
    """The worker must thread the SAME open vault (exposed by VaultBackedSecrets.vault)
    into the AuthResolver, so a confirmed reset/create can mark_verified. With vault
    left None, the write-ahead entry stays unverified and later jobs on that site park."""
    sentinel_vault = SimpleNamespace(name="open-vault")
    secrets = SimpleNamespace(vault=sentinel_vault)
    w = Worker(store, settings=_settings(tmp_path, enabled=True), secrets=secrets,
               email_assist=SimpleNamespace(), applicator=FakeApplicator(),
               browser_factory=lambda: SimpleNamespace(close=lambda: None),
               gate_factory=lambda jid: SimpleNamespace(job_id=jid))
    assert w.auth_resolver is not None
    assert w.auth_resolver.vault is sentinel_vault


def test_auth_resolver_vault_none_when_secrets_has_no_vault(store, tmp_path):
    """No vault open (plain env secrets) -> AuthResolver.vault is None (degrade-to-park)."""
    w = _worker(store, _settings(tmp_path, enabled=True), FakeApplicator())
    assert w.auth_resolver is not None
    assert w.auth_resolver.vault is None


def test_kill_switch_halts_run_once_without_claiming(store, tmp_path):
    store.add_job("https://acme.com/apply", "acme:1", now=1000.0)
    (tmp_path / "KILL").write_text("stop")
    app = FakeApplicator()
    w = _worker(store, _settings(tmp_path, enabled=True), app)
    assert w.run_once() is False            # halted, nothing processed
    assert app.calls == []                  # applicator never invoked
    assert store.list_jobs()[0].status == fsm.QUEUED   # job untouched (not claimed)


def test_run_once_proceeds_when_kill_switch_absent(store, tmp_path):
    store.add_job("https://acme.com/apply", "acme:1", now=1000.0)
    app = FakeApplicator()
    w = _worker(store, _settings(tmp_path, enabled=True), app)
    assert w.run_once() is True
    assert app.calls == ["https://acme.com/apply"]
