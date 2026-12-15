"""Secrets provider that prefers the encrypted vault, falling back to env (.env).

Drop-in for config.Secrets: it exposes the SAME `credentials_for(prefix)` seam the
adapters already use, so no adapter changes. When a vault is open and holds a
site, its stored credentials win; otherwise we fall through to the environment
(the existing behaviour), which raises a clear error if unset.

The LLM/brain never constructs or reads this — only the worker/CLI (code) does.
"""
from __future__ import annotations

from typing import Any, Optional


class VaultBackedSecrets:
    def __init__(self, base: Any, vault: Optional[Any] = None):
        self._base = base
        self._vault = vault

    # passthrough, non-credential attributes --------------------------------
    @property
    def gmail_address(self) -> str:
        return getattr(self._base, "gmail_address", "")

    @property
    def anthropic_api_key(self) -> str:
        return getattr(self._base, "anthropic_api_key", "")

    @property
    def vault(self) -> Optional[Any]:
        """The open Vault (or None). Lets the worker thread the SAME open vault
        into AuthResolver so a confirmed reset/create can flip the write-ahead
        entry to verified=True (vault.mark_verified) — otherwise the entry stays
        unverified and, with reset capped once/site, later jobs on that site park."""
        return self._vault

    # internal: a vault hit for a key, honoring the verified flag ------------
    def _vault_creds(self, site_key: str) -> Optional[tuple[str, str]]:
        """(email, password) from the vault for a key, or None.

        A hiccup falls back (never crashes). An entry explicitly flagged
        ``verified=False`` (a freshly-set password not yet confirmed good) is
        NOT treated as known-good, so callers won't try to log in with it.
        """
        if self._vault is None:
            return None
        try:
            creds = self._vault.credentials(site_key)
        except Exception:  # noqa: BLE001 — a vault hiccup must fall back, not crash
            return None
        if not creds:
            return None
        if not self._entry_verified(site_key):
            return None
        return creds

    def _entry_verified(self, site_key: str) -> bool:
        """Best-effort read of the raw entry's ``verified`` flag.

        Only an explicit ``verified=False`` is rejected. Vaults that don't expose
        ``get()`` or entries without the flag are treated as verified, preserving
        existing behaviour.
        """
        get = getattr(self._vault, "get", None)
        if not callable(get):
            return True
        try:
            entry = get(site_key)
        except Exception:  # noqa: BLE001
            return True
        if isinstance(entry, dict) and entry.get("verified", True) is False:
            return False
        return True

    # the one seam the adapters use -----------------------------------------
    def credentials_for(self, site_env_prefix: str) -> tuple[str, str]:
        creds = self._vault_creds(site_env_prefix)
        if creds:
            return creds
        # No (good) vault entry: fall back to the environment (raises if unset).
        return self._base.credentials_for(site_env_prefix)

    # Stage 4b auth seam ----------------------------------------------------
    def resolve(self, site_key: str, *, allow_global: bool = True):
        """Resolve a Credential: vault (if open & verified) -> per-site env -> global.

        The caller walks ``credentials.candidate_keys`` and asks resolve() per key
        most-specific first; this handles one key's vault->env->global ladder.
        """
        from .credentials import Credential  # lazy: keep this module import-light

        creds = self._vault_creds(site_key)
        if creds:
            email, password = creds
            return Credential(
                email=email, password=password, site_key=site_key,
                source="vault", shared=False, resettable=True,
            )
        return self._base.resolve(site_key, allow_global=allow_global)

    def can_persist_reset(self) -> bool:
        """True only when an open vault is present to write-ahead a reset into.

        No vault -> reset/create must degrade to a human park (NEVER a plaintext
        side-store).
        """
        return self._vault is not None

    def store_reset_password(
        self, site_key: str, email: str, password: str, *, source: str = "reset"
    ) -> None:
        """Write-ahead a reset/created password into the vault, keyed per-site.

        Called by the auth layer BEFORE typing the new password on the site, so a
        crash mid-reset can't lose it. Requires an open vault.
        """
        if self._vault is None:
            raise RuntimeError(
                "no open vault: cannot persist a reset password (degrade to park)"
            )
        # Write-ahead the new password as UNVERIFIED: it has not yet been typed
        # and confirmed good on the site. _entry_verified() withholds it from
        # resolve()/credentials_for() until a confirmed successful login flips
        # the entry to verified=True, so a crash/requeue mid-reset cannot make
        # the worker log in behind an unconfirmed password (red-team #4).
        self._vault.set(site_key, email, password, source=source, verified=False)
        self._vault.save()
