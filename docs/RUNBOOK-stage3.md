# Runbook — Stage 3 (Gmail: auto-open verification links + read 2FA codes)

Stage 3 makes the email-related walls self-clearing where it safely can:
- **"Verify your email" wall** → the bot reads the single-use verification **link** from Gmail and
  opens it **in the same shared Chrome** (never raw-fetched). You then finish the final step on your phone.
- **2FA / OTP wall** → the bot reads the **code** from Gmail and shows it on the wall card, so you don't
  switch apps.

Everything here is **best-effort and opt-in**: with no Gmail set up, the bot behaves exactly as Stage 2
(you handle the email yourself). Read-only Gmail scope — the bot can never send or delete mail.

## 1. One-time Gmail API setup
1. Google Cloud Console → create a project → **enable the Gmail API**.
2. **APIs & Services → Credentials → Create credentials → OAuth client ID → Desktop app.**
   Download the JSON and save it as `~/job-automation/credentials.json`.
3. On the OAuth consent screen, add **you@example.com** as a test user (or set the app to
   **In production** so the token doesn't expire every 7 days).
4. First run opens a browser once to authorize **read-only** access; the token is cached in `token.json`.
   Use the personal account **you@example.com** — never the work account.

Verify it's picked up:
```bash
cd ~/job-automation && .venv/bin/python run.py check   # should NOT say "OTP auto-read disabled"
```

## 2. REQUIRED to enable link/code auto-assist: the sender allowlist
The shared Chrome is logged in, so the bot will **never** open an arbitrary verification link. Auto-open
is **off until you list the ATS/job domains you trust** in `config/settings.yaml`:
```yaml
gmail:
  verify_senders:
    - greenhouse.io
    - myworkday.com
    - naukri.com
```
- **Empty list ⇒ assist disabled** — every email wall falls to you (you open your own email). This is the
  safe default.
- With a list, a link is auto-opened **only when both** its Gmail sender **and** its URL host match an
  entry, it arrived **during the run**, and it hasn't already been claimed. Anything else → handed to you.

## 3. How it behaves during a run
- The bot stamps the time it starts a job and only looks at mail **newer than that**, so stale codes /
  old links are ignored.
- A verification **link** is **claimed by its Gmail message-id in the shared SQLite db** before it's
  opened, so the two Claude sessions sharing your mailbox never open the same single-use link twice.
- If Gmail has nothing yet, or anything goes wrong, the job simply **falls back to the normal human
  wall** — you open the email yourself from the live browser. Nothing wedges.

## Security / privacy
- Scope is **gmail.readonly**. No email body, subject, or sender is ever sent to ntfy or written to logs.
- A 2FA code is shown only on your **local LAN dashboard** wall card (it's a one-time code, not PII).
- Verification links are opened **in the browser**, never fetched by code, so single-use tokens are
  consumed by the real session exactly as the site expects.
