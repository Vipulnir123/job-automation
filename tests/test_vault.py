"""Tests for src/vault.py and src/vault_secrets.py (Stage 4a)."""
from __future__ import annotations

import os
import stat

import pytest

from src.vault import (
    Vault,
    VaultError,
    decrypt,
    encrypt,
    generate_password,
)
from src.vault_secrets import VaultBackedSecrets


# -- crypto -----------------------------------------------------------------
def test_encrypt_decrypt_roundtrip():
    pt = b'{"sites": {"X": {"password": "p"}}}'
    assert decrypt(encrypt(pt, "pw"), "pw") == pt


def test_wrong_passphrase_rejected():
    blob = encrypt(b"secret", "right")
    with pytest.raises(VaultError):
        decrypt(blob, "wrong")


@pytest.mark.parametrize("pos", [8, 20, 40, -1])  # salt, nonce, ciphertext, tag regions
def test_tamper_detected(pos):
    blob = bytearray(encrypt(b"the quick brown fox jumps", "pw"))
    blob[pos] ^= 0x01
    with pytest.raises(VaultError):
        decrypt(bytes(blob), "pw")


def test_truncated_or_nonvault_rejected():
    with pytest.raises(VaultError):
        decrypt(b"too short", "pw")
    with pytest.raises(VaultError):
        decrypt(b"NOTMAGIC" + os.urandom(80), "pw")


def test_ciphertext_differs_each_time():
    # random salt+nonce -> same plaintext encrypts to different bytes
    a = encrypt(b"same", "pw")
    b = encrypt(b"same", "pw")
    assert a != b


# -- password generation ----------------------------------------------------
def test_generate_password_strength():
    pw = generate_password(20)
    assert len(pw) == 20
    assert any(c.islower() for c in pw)
    assert any(c.isupper() for c in pw)
    assert any(c.isdigit() for c in pw)
    assert any(not c.isalnum() for c in pw)


def test_generate_password_minimum_length():
    assert len(generate_password(4)) >= 12  # floor enforced


def test_generated_passwords_unique():
    assert len({generate_password(20) for _ in range(50)}) == 50


# -- vault file lifecycle ---------------------------------------------------
def test_create_set_open_get(tmp_path):
    p = tmp_path / "v.enc"
    v = Vault.create(str(p), "master")
    v.set("LINKEDIN", "me@example.com", "s3cret!", source="manual")
    v.save()

    reopened = Vault.open(str(p), "master")
    assert reopened.credentials("linkedin") == ("me@example.com", "s3cret!")  # case-insensitive
    assert reopened.credentials("unknown") is None


def test_file_is_0600_and_has_no_plaintext(tmp_path):
    p = tmp_path / "v.enc"
    v = Vault.create(str(p), "master")
    v.set("NAUKRI", "u@example.com", "TopSecretPw", source="manual")
    v.save()
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    raw = p.read_bytes()
    assert b"TopSecretPw" not in raw
    assert b"u@example.com" not in raw


def test_empty_passphrase_refused(tmp_path):
    with pytest.raises(VaultError):
        Vault.create(str(tmp_path / "v.enc"), "")


def test_open_missing_vault(tmp_path):
    with pytest.raises(VaultError):
        Vault.open(str(tmp_path / "nope.enc"), "pw")


def test_remove_and_sites(tmp_path):
    v = Vault.create(str(tmp_path / "v.enc"), "m")
    v.set("A", "a@x.com", "p1", source="manual")
    v.set("B", "b@x.com", "p2", source="generated")
    assert v.sites() == ["A", "B"]
    assert v.remove("a") is True
    assert v.remove("a") is False
    assert v.sites() == ["B"]


def test_mark_verified_flips_flag_and_persists(tmp_path):
    path = str(tmp_path / "v.enc")
    v = Vault.create(path, "m")
    # a write-ahead reset entry starts unverified
    v.set("ACME", "u@acme.com", "newpw123AB!", source="reset", verified=False)
    v.save()
    assert v.get("ACME")["verified"] is False
    assert v.mark_verified("acme") is True              # case-insensitive key
    assert v.get("ACME")["verified"] is True
    # durable across a reopen
    reopened = Vault.open(path, "m")
    assert reopened.get("ACME")["verified"] is True


def test_mark_verified_missing_site_returns_false(tmp_path):
    v = Vault.create(str(tmp_path / "v.enc"), "m")
    assert v.mark_verified("NOPE") is False


def test_describe_never_exposes_passwords(tmp_path):
    v = Vault.create(str(tmp_path / "v.enc"), "m")
    v.set("WORKDAY", "w@x.com", "hunter2secret", source="manual")
    rows = v.describe()
    assert rows == [{"site": "WORKDAY", "email": "w@x.com", "source": "manual",
                     "created": rows[0]["created"]}]
    assert "hunter2secret" not in str(rows)


def test_set_requires_all_fields(tmp_path):
    v = Vault.create(str(tmp_path / "v.enc"), "m")
    with pytest.raises(VaultError):
        v.set("X", "", "pw", source="manual")
    with pytest.raises(VaultError):
        v.set("X", "e@x.com", "", source="manual")


def test_incomplete_entry_yields_no_credentials(tmp_path):
    v = Vault.create(str(tmp_path / "v.enc"), "m")
    v._data["sites"]["BROKEN"] = {"email": "e@x.com"}  # no password
    assert v.credentials("BROKEN") is None


# -- VaultBackedSecrets -----------------------------------------------------
class FakeBase:
    gmail_address = "g@example.com"
    anthropic_api_key = "key"

    def __init__(self):
        self.calls = []

    def credentials_for(self, prefix):
        self.calls.append(prefix)
        if prefix == "ENVONLY":
            return ("env@x.com", "envpw")
        raise RuntimeError("missing in env")


class FakeVault:
    def __init__(self, mapping=None, raises=False):
        self._m = mapping or {}
        self._raises = raises

    def credentials(self, site):
        if self._raises:
            raise RuntimeError("vault boom")
        return self._m.get(site.upper())


def test_vault_hit_wins_over_env():
    base = FakeBase()
    vs = VaultBackedSecrets(base, FakeVault({"LINKEDIN": ("v@x.com", "vpw")}))
    assert vs.credentials_for("LINKEDIN") == ("v@x.com", "vpw")
    assert base.calls == []  # env never consulted


def test_vault_miss_falls_back_to_env():
    base = FakeBase()
    vs = VaultBackedSecrets(base, FakeVault({}))
    assert vs.credentials_for("ENVONLY") == ("env@x.com", "envpw")


def test_env_error_propagates_when_both_absent():
    vs = VaultBackedSecrets(FakeBase(), FakeVault({}))
    with pytest.raises(RuntimeError):
        vs.credentials_for("NOWHERE")


def test_vault_exception_falls_back_to_env():
    base = FakeBase()
    vs = VaultBackedSecrets(base, FakeVault(raises=True))
    assert vs.credentials_for("ENVONLY") == ("env@x.com", "envpw")


def test_passthrough_attributes():
    vs = VaultBackedSecrets(FakeBase(), None)
    assert vs.gmail_address == "g@example.com"
    assert vs.anthropic_api_key == "key"


def test_no_vault_uses_env_directly():
    base = FakeBase()
    vs = VaultBackedSecrets(base, None)
    assert vs.credentials_for("ENVONLY") == ("env@x.com", "envpw")


# -- worker_run._maybe_open_vault clean-fallback ----------------------------
from src import worker_run                                   # noqa: E402
from src.vault_secrets import VaultBackedSecrets as _VBS     # noqa: E402

SENTINEL = object()  # stand-in for the real Secrets object


def test_maybe_open_vault_no_file_returns_same(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBBOT_VAULT", str(tmp_path / "absent.enc"))
    assert worker_run._maybe_open_vault(SENTINEL, use_vault=True) is SENTINEL


def test_maybe_open_vault_disabled_flag_returns_same(tmp_path, monkeypatch):
    p = tmp_path / "v.enc"
    Vault.create(str(p), "master")
    monkeypatch.setenv("JOBBOT_VAULT", str(p))
    assert worker_run._maybe_open_vault(SENTINEL, use_vault=False) is SENTINEL


def test_maybe_open_vault_eof_falls_back(tmp_path, monkeypatch):
    p = tmp_path / "v.enc"
    Vault.create(str(p), "master")
    monkeypatch.setenv("JOBBOT_VAULT", str(p))

    def boom(_prompt=""):
        raise EOFError  # non-interactive / stdin at EOF (service mode)

    monkeypatch.setattr("getpass.getpass", boom)
    assert worker_run._maybe_open_vault(SENTINEL, use_vault=True) is SENTINEL


def test_maybe_open_vault_wrong_passphrase_falls_back(tmp_path, monkeypatch):
    p = tmp_path / "v.enc"
    Vault.create(str(p), "right")
    monkeypatch.setenv("JOBBOT_VAULT", str(p))
    monkeypatch.setattr("getpass.getpass", lambda _p="": "wrong")
    assert worker_run._maybe_open_vault(SENTINEL, use_vault=True) is SENTINEL


def test_maybe_open_vault_correct_passphrase_wraps(tmp_path, monkeypatch):
    p = tmp_path / "v.enc"
    v = Vault.create(str(p), "master")
    v.set("LINKEDIN", "me@x.com", "pw", source="manual")
    v.save()
    monkeypatch.setenv("JOBBOT_VAULT", str(p))
    monkeypatch.setattr("getpass.getpass", lambda _p="": "master")
    wrapped = worker_run._maybe_open_vault(SENTINEL, use_vault=True)
    assert isinstance(wrapped, _VBS)
    assert wrapped.credentials_for("LINKEDIN") == ("me@x.com", "pw")
