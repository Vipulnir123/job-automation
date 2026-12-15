# Job Application Automation

Auto-fill job applications and answer screening questions from your resume — with
**Claude as the brain** and **a human-approval gate** so nothing is ever submitted
without your tick.

> **Polyglot:** the backend **control plane** (job queue, FSM, leasing, auth guard,
> vault, phone gate) also has a Go implementation in [`go/`](go/) that reads the same
> SQLite store, while the Python **data plane** (Playwright + Claude + Gmail) drives
> the browser. See [`go/README.md`](go/README.md).

## How it works

```
   You give a job URL
          │
          ▼
  ┌──────────────────┐   picks the right platform (LinkedIn, Naukri, Indeed,
  │   adapter        │   Greenhouse/Lever, Workday, Oracle, or generic)
  └──────────────────┘
          │
          ▼
  ┌──────────────────┐   CODE logs you in: types your password, reads the OTP
  │   login (code)   │   from Gmail. The AI never sees your password or codes.
  └──────────────────┘
          │
          ▼
  ┌──────────────────┐   detects every form field + question
  │   form engine    │
  └──────────────────┘
          │
          ▼
  ┌──────────────────┐   Claude answers each one from your profile + resume,
  │   Claude (brain) │   with a confidence score and a "needs your review" flag
  └──────────────────┘
          │
          ▼
  ┌──────────────────┐   ◀── YOU review a table, edit anything, and tick
  │   approval gate  │       "approve". Sensitive topics (salary, visa, notice,
  └──────────────────┘       demographics…) ALWAYS wait for you.
          │
          ▼
  ┌──────────────────┐   fills approved answers, then SUBMITS — only after a
  │   fill + submit  │   final 'submit' confirmation.
  └──────────────────┘
```

**The split you asked for:** Claude fills everything it can from your resume; the
code handles the steps a model shouldn't do (logging in, typing passwords, reading
OTP from your email); and you stay in control of the final submit and anything that
needs your personal verification.

## Architecture

The system is built in four layers, each with a single responsibility, so a new
job platform or a new question type can be added without touching the others.

```
┌─────────────────────────────────────────────────────────────┐
│  Interfaces      run.py (CLI)        dashboard/ (phone web UI)│   how you drive it
├─────────────────────────────────────────────────────────────┤
│  Orchestration   applicator.py · worker.py · fsm.py · gate.py│   runs one application,
│                  human_loop.py (the approval gate)           │   step by step, with you
├─────────────────────────────────────────────────────────────┤
│  Capabilities    brain.py (Claude)   form_filler.py          │   the reusable pieces
│                  browser.py          vault.py / credentials  │   each job uses
│                  gmail_otp.py        jobstore.py (SQLite)    │
├─────────────────────────────────────────────────────────────┤
│  Adapters        greenhouse · lever · linkedin · naukri ·    │   one module per ATS,
│                  indeed · workday · oracle · generic         │   all sharing base.py
└─────────────────────────────────────────────────────────────┘
```

**Key design decisions**

- **Adapter pattern for platforms.** Every ATS implements the same `base.py`
  interface (`login`, `open_form`, `next_step`, `submit`), so `applicator.py`
  drives any site through one code path and adding a platform is one new file.
- **A trust boundary around the AI.** Claude proposes answers but never receives
  your password or OTP — `browser.py` types credentials directly and `gmail_otp.py`
  reads codes over a read-only Gmail scope. A dedicated `test_secret_leak.py`
  enforces that secrets never reach a prompt or a notification.
- **Human-in-the-loop by construction.** `gate.py` / `human_loop.py` pause before
  every submit; sensitive topics (salary, visa, notice, demographics) *always*
  stop for review, scored by a per-answer confidence + `needs_human` flag.
- **Login modelled as a state machine.** `fsm.py` + `auth_flow.py` handle the
  messy reality of multi-step logins, OTP waits, and bot-walls as explicit states
  rather than tangled conditionals.
- **Secrets stay out of the repo and out of the model.** An encrypted `vault.py`
  plus `.env` hold credentials; everything sensitive is gitignored.

**Stack:** Python · Playwright (browser) · Anthropic Claude (answers) ·
FastAPI + SSE (phone dashboard) · SQLite (job store) · Gmail API (OTP) ·
pytest (**491 tests**).

### Diagrams

High-level design — one browser on your home network, a SQLite job queue + FSM,
and a phone approval gate:

![High-level design](docs/system-hld.svg)

The login / password-reset / account-create flow — the code handles passwords
(the AI never sees them) and you approve anything risky from your phone:

![Auth and login flow](docs/stage4b-auth-flow.svg)

> The editable source `.excalidraw` files live in [`docs/`](docs/) — open them at
> [excalidraw.com](https://excalidraw.com) to tweak and re-export.

## Setup

```bash
cd ~/job-automation
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium          # one-time browser download

# Config + secrets
cp .env.example .env                              # add API key + site logins
cp config/settings.example.yaml config/settings.yaml
cp profile/profile.example.yaml profile/profile.yaml   # your details
cp profile/resume.example.md profile/resume.md         # paste your resume
```

Fill in:
- **`.env`** — the login/password for each job site you use, and *optionally* an
  `ANTHROPIC_API_KEY`. (See "The brain" below — you don't need an API key if you
  have a Claude subscription.)
- **`profile/profile.yaml`** — name, contact, preferences.
  Use a personal email here, never a work account.
- **`profile/resume.md`** — paste your resume text so open-ended answers are good.

### The brain — API key *or* your Claude subscription

The question-answering runs on Claude, and there are two ways to power it
(set `brain.backend` in `config/settings.yaml`):

| `backend` | Needs | Cost |
|---|---|---|
| `cli` | the `claude` CLI installed + logged in (**a Claude Pro/Max subscription works**) | none beyond your subscription — no API key, no per-token bill |
| `api` | `ANTHROPIC_API_KEY` in `.env` | billed per application (~cents) |
| `auto` *(default)* | uses the API if a key is set, otherwise the CLI | — |

**If you have Claude Max/Pro and no API key:** leave `backend: auto`, make sure
`claude` is installed and you've signed in (`claude` once), and you're done —
`run.py check` will show `brain: claude CLI / subscription`. The CLI model is set
by `brain.cli_model` (`sonnet` by default; `opus` for best quality, `haiku` for
speed). Subscription usage counts against your plan's limits, not a separate bill.

### Gmail OTP (optional but recommended)

So the code can read login codes automatically:
1. In Google Cloud Console: enable the **Gmail API**, create an **OAuth client
   (Desktop app)**, download the JSON to `./credentials.json`.
2. First run opens a browser once to authorize **read-only** inbox access.

Without this, the tool just pauses and asks you to type the code — also fine.

## Use

```bash
python run.py check                                  # verify your setup
python run.py apply "<job-url>" --dry-run            # fill but DON'T submit
python run.py apply "<job-url>"                      # fill, review, then submit
python run.py apply "<job-url>" --context "role notes for better answers"
```

Every application is logged to `applications/` (what was filled, when, whether
submitted). Browser login cookies are cached in `.auth/` so you log in once.

## Platform status

| Platform | Login | Notes |
|---|---|---|
| Greenhouse | none | ✅ Works — standard single-page form |
| Lever | none | ✅ Works — standard single-page form |
| Generic ATS | varies | ✅ Works — fallback for any HTML form |
| LinkedIn Easy Apply | yes | ⚙️ Skeleton — tune selectors on first run; keep volume low |
| Naukri | yes | ⚙️ Skeleton — single-click + chatbot Q&A |
| Indeed | yes | ⚙️ Skeleton — smartapply multi-step; strong bot detection |
| Workday | per-company | ⚙️ Skeleton — multi-step wizard, per-tenant accounts |
| Oracle Recruiting | per-company | ⚙️ Skeleton — multi-step wizard |

⚙️ = logs in and drives the flow, but each site's DOM differs — run it once
non-headless with the review gate on and adjust the `TODO` selectors you see.

## Safety & etiquette

- **You approve every submission.** Review gate + a final `submit` confirmation.
  Sensitive questions always stop for you.
- **Your password and OTP never go to the AI** — the code types them directly.
- Several of these sites restrict automation in their Terms. This tool is built
  for *your own* applications at a human pace — run it non-headless, don't blast
  hundreds of applications, and stop if a site asks you to.
- Secrets (`.env`, `credentials.json`, `token.json`, `profile/`) are gitignored.

## Layout

```
run.py                     CLI entry
config/settings.yaml       non-secret settings
profile/profile.yaml       your structured details  (gitignored)
profile/resume.md          your resume text          (gitignored)
src/
  config.py                load settings + secrets
  profile_store.py         load profile + resume
  brain.py                 Claude answers the questions
  gmail_otp.py             read OTP codes from Gmail
  browser.py               Playwright; types passwords + OTP
  human_loop.py            the approval gate
  form_filler.py           detect + fill generic HTML forms
  applicator.py            orchestrates one application
  adapters/                one module per job platform
```
