"""Load settings (config/settings.yaml) and secrets (.env).

Secrets are read from the environment only — they are never written to disk by
this tool and never sent to Claude. Passwords are typed into the browser by the
code (see src/browser.py), not passed through the AI.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

from .credentials import Credential

ROOT = Path(__file__).resolve().parent.parent

# Global shared-identity env vars (EXACT mixed case — os.environ is case-sensitive).
# One identity reused across sites when a site has no per-site creds. The auth path
# is the ONLY caller allowed to fall back to these (allow_global=True); every
# existing caller of credentials_for() stays per-site only.
GLOBAL_EMAIL_ENV = "EMAIL_for_ALL"
GLOBAL_PASSWORD_ENV = "PASSWORD_for_ALL"


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(
            f"Missing {path.name}. Copy the matching .example file and fill it in:\n"
            f"  cp {path.with_suffix('').name}.example.yaml {path.name}  (inside {path.parent})"
        )
    with path.open() as f:
        return yaml.safe_load(f) or {}


@dataclass
class Settings:
    raw: dict[str, Any]

    @property
    def brain(self) -> dict[str, Any]:
        return self.raw.get("brain", {})

    @property
    def review(self) -> dict[str, Any]:
        return self.raw.get("review", {})

    @property
    def browser(self) -> dict[str, Any]:
        return self.raw.get("browser", {})

    @property
    def output(self) -> dict[str, Any]:
        return self.raw.get("output", {})

    @property
    def gmail(self) -> dict[str, Any]:
        return self.raw.get("gmail", {})

    @property
    def auth(self) -> dict[str, Any]:
        """Stage 4b auto-auth settings (caps, allowlist, kill-switch). Empty when
        the block is absent, so auth simply stays off."""
        return self.raw.get("auth", {})


@dataclass
class Secrets:
    """Thin wrapper over environment variables. Nothing is logged."""

    anthropic_api_key: str = ""
    gmail_address: str = ""

    def credentials_for(self, site_env_prefix: str) -> tuple[str, str]:
        """Return (email, password) for a site, e.g. 'LINKEDIN'. Raises if unset.

        UNCHANGED behaviour for existing callers: per-site env only, NO global
        fallback (a public no-login site must not suddenly inherit EMAIL_for_ALL),
        and still RAISES when the pair is missing.
        """
        cred = self.resolve(site_env_prefix, allow_global=False)
        if cred is None:
            raise RuntimeError(
                f"Missing {site_env_prefix}_EMAIL / {site_env_prefix}_PASSWORD in .env"
            )
        return cred.email, cred.password

    def resolve(self, site_key: str, *, allow_global: bool = True) -> Credential | None:
        """Resolve a Credential for a site key, or None.

        Ladder: per-site ``{KEY}_EMAIL``/``{KEY}_PASSWORD`` (shared=False), then —
        only when ``allow_global`` — the global ``EMAIL_for_ALL``/``PASSWORD_for_ALL``
        pair (shared=True). Both are resettable; a reset writes a *per-site* vault
        password keyed by ``site_key``, never the shared pair, so resetting one
        site cannot lock the shared identity out of every other site.
        """
        if site_key:
            email = os.environ.get(f"{site_key}_EMAIL", "")
            password = os.environ.get(f"{site_key}_PASSWORD", "")
            if email and password:
                return Credential(
                    email=email, password=password, site_key=site_key,
                    source="env", shared=False, resettable=True,
                )
        if allow_global:
            glob = self.global_credentials()
            if glob is not None:
                return Credential(
                    email=glob.email, password=glob.password, site_key=site_key,
                    source="global", shared=True, resettable=True,
                )
        return None

    def global_credentials(self) -> Credential | None:
        """The shared ``EMAIL_for_ALL``/``PASSWORD_for_ALL`` pair, or None."""
        email = os.environ.get(GLOBAL_EMAIL_ENV, "")
        password = os.environ.get(GLOBAL_PASSWORD_ENV, "")
        if not email or not password:
            return None
        return Credential(
            email=email, password=password, site_key="",
            source="global", shared=True, resettable=True,
        )


def load() -> tuple[Settings, Secrets]:
    load_dotenv(ROOT / ".env")
    settings = Settings(_load_yaml(ROOT / "config" / "settings.yaml"))
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key or "..." in api_key or api_key in ("sk-ant-", "your-api-key"):
        # A blank/placeholder key (e.g. the one in .env.example) must NOT be left
        # in the environment: the `claude` CLI subprocess would inherit it, try to
        # authenticate with the bogus key, and fail instead of using the Max/Pro
        # login. Remove it entirely so the subscription login is used.
        os.environ.pop("ANTHROPIC_API_KEY", None)
        api_key = ""
    secrets = Secrets(
        anthropic_api_key=api_key,
        gmail_address=os.environ.get("GMAIL_ADDRESS", ""),
    )
    return settings, secrets
