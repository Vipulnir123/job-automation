"""Stage 4b Phase 1 — credential model, site-key derivation, resolve ladder.

No Gmail, no browser, no network — pure deterministic code. A real password value
('super-secret-pw') is used only to prove the string forms REDACT it.
"""
from __future__ import annotations

import pytest

from src import credentials as C
from src.config import GLOBAL_EMAIL_ENV, GLOBAL_PASSWORD_ENV, Secrets
from src.credentials import Credential
from src.vault_secrets import VaultBackedSecrets


# -- redacting repr/str ------------------------------------------------------
def test_credential_repr_and_str_redact_password():
    cred = Credential(
        email="me@x.com", password="super-secret-pw", site_key="ACME_COM",
        source="env", shared=False, resettable=True,
    )
    for text in (repr(cred), str(cred), f"{cred}", "{}".format(cred)):
        assert "super-secret-pw" not in text
        assert "***" in text
        assert "me@x.com" in text          # email is not a secret
        assert "ACME_COM" in text


def test_credential_password_still_accessible_to_code():
    # Code (not the LLM) must still be able to read it to type it.
    cred = Credential("me@x.com", "pw123", "K", "env")
    assert cred.password == "pw123"
    assert cred.shared is False and cred.resettable is True  # defaults


# -- site_key_for / candidate_keys ------------------------------------------
class _Adapter:
    def __init__(self, env_prefix="", company_key=None):
        self.env_prefix = env_prefix
        if company_key is not None:
            self.company_key = lambda: company_key


def test_site_key_from_domain_no_adapter():
    assert C.site_key_for("https://jobs.acme.com/careers/123") == "ACME_COM"
    assert C.site_key_for("https://acme.io") == "ACME_IO"
    assert C.site_key_for("http://careers.Big-Corp.COM/apply") == "BIG_CORP_COM"


def test_site_key_multi_label_suffix():
    assert C.site_key_for("https://jobs.acme.co.uk") == "ACME_CO_UK"
    assert C.site_key_for("https://acme.com.au/x") == "ACME_COM_AU"


def test_site_key_greenhouse_documented_limitation():
    # greenhouse.io is a known multi-label suffix: the company sits in the path,
    # so the fallback key is coarser (the subdomain). Documented in credentials.py.
    assert C.site_key_for("https://boards.greenhouse.io/acme") == "BOARDS_GREENHOUSE_IO"


def test_site_key_prefers_adapter_env_prefix():
    assert C.site_key_for("https://linkedin.com/jobs", _Adapter("LINKEDIN")) == "LINKEDIN"


def test_site_key_company_suffix_from_hook():
    a = _Adapter("WORKDAY", company_key="acme")
    assert C.site_key_for("https://acme.myworkdayjobs.com/x", a) == "WORKDAY_ACME"


def test_site_key_company_suffix_from_env(monkeypatch):
    monkeypatch.setenv("ORACLE_COMPANY", "globex")
    a = _Adapter("ORACLE")
    assert C.site_key_for("https://globex.oraclecloud.com", a) == "ORACLE_GLOBEX"


def test_candidate_keys_ordered_and_deduped(monkeypatch):
    monkeypatch.setenv("WORKDAY_COMPANY", "acme")
    a = _Adapter("WORKDAY")
    keys = C.candidate_keys("https://acme.myworkdayjobs.com/en-US/x", a)
    assert keys == ["WORKDAY_ACME", "WORKDAY", "MYWORKDAYJOBS_COM"]


def test_candidate_keys_no_adapter_is_just_domain():
    assert C.candidate_keys("https://jobs.acme.com") == ["ACME_COM"]


def test_candidate_keys_dedup_when_prefix_equals_domain():
    # No company; adapter prefix present plus domain — both kept, order preserved.
    a = _Adapter("LINKEDIN")
    assert C.candidate_keys("https://linkedin.com/jobs", a) == ["LINKEDIN", "LINKEDIN_COM"]


def test_candidate_keys_bad_hook_does_not_crash(monkeypatch):
    class _Bad:
        env_prefix = "WORKDAY"
        def company_key(self):
            raise RuntimeError("boom")
    monkeypatch.delenv("WORKDAY_COMPANY", raising=False)
    assert C.candidate_keys("https://x.myworkdayjobs.com", _Bad()) == [
        "WORKDAY", "MYWORKDAYJOBS_COM"
    ]


# -- Secrets.resolve ladder (per-site -> global) ----------------------------
def _clear_globals(monkeypatch):
    monkeypatch.delenv(GLOBAL_EMAIL_ENV, raising=False)
    monkeypatch.delenv(GLOBAL_PASSWORD_ENV, raising=False)


def test_resolve_per_site_wins(monkeypatch):
    monkeypatch.setenv("ACME_COM_EMAIL", "site@x.com")
    monkeypatch.setenv("ACME_COM_PASSWORD", "sitepw")
    monkeypatch.setenv(GLOBAL_EMAIL_ENV, "all@x.com")
    monkeypatch.setenv(GLOBAL_PASSWORD_ENV, "allpw")
    cred = Secrets().resolve("ACME_COM")
    assert cred is not None
    assert cred.email == "site@x.com" and cred.password == "sitepw"
    assert cred.shared is False and cred.resettable is True
    assert cred.source == "env"


def test_resolve_falls_back_to_global(monkeypatch):
    monkeypatch.delenv("ACME_COM_EMAIL", raising=False)
    monkeypatch.delenv("ACME_COM_PASSWORD", raising=False)
    monkeypatch.setenv(GLOBAL_EMAIL_ENV, "all@x.com")
    monkeypatch.setenv(GLOBAL_PASSWORD_ENV, "allpw")
    cred = Secrets().resolve("ACME_COM")
    assert cred is not None
    assert cred.email == "all@x.com" and cred.password == "allpw"
    assert cred.shared is True and cred.resettable is True
    assert cred.source == "global"
    # keyed per-site, so a reset writes a per-site password, not the shared pair
    assert cred.site_key == "ACME_COM"


def test_resolve_no_global_when_disallowed(monkeypatch):
    monkeypatch.delenv("ACME_COM_EMAIL", raising=False)
    monkeypatch.delenv("ACME_COM_PASSWORD", raising=False)
    monkeypatch.setenv(GLOBAL_EMAIL_ENV, "all@x.com")
    monkeypatch.setenv(GLOBAL_PASSWORD_ENV, "allpw")
    assert Secrets().resolve("ACME_COM", allow_global=False) is None


def test_resolve_none_when_nothing_set(monkeypatch):
    _clear_globals(monkeypatch)
    monkeypatch.delenv("NOPE_EMAIL", raising=False)
    monkeypatch.delenv("NOPE_PASSWORD", raising=False)
    assert Secrets().resolve("NOPE") is None


def test_global_credentials(monkeypatch):
    _clear_globals(monkeypatch)
    assert Secrets().global_credentials() is None
    monkeypatch.setenv(GLOBAL_EMAIL_ENV, "all@x.com")
    monkeypatch.setenv(GLOBAL_PASSWORD_ENV, "allpw")
    g = Secrets().global_credentials()
    assert g is not None and g.shared is True and g.resettable is True
    assert g.source == "global"


def test_partial_global_pair_is_none(monkeypatch):
    _clear_globals(monkeypatch)
    monkeypatch.setenv(GLOBAL_EMAIL_ENV, "all@x.com")  # password missing
    assert Secrets().global_credentials() is None


# -- credentials_for UNCHANGED: per-site only, NO global, still RAISES -------
def test_credentials_for_still_raises_when_unset(monkeypatch):
    monkeypatch.delenv("PUBLICSITE_EMAIL", raising=False)
    monkeypatch.delenv("PUBLICSITE_PASSWORD", raising=False)
    # A global pair is present but credentials_for must IGNORE it (login-only path).
    monkeypatch.setenv(GLOBAL_EMAIL_ENV, "all@x.com")
    monkeypatch.setenv(GLOBAL_PASSWORD_ENV, "allpw")
    with pytest.raises(RuntimeError):
        Secrets().credentials_for("PUBLICSITE")


def test_credentials_for_returns_per_site(monkeypatch):
    monkeypatch.setenv("LINKEDIN_EMAIL", "li@x.com")
    monkeypatch.setenv("LINKEDIN_PASSWORD", "lipw")
    assert Secrets().credentials_for("LINKEDIN") == ("li@x.com", "lipw")


# -- VaultBackedSecrets.resolve ladder: vault -> per-site -> global ----------
class _FakeBase:
    gmail_address = "g@example.com"
    anthropic_api_key = "key"

    def resolve(self, site_key, *, allow_global=True):
        if site_key == "ENVSITE":
            return Credential("env@x.com", "envpw", site_key, "env")
        if allow_global:
            return Credential("all@x.com", "allpw", site_key, "global",
                              shared=True, resettable=True)
        return None

    def credentials_for(self, prefix):
        if prefix == "ENVSITE":
            return ("env@x.com", "envpw")
        raise RuntimeError("missing")


class _FakeVault:
    """Minimal vault: credentials() + get() with an optional verified flag."""
    def __init__(self, entries=None):
        # entries: {KEY: {"email":..,"password":..,"verified":bool?}}
        self._e = {k.upper(): v for k, v in (entries or {}).items()}
        self.set_calls = []
        self.saved = 0

    def get(self, key):
        return self._e.get(key.upper())

    def credentials(self, key):
        e = self._e.get(key.upper())
        if not e or not e.get("email") or not e.get("password"):
            return None
        return (e["email"], e["password"])

    def set(self, key, email, password, *, source="manual", verified=True):
        self._e[key.upper()] = {"email": email, "password": password,
                                "source": source, "verified": verified}
        self.set_calls.append((key, email, password, source, verified))

    def save(self):
        self.saved += 1


def test_vbs_resolve_vault_wins():
    vault = _FakeVault({"ACME_COM": {"email": "v@x.com", "password": "vpw"}})
    vbs = VaultBackedSecrets(_FakeBase(), vault)
    cred = vbs.resolve("ACME_COM")
    assert cred.email == "v@x.com" and cred.password == "vpw"
    assert cred.source == "vault" and cred.shared is False


def test_vbs_resolve_falls_to_per_site_env():
    vbs = VaultBackedSecrets(_FakeBase(), _FakeVault({}))
    cred = vbs.resolve("ENVSITE")
    assert cred.source == "env" and cred.email == "env@x.com"


def test_vbs_resolve_falls_to_global():
    vbs = VaultBackedSecrets(_FakeBase(), _FakeVault({}))
    cred = vbs.resolve("OTHER")
    assert cred.source == "global" and cred.shared is True


def test_vbs_resolve_respects_allow_global_false():
    vbs = VaultBackedSecrets(_FakeBase(), _FakeVault({}))
    assert vbs.resolve("OTHER", allow_global=False) is None


def test_vbs_unverified_entry_not_known_good():
    # verified=False -> NOT returned by resolve or credentials_for; falls through.
    vault = _FakeVault({"ENVSITE": {"email": "v@x.com", "password": "vpw",
                                    "verified": False}})
    vbs = VaultBackedSecrets(_FakeBase(), vault)
    # resolve: skips the unverified vault entry, falls to env
    assert vbs.resolve("ENVSITE").source == "env"
    # credentials_for: same skip, falls to env
    assert vbs.credentials_for("ENVSITE") == ("env@x.com", "envpw")


def test_vbs_can_persist_reset():
    assert VaultBackedSecrets(_FakeBase(), _FakeVault({})).can_persist_reset() is True
    assert VaultBackedSecrets(_FakeBase(), None).can_persist_reset() is False


def test_vbs_store_reset_password_writes_ahead():
    vault = _FakeVault({})
    vbs = VaultBackedSecrets(_FakeBase(), vault)
    vbs.store_reset_password("ACME_COM", "me@x.com", "newpw", source="reset")
    # The write-ahead entry is stored UNVERIFIED (verified=False).
    assert vault.set_calls == [("ACME_COM", "me@x.com", "newpw", "reset", False)]
    assert vault.saved == 1
    # ...and resolve()/credentials_for() do NOT return it until it is confirmed.
    assert vbs.resolve("ACME_COM", allow_global=False) is None
    assert vault.get("ACME_COM").get("verified") is False


def test_vbs_store_reset_password_requires_vault():
    vbs = VaultBackedSecrets(_FakeBase(), None)
    with pytest.raises(RuntimeError):
        vbs.store_reset_password("ACME_COM", "me@x.com", "newpw")
