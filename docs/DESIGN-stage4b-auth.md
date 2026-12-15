# Stage 4b — Auto-login, Password-reset & Account-create

**Status:** built (phases 0-6). See `docs/RUNBOOK-stage4b.md` to operate it.
**Visual:** `docs/stage4b-auth-flow.excalidraw`

## Goal
At a `login` / `account` wall, instead of only parking for the human, a deterministic
**code-only** auth layer:
1. **Tries login first** with stored creds (`.env` site-specific → else `EMAIL_for_ALL` / `PASSWORD_for_ALL`).
2. On a confirmed wrong password → **forgot-password → open the Gmail reset link → set a NEW
   generated password → retry**.
3. On a confirmed *no account* → **create one → verify email → log in**.
4. Hands to the human only for CAPTCHA, 2FA-not-in-email, SSO-only, declined approval, or stuck.

**Invariant that never bends:** the AI/LLM never sees, types, or generates a password — only code
does (reads `.env`/vault, types via Playwright). Passwords never reach logs, screenshots, the
dashboard, ntfy, saved records, prompts, or memory. Nothing is *submitted* to a company without the
user's phone approval.

## Decision flow (maps to the excalidraw)
```
login/account wall
  → GUARDS (official-site allowlist? kill-switch off? under attempt caps?)   — else PARK
  → resolve creds (site-specific → global EMAIL_for_ALL)                     — none → PARK
  → pre-check page (captcha / SSO-only?)                                     — yes → PARK
  → TRY LOGIN (code types email+pwd)                                         — ALWAYS login-first
  → outcome:
      SUCCESS   → continue: fill form → phone review → submit
      2FA/OTP   → read code from Gmail → type → recheck   (no code → PARK)
      WRONG PWD → [phone approve] → reset via Gmail link → new pwd (vault) → retry  (decline → PARK)
      NO ACCT   → [phone approve] → create → verify email → login            (decline → PARK)
      STUCK     → PARK
```

## Safety rails (baked in)
- login ≤ 2 tries/site, reset once/site, create once/site — **persisted** in a `auth_attempts`
  ledger so a crash/requeue cannot re-fire.
- `EMAIL_for_ALL` / `PASSWORD_for_ALL` (shared) is **login-only** — never drives a reset or create
  (resetting a reused password would lock the same account across every site). `resettable=False`.
- Conservative SUCCESS gate (no "submit behind a failed login"): success needs password-field-gone
  AND url-left-login AND no error AND re-probe ≠ login AND a **non-navigating** logged-in probe.
- WRITE-AHEAD vault persist: generate + save the new password **before** typing it on the site.
- Secret hygiene at every sink: `extract_fields` skips password/OTP inputs; login/account/2fa wall
  screenshots are DOM-blanked/suppressed; new password only in the encrypted vault (revealed once
  via `run.py vault show SITE`); `.env` stays read-only.
- Never automate Google SSO; never type into a captcha-guarded form; global kill-switch checked
  before every mutation.

## Red-team must-fixes (fold into the build, before relying on auto-auth)
1. **Vault multi-session safety** — two sessions share one `vault.enc`; `Vault.save()` is whole-blob
   last-writer-wins → a concurrent save can drop a just-written reset password = **lockout**. Add a
   cross-process lock (or re-open+merge) around open→mutate→save before trusting write-ahead.
2. **Never click a signup submit under "login-first"** — on a pure signup page the submit *is*
   account-create. Distinguish login vs create submit; account creation only after the phone gate.
3. **Don't call `adapter.logged_in()` in the success gate** — it navigates (linkedin/naukri) and is
   always-true for generic. Use a pure DOM/URL probe + a real per-adapter signal.
4. **One atomic claim for reset/create**, not sequential flag writes — crash between vault.save and
   the flag can fire a *second* reset. Mirror `claim_email`/`claim_account`.
5. **Vault passphrase in an always-on worker** — reset/create write-ahead needs an open vault. If it
   can't be held safely, reset/create **degrade to human park** (no plaintext side-store).
6. **Harden `extract_fields`** to skip `input[type=password]`/OTP (and verify real sinks — the
   screenshots, not the brain prompt, carry the value today).
7. **On max-rounds exhaustion, PARK** when the last reason was login/account — never fall through to
   fill/submit behind an unverified login.
8. **Reconcile with the existing `auto_login=False` human-park block** so auto-auth isn't skipped or
   double-handled; heartbeat the lease during the (ungated) reset-email poll so a peer can't steal it.

## New files / edits (summary)
New: `credentials.py`, `login_form.py`, `auth_flow.py` (AuthResolver), `auth_guard.py`,
`account_detect.py`, `tests/test_secret_leak.py`.
Edit: `form_filler.py` (leak fix), `applicator.py` (resolver branch + brain-CLEAR guard + screenshot
masking), `browser.py` (redacting screenshot + no-echo type_secret), `config.py`/`vault_secrets.py`
(global fallback + `can_persist_reset`), `vault.py` (`verified` flag + multi-session lock),
`fsm.py` (`NEEDS_AUTH_CONFIRM`), `gate.py` (`confirm_action`), `jobstore.py` (`auth_attempts` +
`claimed_accounts`), `adapters/base.py`+`generic.py`, `worker.py`, `email_assist.py`+`gmail_links.py`
(reset-link), `run.py` (`vault show`), `dashboard/app.py` (auth-confirm card), `config/settings.yaml`
(`auth:` block, create default OFF).

## Build phases
- **Phase 0 — security foundation + leak test** (no Gmail). Nothing is "done" until the sentinel
  secret-leak test passes.
- **Phase 1 — credential model** (no Gmail). Global fallback, keep 245 tests green.
- **Phase 2 — generic login filler** (no Gmail, pure/unit-testable).
- **Phase 3 — auto-login end-to-end** (no Gmail). Provable by a dry-run that logs in but never
  submits. **After this, auto-login works without Gmail.**
- **Phase 4 — forgot-password reset** (needs `credentials.json`). Degrades to human park until then.
- **Phase 5 — account creation** (needs Gmail; default allowlist empty/OFF).
- **Phase 6 — operator surface** (`vault show`, settings, dashboard card, this doc).

## Decisions (LOCKED by user — full-auto)
The user chose maximum automation. These REMOVE the per-action human taps but DO NOT remove the
hard technical guards, which now carry the full safety load (no human in the auth loop):
1. Global `EMAIL_for_ALL` pair: **may drive reset/create too** (not login-only). → caps + per-site
   decoupling (each reset writes a *per-site* vault password, not the shared one) must hold.
2. Auto account-creation: **enabled on every allowlisted site** (not ATS-only). → `create_allowlist`
   is still the gate for *which* sites are allowed; creation is once/site, atomic-claimed.
3. Password reset: **fully automatic, no phone tap**. → therefore reset fires ONLY on an *explicit,
   unambiguous* "wrong password" signal; ambiguous / transient / 2fa / captcha → PARK, never reset.
   `NEEDS_AUTH_CONFIRM` state is kept in the FSM but auto-approved by policy (flip to a tap later
   by config, no code change).
4. Vault passphrase: getpass at worker start; if the vault is closed, reset/create **degrade to
   park** (never a plaintext side-store).
5. Captcha surface: **PC-solve by default + noVNC phone-solve also set up** (install
   Xvfb/x11vnc/novnc/websockify). Bot NEVER solves a captcha; it parks + nudges with a screenshot,
   the human solves in the real browser session (PC window or the noVNC live pane) and taps Done.
   "I'm not a robot" reCAPTCHA checkbox counts as a captcha → park, never auto-clicked.
6. Consent ticks: bot **auto-ticks a REQUIRED "I agree to Terms/Privacy" box** to complete a
   login/create and **logs it** to the answers file; optional/marketing opt-in boxes are NEVER
   ticked. Plain functional checkboxes are handled by code.

### Compensating guards (MANDATORY because there is no human auth-gate)
- Reset/create trigger on explicit signals only; everything ambiguous parks to the human.
- login ≤ 2/site, reset 1/site, create 1/site — persisted, crash-safe, atomic-claimed.
- Vault cross-process lock + write-ahead persist (red-team #1 and #4).
- Conservative SUCCESS gate with a non-navigating logged-in probe (red-team #3).
- Global kill-switch (`~/Desktop/jobs/KILL` or env) halts all mutation.
- **The job-application SUBMIT still requires the user's phone approval** — auth is auto, submitting
  to a company is not. This gate is untouched.
