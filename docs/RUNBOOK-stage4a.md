# Runbook — Stage 4a (encrypted vault + auto-login)

Stage 4a lets the bot **sign in by itself** using passwords you store in a local **encrypted vault**.
Important boundary (unchanged): **Claude never sees or types your password** — only deterministic adapter
*code* does, and it reads from the vault. You type the vault's master passphrase yourself; Claude never
sees that either.

Not in 4a (coming in 4b, after you've watched auto-login behave): auto account-creation and
forgot-password.

## 1. Create the vault (one time)
```bash
cd ~/job-automation
.venv/bin/python run.py vault init     # prompts for a master passphrase (no echo)
```
The vault is `vault.enc` (encrypted, `chmod 600`, gitignored). **Keep the passphrase safe — it cannot be
recovered.** Lose it and you just re-create the vault.

## 2. Store a site's credentials
```bash
.venv/bin/python run.py vault set LINKEDIN --email you@example.com
# prompts for the password (no echo); nothing is printed back
.venv/bin/python run.py vault set NAUKRI --email you@example.com
```
The **site key** is the adapter's prefix in UPPERCASE: `LINKEDIN`, `NAUKRI`, `WORKDAY`, `ORACLE`, `INDEED`.
Use your personal email (you@example.com), never the work account.

Other commands:
```bash
.venv/bin/python run.py vault list     # shows site + email + date — NEVER passwords
.venv/bin/python run.py vault rm NAUKRI
.venv/bin/python run.py vault gen WORKDAY --email you@example.com   # store a generated strong password
```

## 3. Run the worker with the vault
```bash
JOBBOT_DB=./jobs.db .venv/bin/python -m src.worker_run      # prompts: "Vault master passphrase:"
```
- If `vault.enc` exists, the worker asks for the passphrase once at startup and auto-logs-in from it.
- A **wrong passphrase → clean fallback** to env/.env credentials (the worker keeps running).
- Pass `--no-vault` to ignore the vault for a run.
- Which sites the bot signs into unattended is still governed per-adapter (`auto_login`); the rest hand the
  login to you on the phone, exactly as before.

## Security notes
- Encryption: scrypt-derived key + HMAC-SHA256 keystream, **encrypt-then-MAC** (any tampering or a wrong
  passphrase fails closed). Stdlib only — no third-party crypto dependency.
- The vault file never contains your password or email in plaintext (verified by a test).
- Passwords never appear in logs, screenshots, the dashboard, ntfy, saved application records, or anything
  sent to Claude. The passphrase is read with `getpass` (no echo, not in your shell history).
- Honest limit: if your **machine/user account is compromised** while the worker is running, the decrypted
  secrets are in that process's memory — same exposure as any password manager. Keep WARP/VPN OFF for the
  browser's internet egress (home residential IP) as always.
