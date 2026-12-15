# Runbook — Stage 4b (auto-login, password-reset & account-create)

Stage 4b lets the bot get **through a sign-in wall by itself**: it tries to log in, and — under the
locked full-auto policy — can also reset a wrong password or create a missing account, all without a
phone tap. This runbook is how you operate and supervise it.

**The boundary that never bends:** Claude / the LLM **never sees, types, or generates a password** —
only deterministic code does (it reads the vault / `.env` and types via the browser's `type_secret`).
Passwords never reach prompts, logs, screenshots, saved records, ntfy, the dashboard, or `jobs.db`.
You type the vault passphrase yourself; Claude never sees that either.

Prereq: Stage 4a (the encrypted vault) — see `docs/RUNBOOK-stage4a.md` for `vault init` / `vault set`.

## 1. How auto-login works
At a login/account wall the worker runs a deterministic, **login-first** flow:
1. **Guards first** — official-site allowlist, kill-switch off, under the attempt caps — else it parks.
2. **Resolve credentials** — per-site `.env` (`LINKEDIN_EMAIL`/`_PASSWORD`, …) → else the global
   `EMAIL_for_ALL` / `PASSWORD_for_ALL` pair → else the vault. None resolves → park.
3. **Pre-check** — a CAPTCHA or SSO-only page parks immediately (the bot never solves a CAPTCHA and
   never automates Google SSO).
4. **Try login** (code types email + password). A conservative SUCCESS gate (password field gone AND
   URL left login AND no error AND a non-navigating logged-in probe) must pass before anything else.

Caps: login ≤ 2 tries/site, reset once/site, create once/site — **persisted** in the `auth_attempts`
ledger so a crash or requeue can't re-fire them.

## 2. How password reset works (FULLY AUTO — no phone tap)
On an **explicit, unambiguous "wrong password"** signal only:
1. Generate a strong new password **in code** and **write-ahead** it into the vault as `verified=false`
   *before* it is typed anywhere (a crash mid-reset can't lose it, and an unconfirmed password is held
   back from future logins until a real success flips it to verified).
2. Request forgot-password, open the Gmail reset link (only when **both** the sender and the URL host
   match `auth.reset_senders`, and the link is newer than `auth.reset_link_freshness_min`), set the new
   password, and retry login.

Key safety rule: reset fires **only** on the explicit signal. The ambiguous/transient `BAD_CREDENTIALS`
bucket (and anything 2FA/CAPTCHA/SSO) **parks for you — it never triggers a reset.** The shared global
pair can drive a reset, but the reset always writes a **per-site** vault password, never the shared one,
so resetting one site can't lock the shared identity out of every other site.

## 3. How account creation works
`auth.allow_account_creation: true` AND the host is in `auth.create_allowlist` (empty = off on every
site). Creation is once/site and atomic-claimed. A **required** "I agree to Terms/Privacy" checkbox is
auto-ticked to complete the flow and **logged** to the answers file; optional/marketing opt-in boxes are
**never** ticked. Then the bot verifies the email (Gmail) and logs in.

## 4. Reveal a stored password — `run.py vault show SITE`
When you need to see a password the bot generated (e.g. to sign in on your phone):
```bash
cd ~/job-automation
.venv/bin/python run.py vault show LINKEDIN     # prompts for the master passphrase (no echo)
```
It prints the site, email, and the password **once to this terminal only**. The password is never sent
to ntfy, the dashboard, `jobs.db`, saved records, or logs. The AI never runs this — you do. Related:
`vault list` (site + email + date, **never** passwords), `vault set`, `vault gen`, `vault rm`.

## 5. The kill-switch — `~/Desktop/jobs/KILL`
To halt **all** auth mutation immediately (no login, no reset, no create; in-flight jobs park untouched):
```bash
mkdir -p ~/Desktop/jobs && touch ~/Desktop/jobs/KILL     # engage
rm ~/Desktop/jobs/KILL                                    # release
```
Equivalent env switch: `JOB_AUTOMATION_KILL=1`. The guard checks this before **every** mutation. The
path is configurable via `auth.kill_switch_file` in `config/settings.yaml`.

## 6. Flip full-auto reset/create to a phone tap (no code change)
The FSM already has a `NEEDS_AUTH_CONFIRM` state and the dashboard already renders its **Approve /
Decline** card (host + email + action shown; never a secret). Full-auto today auto-approves this gate by
policy. To require a tap instead, change policy in `config/settings.yaml`:
- To stop resets entirely: `auth.allow_password_reset: false` (the wall then parks for you).
- To stop account creation: `auth.allow_account_creation: false`, or remove the host from
  `auth.create_allowlist`.
When the gate is set to require a human, each reset/create parks as `NEEDS_AUTH_CONFIRM`; you then tap
**Approve** (→ the bot proceeds and re-probes) or **Decline** (→ the job is skipped) on the dashboard.

## 7. Settings reference (`config/settings.yaml` → `auth:`)
| key | meaning |
| --- | --- |
| `enabled` | master on/off for auto-auth |
| `auto_login_hosts` | extra non-ATS hosts the resolver may auto-login on (known adapters always may) |
| `login_submits_max` | distinct credentials tried per account (login-first) |
| `min_seconds_between_logins` | per-host rate limit |
| `lockout_cooldown_h` | hold-off after a lockout signal |
| `max_attempts` | overall auth-action budget per account |
| `kill_switch_file` | kill-switch path (default `~/Desktop/jobs/KILL`) |
| `allow_password_reset` | enable forgot-password → reset flow |
| `allow_account_creation` | enable account creation (still gated per-site below) |
| `create_allowlist` | hosts creation is allowed on (empty = off everywhere) |
| `reset_senders` | senders a reset email may come from (empty = no reset email trusted) |
| `reset_link_freshness_min` | ignore reset links older than this many minutes |

## Security notes
- Reset/create trigger on explicit signals only; everything ambiguous parks to you.
- Write-ahead vault persist + a cross-process vault lock prevent a concurrent save from dropping a
  just-written reset password (= lockout).
- The vault passphrase is read with `getpass` at worker start. If no vault is open, reset/create
  **degrade to a human park** — never a plaintext side-store.
- **The job-application SUBMIT still requires your phone approval.** Auth is automatic; submitting an
  application to a company is not. That gate is untouched.
