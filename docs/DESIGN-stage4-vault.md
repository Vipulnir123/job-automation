# Stage 4 — Design: secret vault + optional auto-login / account-creation / reset

**Status: DESIGN ONLY — no code written yet. Awaiting your sign-off.**

This is the stage you originally asked for: the bot logs in, and where needed creates an account or does
forgot-password with a stored password, then continues applying. It relaxes the standing rule *"Claude
never types passwords"* — so this document pins down **exactly how far**, where the safety boundary sits,
and what the residual risks are, before any password-handling code exists.

---

## 1. Goals / non-goals

**Goals**
- A **local, encrypted vault** of per-site credentials (email + password, and generated passwords for new
  accounts). Encrypted at rest; decrypted only inside the worker process.
- **Opt-in auto-login**: deterministic code types a stored password into a known login form.
- **Opt-in account creation**: code fills your personal email + a *code-generated* strong password, stores
  it, submits; Stage 3 handles the email-verify link.
- **Opt-in forgot-password**: code triggers reset, Stage 3 opens the reset link, code sets a new generated
  password and stores it.

**Non-goals (stay as they are)**
- The AI/LLM never sees, generates, or types a password (see §2 — this is the whole design).
- No CAPTCHA solving; CAPTCHAs/2FA-not-in-email stay human (phone taps the live browser).
- Personal email only (you@example.com); apply only through official career sites.
- No cloud secret store; nothing leaves the machine.

---

## 2. The hard invariant — the AI never touches secrets

The password boundary we are relaxing is *"may stored passwords be typed at all"* — **not** *"may Claude
see passwords."* Claude still never does. Enforced structurally:

| Layer | Sees secrets? | Why |
|---|---|---|
| **Vault** (`src/vault.py`, new) | holds ciphertext; decrypts in-process | the only component with plaintext |
| **Adapters** (`adapter.login`, `adapter.create_account`) | yes — **code**, deterministic | types via Playwright locators; no model call |
| **Brain / LLM** (`src/brain.py`) | **never** | only classifies the *application* form; never the login/signup form |
| **Logs / screenshots / ntfy / dashboard / application-answers.md** | **never** | redaction + field-masking (§6) |
| **Memory system** | **never** | passwords are never saved as memories (existing rule) |

Login and signup forms are handled by **site adapters + deterministic selectors**, exactly like the
current `adapter.login()` — the brain is not consulted for them. This keeps the existing boundary from
`Secrets.credentials_for()` and just changes where the bytes come from (vault, not plaintext `.env`).

---

## 3. Vault architecture

**Storage**: a single encrypted file (`vault.enc`, gitignored, `chmod 600`). Plaintext model:
```
{ "sites": { "<domain>": { "email": "...", "password": "...", "created": "<iso>",
                           "source": "manual|generated", "notes": "" } } }
```

**Crypto** (standard, no home-rolled crypto):
- Key derivation: **Argon2id** (or scrypt if we avoid a dep) from a **master passphrase** → 32-byte key.
- Encryption: **authenticated** AEAD — `cryptography` library's `AESGCM`, or libsodium secretbox.
  Random nonce per write; the whole file is one sealed blob (small data, simplest + safest).
- File = `salt || nonce || ciphertext`. Any tamper fails the auth tag → refuse to load.

**Key management — the master passphrase (Claude never sees it):**
- Entered by **you** at worker startup, in your own terminal (the `! ` prefix pattern), read via
  `getpass` straight into the process — never an argument, never logged, never echoed, never sent to the
  model. Optionally cached for the session in the OS keyring (`keyring` lib) so you type it once.
- Decrypted secrets live only in worker RAM for the process lifetime; zeroized best-effort on exit.

**Lifecycle / CLI** (new `run.py vault …`, all code, no AI):
- `vault init` — create the vault, set the passphrase.
- `vault set <domain>` — `getpass` the password for a site you already have an account on.
- `vault gen <domain>` — generate+store a strong password (for a new account).
- `vault list` — show domains + usernames **only** (never passwords).
- `vault rm <domain>`.

---

## 4. Flows

**Auto-login** (replaces `.env` lookup): `adapter.login()` asks the vault for `<domain>` creds; if present,
types them; if absent, falls through to the **human login wall** (today's behaviour). Per-site opt-in via
an `auto_login` flag so you choose which sites the bot may sign into.

**Account creation** (new `adapter.create_account()`): on a detected `account` wall for an allowlisted ATS
domain, code fills personal email + a generated password, stores it as `source: generated`, submits.
Stage 3 opens the verify-email link. **Gated**: because creating an account is outward-facing and hard to
reverse, it pauses for your **one-tap approval** on the dashboard first (reuses the Stage-1 gate).

**Forgot-password** (new `adapter.reset_password()`): triggers reset, Stage 3 opens the reset link, code
sets a new generated password, updates the vault. Also **gated** (changes account state).

---

## 5. Threat model

| Asset | Adversary / threat | Mitigation | Residual risk |
|---|---|---|---|
| Stored passwords | File theft / backup / git | Encrypted at rest (AEAD), gitignored, `chmod 600`, salt+KDF | Offline brute-force if passphrase is weak → **use a strong passphrase** |
| Passwords in transit to the model | Accidentally sent to Claude | Structural boundary (§2): brain never handles login/signup | A future code change could regress → **lint/test asserts brain inputs carry no vault values** |
| Passwords in logs/screens/push | Leaked to disk or ntfy | Redaction filter on all log sinks; password fields masked/omitted in screenshots; vault values scrubbed from prompts/records | A new sink added without redaction → covered by a redaction test |
| Master passphrase | Keylogger / shoulder-surf / argv | `getpass` (no echo, not in argv/history); optional OS keyring | Compromised host defeats everything (see below) |
| Decrypted secrets in RAM | Memory scrape on a compromised host | Short-lived process; best-effort zeroize | **Not** defended against a fully compromised machine — out of scope |
| Wrong-account actions (create/reset) | Bot acts on the wrong site/account | Domain allowlist + **human approval gate** before create/reset + Stage-3 link host-match | You must approve each — by design |

**Out of scope (stated plainly):** a compromised OS/user account, a malicious browser extension, physical
access with the worker running. If the machine is owned, the vault is too — same as any password manager.

---

## 6. What still stays manual
- The **master passphrase** (you type it; Claude never sees it).
- **CAPTCHAs** and **2FA codes not delivered by email**.
- **Approval** of each account-creation and password-reset (one tap on the phone).
- Final **submit approval** (unchanged from Stage 1).

---

## 7. Open decisions for you (sign-off needed before building)

1. **Crypto dependency**: OK to add the `cryptography` library (AES-GCM + Argon2id)? It's the standard,
   audited choice. Alternative is stdlib-only scrypt + `hmac`, more code, slightly weaker ergonomics.
2. **Passphrase caching**: type it every worker start (simplest/safest), or cache in the OS keyring for the
   login session (convenient)?
3. **Account creation / reset**: build both now, or ship **auto-login + vault only** first and add
   create/reset as Stage 4b after you've watched auto-login behave? (Lower blast radius.)
4. **Generated-password policy**: length/charset (default: 20 chars, letters+digits+symbols the site
   accepts)?
5. **Scope of `auto_login`**: which sites may the bot sign into unattended vs. always hand to you?

---

## 8. Implementation plan (AFTER sign-off)
`src/vault.py` (+ `run.py vault` CLI) → `adapter.login()` reads vault → `adapter.create_account()` /
`reset_password()` behind the approval gate → redaction filter on log/notify/record sinks → tests
(crypto round-trip, tamper-detection, **redaction/no-leak assertions**, adapter-types-not-brain) →
adversarial review (same flow as Stages 1–3, security-focused) → `docs/RUNBOOK-stage4.md`.

**Nothing above is built yet.** On your answers to §7 I'll build it with the usual build → review → test flow.
