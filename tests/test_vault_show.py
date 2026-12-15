"""Tests for `run.py vault show SITE` (Stage 4b phase 6 operator surface).

`vault show` is the ONE command that reveals a stored password — to the local
terminal only, behind the master-passphrase gate. The AI never runs it. These
tests mock getpass AND the vault so they never touch a real vault.enc, never
prompt, and never hit the network.
"""
from __future__ import annotations

import argparse
import pathlib
import sys
from unittest import mock

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import run  # noqa: E402
from src import vault as vault_mod  # noqa: E402


def _args(action="show", site="LINKEDIN"):
    return argparse.Namespace(action=action, site=site, email=None, length=20)


def _fake_vault(creds):
    v = mock.Mock()
    v.credentials.return_value = creds
    return v


def test_vault_show_prints_password_once_behind_passphrase_gate(capsys):
    """Passphrase is read via getpass; the password is printed exactly once."""
    password = "Zx9!t-corrrect-horse"
    fake = _fake_vault(("me@example.com", password))
    with mock.patch.object(run.getpass, "getpass", return_value="master-pw") as gp, \
            mock.patch.object(vault_mod.Vault, "open", return_value=fake) as vopen:
        rc = run.cmd_vault(_args())
    assert rc == 0
    # passphrase gate actually fired, and the vault was opened with what getpass gave
    gp.assert_called_once()
    vopen.assert_called_once()
    assert vopen.call_args.args[-1] == "master-pw"
    out = capsys.readouterr().out
    # shown ONCE, with the email, and never re-echoed
    assert out.count(password) == 1
    assert "me@example.com" in out
    assert "LINKEDIN" in out


def test_vault_show_requires_a_site(capsys):
    """`show` with no site errors BEFORE prompting or opening the vault."""
    with mock.patch.object(run.getpass, "getpass") as gp, \
            mock.patch.object(vault_mod.Vault, "open") as vopen:
        rc = run.cmd_vault(_args(site=None))
    assert rc == 1
    gp.assert_not_called()          # no passphrase prompt
    vopen.assert_not_called()       # vault never opened
    assert "needs a site key" in capsys.readouterr().out


def test_vault_show_missing_entry_reveals_nothing(capsys):
    """No stored entry -> a clear message, non-zero exit, and NO password line."""
    fake = _fake_vault(None)
    with mock.patch.object(run.getpass, "getpass", return_value="master-pw"), \
            mock.patch.object(vault_mod.Vault, "open", return_value=fake):
        rc = run.cmd_vault(_args(site="NAUKRI"))
    assert rc == 1
    out = capsys.readouterr().out
    assert "no stored credentials" in out.lower()
    assert "shown once" not in out


def test_vault_show_wrong_passphrase_fails_closed(capsys):
    """A VaultError (wrong passphrase / tampering) is reported, not a traceback."""
    with mock.patch.object(run.getpass, "getpass", return_value="bad-pw"), \
            mock.patch.object(vault_mod.Vault, "open",
                              side_effect=vault_mod.VaultError("wrong passphrase")):
        rc = run.cmd_vault(_args())
    assert rc == 1
    assert "wrong passphrase" in capsys.readouterr().out
