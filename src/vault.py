"""Encrypted local secret vault (Stage 4a).

Holds per-site login credentials so deterministic adapter code can sign in. The
AI/LLM NEVER calls into this module — only the adapters (code) and the `run.py
vault` CLI do. Passwords are encrypted at rest and decrypted only in-process.

Crypto (stdlib only, per the Stage-4 decision):
  * Key derivation: hashlib.scrypt(passphrase, salt) -> 64 bytes, split into an
    encryption key and a MAC key.
  * Confidentiality: an HMAC-SHA256 counter-mode keystream XORed with the
    plaintext (the stdlib has no block cipher, so we build a PRF stream).
  * Integrity/authenticity: ENCRYPT-THEN-MAC — HMAC-SHA256 over
    magic||salt||nonce||ciphertext. Decryption verifies the tag in constant time
    BEFORE touching the ciphertext, so a wrong passphrase or any tampering fails
    closed. (A wrong passphrase derives wrong keys -> wrong tag -> rejected; we
    cannot and do not distinguish "wrong passphrase" from "corrupted file".)

The file layout is: MAGIC(8) || salt(16) || nonce(16) || ciphertext(n) || tag(32).
Written 0o600, atomically (temp + os.replace).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets as _secrets
import string
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

MAGIC = b"JBVAULT1"
_SCRYPT = dict(n=2 ** 15, r=8, p=1, maxmem=128 * 1024 * 1024, dklen=64)
_SALT_LEN = 16
_NONCE_LEN = 16
_TAG_LEN = 32


class VaultError(Exception):
    """Vault could not be opened (wrong passphrase or corrupted/tampered file)."""


# -- low-level crypto -------------------------------------------------------
def _derive(passphrase: str, salt: bytes) -> tuple[bytes, bytes]:
    full = hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, **_SCRYPT)
    return full[:32], full[32:]  # (enc_key, mac_key)


def _keystream(enc_key: bytes, nonce: bytes, nbytes: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < nbytes:
        out += hmac.new(enc_key, nonce + counter.to_bytes(8, "big"),
                        hashlib.sha256).digest()
        counter += 1
    return bytes(out[:nbytes])


def _xor(data: bytes, stream: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(data, stream))


def encrypt(plaintext: bytes, passphrase: str) -> bytes:
    salt = os.urandom(_SALT_LEN)
    nonce = os.urandom(_NONCE_LEN)
    enc_key, mac_key = _derive(passphrase, salt)
    ciphertext = _xor(plaintext, _keystream(enc_key, nonce, len(plaintext)))
    tag = hmac.new(mac_key, MAGIC + salt + nonce + ciphertext, hashlib.sha256).digest()
    return MAGIC + salt + nonce + ciphertext + tag


def decrypt(blob: bytes, passphrase: str) -> bytes:
    head = len(MAGIC) + _SALT_LEN + _NONCE_LEN
    if len(blob) < head + _TAG_LEN or blob[:len(MAGIC)] != MAGIC:
        raise VaultError("not a vault file (bad header)")
    salt = blob[len(MAGIC):len(MAGIC) + _SALT_LEN]
    nonce = blob[len(MAGIC) + _SALT_LEN:head]
    ciphertext = blob[head:-_TAG_LEN]
    tag = blob[-_TAG_LEN:]
    enc_key, mac_key = _derive(passphrase, salt)
    expected = hmac.new(mac_key, MAGIC + salt + nonce + ciphertext,
                        hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):   # constant-time; verify BEFORE decrypt
        raise VaultError("wrong passphrase or corrupted vault")
    return _xor(ciphertext, _keystream(enc_key, nonce, len(ciphertext)))


# -- password generation ----------------------------------------------------
def generate_password(length: int = 20) -> str:
    """A strong random password (letters + digits + a safe symbol set). Code-made,
    never AI-made; the caller stores it in the vault."""
    if length < 12:
        length = 12
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*-_=+"
    # ensure at least one of each class for sites with composition rules
    while True:
        pw = "".join(_secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw)
                and any(c.isdigit() for c in pw)
                and any(c in "!@#$%^&*-_=+" for c in pw)):
            return pw


# -- the vault --------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Vault:
    """An opened, in-memory vault. Call save() to persist changes."""

    def __init__(self, path: str | os.PathLike, data: dict[str, Any], passphrase: str):
        self.path = Path(path)
        self._data = data
        self._passphrase = passphrase

    # construction ----------------------------------------------------------
    @classmethod
    def create(cls, path: str | os.PathLike, passphrase: str) -> "Vault":
        """A fresh empty vault (saved to disk immediately)."""
        if not passphrase:
            raise VaultError("empty passphrase not allowed")
        v = cls(path, {"version": 1, "sites": {}}, passphrase)
        v.save()
        return v

    @classmethod
    def open(cls, path: str | os.PathLike, passphrase: str) -> "Vault":
        p = Path(path)
        if not p.exists():
            raise VaultError(f"no vault at {p} — run `vault init` first")
        plaintext = decrypt(p.read_bytes(), passphrase)
        try:
            data = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise VaultError("vault decrypted but content is unreadable") from exc
        if not isinstance(data, dict) or "sites" not in data:
            raise VaultError("vault content has an unexpected shape")
        return cls(path, data, passphrase)

    # persistence -----------------------------------------------------------
    def save(self) -> None:
        plaintext = json.dumps(self._data, ensure_ascii=False).encode("utf-8")
        blob = encrypt(plaintext, self._passphrase)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        # Create the temp fresh and exclusively, never following a symlink, so the
        # 0o600 mode is guaranteed on a new regular file (no TOCTOU / stale reuse).
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp, flags, 0o600)
        try:
            os.write(fd, blob)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)
        # fsync the directory so the rename itself survives a crash.
        try:
            dirfd = os.open(self.path.parent, os.O_DIRECTORY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except OSError:
            pass
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # entries ---------------------------------------------------------------
    def get(self, site: str) -> Optional[dict[str, Any]]:
        return self._data.get("sites", {}).get(site.upper())

    def credentials(self, site: str) -> Optional[tuple[str, str]]:
        """(email, password) for a site key, or None if absent/incomplete."""
        entry = self.get(site)
        if not entry:
            return None
        email = entry.get("email", "")
        password = entry.get("password", "")
        if not email or not password:
            return None
        return email, password

    def set(
        self,
        site: str,
        email: str,
        password: str,
        *,
        source: str = "manual",
        verified: bool = True,
    ) -> None:
        if not site or not email or not password:
            raise VaultError("site, email and password are all required")
        self._data.setdefault("sites", {})[site.upper()] = {
            "email": email,
            "password": password,
            "source": source,
            "created": _now_iso(),
            "verified": verified,
        }

    def mark_verified(self, site: str) -> bool:
        """Flip a stored entry's ``verified`` flag to True and persist.

        A reset/create write-ahead stores the new password as ``verified=False``
        so VaultBackedSecrets withholds it until a login with it is confirmed
        good. The auth layer calls this ONLY after that confirmed-success login,
        promoting the entry to usable. No-op (returns False) if the site is absent.
        """
        entry = self._data.get("sites", {}).get(site.upper())
        if not entry:
            return False
        entry["verified"] = True
        self.save()
        return True

    def remove(self, site: str) -> bool:
        return self._data.get("sites", {}).pop(site.upper(), None) is not None

    def sites(self) -> list[str]:
        """Site keys only — never the passwords."""
        return sorted(self._data.get("sites", {}).keys())

    def describe(self) -> list[dict[str, str]]:
        """Non-secret listing: site, email, source, created. NO passwords."""
        out = []
        for site in self.sites():
            e = self._data["sites"][site]
            out.append({
                "site": site,
                "email": e.get("email", ""),
                "source": e.get("source", ""),
                "created": e.get("created", ""),
            })
        return out
