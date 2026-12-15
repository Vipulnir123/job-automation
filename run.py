#!/usr/bin/env python3
"""Job application automation — CLI entry point.

Examples:
  python run.py apply "https://boards.greenhouse.io/acme/jobs/123"
  python run.py apply "https://jobs.lever.co/acme/abc" --dry-run
  python run.py apply "<url>" --context "Senior Backend role, Go + k8s"
  python run.py check        # verify setup (config, profile, API key)

Nothing is ever submitted without your explicit approval in the review gate and
a final 'submit' confirmation. Use --dry-run to fill without submitting.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys

from src import config
from src.applicator import Applicator
from src.browser import session

VAULT_PATH = os.environ.get("JOBBOT_VAULT", str(config.ROOT / "vault.enc"))


def cmd_apply(args) -> int:
    settings, secrets = config.load()
    if not secrets.anthropic_api_key:
        print("! ANTHROPIC_API_KEY not set. Add it to .env (or run `ant auth login`).")
    app = Applicator(settings, secrets)
    with session(settings.browser) as browser:
        ok = app.apply(
            browser, args.url, job_context=args.context or "", dry_run=args.dry_run
        )
        # The applicator promises the filled form stays open for review in the
        # dry-run, cancelled, and not-submitted cases too — so always pause for
        # Enter before the session context manager closes the browser.
        try:
            input("\nPress Enter to close the browser…")
        except EOFError:
            pass
    return 0 if ok else 1


def cmd_vault(args) -> int:
    """Manage the encrypted credential vault. The AI never runs this — you do.
    Passwords are read with getpass (no echo, not in argv/shell history) and are
    never printed back (except `gen`, which shows a freshly generated password
    once so you can record it, and `show SITE`, which reveals one stored password
    once to the local terminal after the passphrase gate)."""
    from src.vault import Vault, VaultError, generate_password

    if args.action in ("set", "gen", "rm", "show") and not args.site:
        print(f"! `vault {args.action}` needs a site key, e.g. `vault {args.action} LINKEDIN`")
        return 1

    try:
        if args.action == "init":
            if os.path.exists(VAULT_PATH):
                print(f"! Vault already exists at {VAULT_PATH}")
                return 1
            p1 = getpass.getpass("New master passphrase: ")
            p2 = getpass.getpass("Confirm passphrase: ")
            if p1 != p2:
                print("! Passphrases did not match.")
                return 1
            Vault.create(VAULT_PATH, p1)
            print(f"✓ Vault created at {VAULT_PATH} (keep your passphrase safe — it "
                  f"cannot be recovered).")
            return 0

        # every other action needs the vault open
        passphrase = getpass.getpass("Master passphrase: ")
        vault = Vault.open(VAULT_PATH, passphrase)

        if args.action == "list":
            rows = vault.describe()
            if not rows:
                print("(vault is empty)")
            for r in rows:
                print(f"  {r['site']:<12} {r['email']:<32} [{r['source']}] {r['created'][:10]}")
            return 0

        if args.action == "set":
            site = args.site
            email = args.email or input(f"Email/username for {site}: ").strip()
            pw1 = getpass.getpass(f"Password for {site}: ")
            if not pw1:
                print("! Empty password.")
                return 1
            vault.set(site, email, pw1, source="manual")
            vault.save()
            print(f"✓ Stored credentials for {site.upper()} (password not shown).")
            return 0

        if args.action == "gen":
            site = args.site
            email = args.email or input(f"Email/username for {site}: ").strip()
            pw = generate_password(args.length)
            vault.set(site, email, pw, source="generated")
            vault.save()
            print(f"✓ Stored a generated password for {site.upper()}.")
            print(f"  Record it now (shown once): {pw}")
            return 0

        if args.action == "show":
            # Reveal ONE stored password to the LOCAL TERMINAL only. The AI never
            # runs this — you do, after typing the master passphrase (getpass).
            # The password is never written to ntfy/the dashboard/jobs.db/records/
            # logs; it is printed here once so you can copy it and move on.
            creds = vault.credentials(args.site)
            if creds is None:
                print(f"(no stored credentials for {args.site.upper()})")
                return 1
            email, password = creds
            print(f"  {args.site.upper():<12} {email}")
            print(f"  password (shown once): {password}")
            return 0

        if args.action == "rm":
            removed = vault.remove(args.site)
            vault.save()
            print("✓ Removed." if removed else "(nothing to remove)")
            return 0
    except VaultError as exc:
        print(f"! {exc}")
        return 1
    return 1


def cmd_check(_args) -> int:
    ok = True
    try:
        settings, secrets = config.load()
        print("✓ config/settings.yaml loaded")
    except Exception as exc:
        print(f"✗ config: {exc}")
        return 1
    try:
        from src.profile_store import Profile

        p = Profile.load()
        print(f"✓ profile loaded (email: {p.email or 'MISSING'})")
        if not p.resume_text:
            print("  · note: profile/resume.md not found — open answers will be thin")
    except Exception as exc:
        print(f"✗ profile: {exc}")
        ok = False
    # Which brain backend will actually be used?
    try:
        from src.brain import Brain

        b = Brain(
            backend=settings.brain.get("backend", "auto"),
            cli_model=settings.brain.get("cli_model", "sonnet"),
        )
        if b.backend == "api":
            print("✓ brain: Anthropic API (ANTHROPIC_API_KEY set)")
        else:
            print(f"✓ brain: `claude` CLI / subscription (model: {b.cli_model}) — no API key needed")
    except Exception as exc:
        print(f"✗ brain: no backend available — {exc}")
        ok = False
    print("✓ Gmail credentials.json present"
          if __import__("pathlib").Path("credentials.json").exists()
          else "· Gmail credentials.json not found (OTP auto-read disabled; manual OK)")
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Automate job applications with a human-approval gate.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    ap = sub.add_parser("apply", help="Apply to one job URL")
    ap.add_argument("url")
    ap.add_argument("--context", help="Extra context about the role for better answers")
    ap.add_argument("--dry-run", action="store_true",
                    help="Fill the form but do not submit")
    ap.set_defaults(func=cmd_apply)

    ck = sub.add_parser("check", help="Verify your setup")
    ck.set_defaults(func=cmd_check)

    vt = sub.add_parser("vault", help="Manage the encrypted credential vault")
    vt.add_argument("action", choices=["init", "set", "gen", "list", "rm", "show"])
    vt.add_argument("site", nargs="?", help="Site key, e.g. LINKEDIN (for set/gen/rm/show)")
    vt.add_argument("--email", help="Email/username (for set/gen)")
    vt.add_argument("--length", type=int, default=20, help="Generated password length")
    vt.set_defaults(func=cmd_vault)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
