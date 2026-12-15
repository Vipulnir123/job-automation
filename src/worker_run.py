"""Entrypoint for the always-on application worker (service mode).

    JOBBOT_DB=./jobs.db .venv/bin/python -m src.worker_run [--owner W] [--submit] [--once]

By default runs in DRY-RUN: it fills the form and parks the job at 'ready' (filled,
NOT sent) after your phone approval. Pass --submit to actually send. Expects a Chrome
started via scripts/start_chrome.sh and browser.attach_cdp: true in settings.yaml.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys

from . import config
from .jobstore import JobStore
from .worker import Worker


def _maybe_open_vault(secrets, *, use_vault: bool):
    """Wrap secrets with the vault when it exists so adapters auto-login from it.
    Prompts for the master passphrase via getpass (never in argv/logs); the AI
    never sees it. Returns the (possibly wrapped) secrets."""
    vault_path = os.environ.get("JOBBOT_VAULT", str(config.ROOT / "vault.enc"))
    if not use_vault or not os.path.exists(vault_path):
        return secrets
    from .vault import Vault, VaultError
    from .vault_secrets import VaultBackedSecrets
    try:
        passphrase = getpass.getpass("Vault master passphrase: ")
        vault = Vault.open(vault_path, passphrase)
    except VaultError as exc:
        print(f"! Vault not opened ({exc}). Falling back to env credentials.")
        return secrets
    except (EOFError, OSError, KeyboardInterrupt):
        # No TTY / stdin at EOF (service mode) or Ctrl-C at the prompt: degrade
        # cleanly to env credentials instead of crashing the worker at startup.
        print("! No passphrase entered (non-interactive?). Falling back to env credentials.")
        return secrets
    print(f"[worker] vault open ({len(vault.sites())} site(s) stored)")
    return VaultBackedSecrets(secrets, vault)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run the job-application worker.")
    ap.add_argument("--owner", default=os.environ.get("JOBBOT_OWNER", "worker-1"))
    ap.add_argument("--db", default=os.environ.get("JOBBOT_DB", "./jobs.db"))
    ap.add_argument("--submit", action="store_true",
                    help="actually submit after approval (default: dry-run, parks at 'ready')")
    ap.add_argument("--once", action="store_true", help="process one job then exit")
    ap.add_argument("--no-vault", action="store_true",
                    help="skip the credential vault even if vault.enc exists")
    args = ap.parse_args(argv)

    settings, secrets = config.load()
    if not settings.browser.get("attach_cdp"):
        print("⚠  browser.attach_cdp is false in config/settings.yaml.\n"
              "   Service mode expects: run scripts/start_chrome.sh, then set attach_cdp: true.")

    secrets = _maybe_open_vault(secrets, use_vault=not args.no_vault)

    store = JobStore(args.db)
    dash = os.environ.get("JOBBOT_DASHBOARD_URL")  # for PII-free push deep-links
    worker = Worker(store, settings, secrets, owner=args.owner,
                    dry_run=not args.submit, dashboard_url=dash)
    ntfy = os.environ.get("JOBBOT_NTFY_TOPIC")
    print(f"[worker] owner={args.owner} db={args.db} dry_run={not args.submit} "
          f"push={'on' if ntfy else 'off'}")
    worker.recover()
    try:
        if args.once:
            print("processed a job" if worker.run_once() else "queue empty")
        else:
            worker.run_forever()
    except KeyboardInterrupt:
        print("\n[worker] stopped")
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
