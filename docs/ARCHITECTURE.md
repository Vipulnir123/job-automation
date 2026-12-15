# Architecture — Job Application Automation

> Synthesized 2026-12-10 from a 30-agent design brainstorm. This is the agreed target design.

## The decisive idea
A single-box, home-LAN, mostly-autonomous job applier for Vipul. The decisive frame that resolves almost every conflict in the findings: run ONE real headful Google Chrome on Vipul's own Fedora machine (residential IP), that the bot drives and the phone views/controls through the SAME session. Discovery happens over keyless ATS JSON APIs (no bot walls); applying happens in the shared Chrome; and every human wall (CAPTCHA/2FA/consent/final-submit/password) is surfaced to the phone as either a native-input "card" or a live noVNC pane, the human taps "done", and the bot resumes. "Collect the tick, then apply."

The system is an always-on worker process + a FastAPI dashboard, both on the host, sharing one SQLite (WAL) database that is simultaneously the job queue, the finite-state machine, the cross-session coordination lock (another Claude session also applies), and the audit log. Chrome runs under Xvfb with x11vnc+noVNC so the phone can physically tap walls; the worker attaches to it via Playwright connect_over_cdp (not launch), which removes navigator.webdriver and lets the browser outlive worker crashes. No CAPTCHA solvers, no proxies, no fingerprint spoofing — the honesty/human-in-the-loop model is the anti-detection strategy, not a workaround.

Simplest design that meets the goal: everything is Python processes on one machine, one SQLite file, one Chrome. Docker is optional and, if used, must be network_mode: host on the home machine — but running natively on the host is recommended because containerizing the browser worsens bot detection (no GPU, software WebGL, server fingerprint). The dashboard is the only LAN-published surface, behind a token + TLS.

## Tech stack
Host: Vipul's own Fedora machine on home WiFi (residential IP) — non-negotiable; a datacenter/VPS IP is instant-blocked. Startup guard curls ipinfo and HARD-FAILS if the egress ASN is a datacenter/VPN. Language: Python 3.14. Browser automation: Playwright (async in dashboard context is NOT used; worker uses sync Playwright in its own process) attaching to a self-launched google-chrome-stable over CDP. Display/streaming: Xvfb + x11vnc + websockify + noVNC. Data: one SQLite file in WAL mode (queue + FSM + coordination + audit) — NOT Postgres (overkill for one box) and NOT per-file JSON (no atomic claim). Web: FastAPI + uvicorn + Jinja2 + HTMX + SSE (sse-starlette); noVNC iframe for CAPTCHA takeover. Discovery: httpx against Greenhouse/Lever/Ashby/Workday-CxS JSON APIs (+ optional JSearch/Adzuna). Brain: claude CLI (Max subscription, sonnet) via subprocess. Notifications: ntfy. Secrets: argon2id + Fernet vault or OS keyring. Proxy/TLS: Caddy. Scheduling: APScheduler thread inside the worker for the discovery crawl. Explicitly rejected: CAPTCHA-solving services, residential/datacenter proxies, VPNs, fingerprint-spoofing libs (playwright-stealth/undetected-chromedriver), Celery/Redis/RabbitMQ, Postgres, Docker-with-containerized-browser (if Docker is used at all, network_mode: host on the home machine).

## Components

### Chrome Runtime
ONE persistent, headful Google Chrome launched by a supervisor (not by Playwright), under Xvfb :99 with x11vnc + websockify/noVNC so the phone can view AND tap the live page. Holds the single cookie jar / login session / warmed fingerprint that both bot and human share. Survives worker crashes.

_Tech:_ google-chrome-stable --user-data-dir=/data/chrome-profile --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 --use-gl=angle --use-angle=swiftshader; Xvfb; x11vnc (-localhost -rfbauth); websockify + noVNC; fonts-liberation/noto; supervisord/tini as PID1

### Worker / Applicator
The always-on engine loop. Claims a job atomically, attaches to Chrome, runs the per-state application flow (open_form → extract → brain-answer → fill → advance → review → submit) via the existing adapters. On a wall it writes a WAIT row + keeps the tab open and picks the next job (park, don't block). Drives the FSM; heartbeats a lease.

_Tech:_ Python 3.14, Playwright chromium.connect_over_cdp(127.0.0.1:9222), reusing contexts[0]; existing form_filler + adapters (generic/greenhouse/lever/ashby/workday/oracle/…); runs as its own OS process (sync Playwright cannot share the dashboard's event loop)

### JobStore (SQLite WAL)
Single source of truth: job queue, FSM state column, append-only events/audit log, cross-session atomic claim+lease (prevents double-apply by the two Claude sessions), de-dup index, screenshot/artifact pointers. Also the pending-wall table the dashboard reads and the phone resolves.

_Tech:_ stdlib sqlite3, WAL + busy_timeout=5000 + synchronous=NORMAL; atomic claim via UPDATE…WHERE status/lease; UNIQUE(dedup_key); rapidfuzz for fuzzy cross-source de-dup; single local file on a normal disk (never a network/overlay mount, never host/container split)

### Discovery Service
Finds jobs WITHOUT touching a bot wall by hitting keyless ATS board JSON APIs, normalizing to a common Posting shape, de-duping, and inserting as status=discovered. Reserves the browser for applying only.

_Tech:_ httpx (async/HTTP2); Greenhouse boards-api, Lever v0/postings, Ashby posting-api, Workday CxS (fail-soft); curated companies.yml seed; optional JSearch/Adzuna for India breadth; APScheduler thread for the nightly crawl

### Role Matcher
Two-stage funnel so the brain isn't wasted on junk: deterministic Python pre-filter (seniority/years/comp gates vs profile — reject ≥3 yrs required, keep ≤2), then a brain fit-score only on survivors. Writes recommend=apply|ask_human|skip + reason.

_Tech:_ src/role_filter.py (regex, no deps) + Brain.score_role() returning strict JSON; thresholds in settings.yaml (low bar per user intent); results cached on the job row to avoid re-calling

### Brain
Pure fields→answers and JD→fit-score function. Never sees secrets, never invents experience/metrics; low-confidence or unknown → needs_human. Unchanged core.

_Tech:_ existing src/brain.py, claude CLI backend (Max subscription, sonnet) via subprocess; ~/.claude mounted/available to the worker

### Gate (human-loop)
Replaces every blocking input() with a persisted rendezvous: worker writes a typed WAIT gate (review|captcha|login|otp|2fa|consent|submit) + payload + resume_state and blocks on a DB poll; phone resolves it. One abstraction, one dashboard renderer, wall_reason differs. On resume the worker re-probes the page before trusting the tick.

_Tech:_ typing.Protocol seam with CliGate (keeps 61 tests/run.py working) and ServiceGate (DB-backed); idempotent resolve via compare-and-swap on a version/nonce

### Dashboard
Phone-friendly LAN web UI: job list with status badges, a 'Needs You' queue (the money screen), review/edit-answers-before-submit, add-URL, activity timeline, live screenshot stream, and a noVNC iframe escape-hatch for CAPTCHA. Default gate UX is NATIVE cards (numeric OTP keypad, big Approve) — remote-control is only for interactive CAPTCHAs.

_Tech:_ FastAPI + uvicorn, Jinja2 + HTMX + SSE (sse-starlette) for live push, Alpine.js for tiny state, Tailwind/Pico CDN; WebSocket only for the screenshot stream; GET /state as the reconnect snapshot

### Notifier
Wakes Vipul when a wall appears without him watching the screen; the notification deep-links straight to the exact job page and can carry a 'Done' action.

_Tech:_ ntfy (ntfy.sh obscure topic or self-hosted) via one httpx POST with Click + Actions headers; Telegram adapter stub behind the same notify() interface

### Secret Vault
Stores optional per-site auto-login passwords and the dashboard token encrypted at rest. The CODE types passwords via Browser.type_secret; the brain and logs never see them. Unique generated password per site caps blast radius.

_Tech:_ argon2id-derived key + Fernet/libsodium OR OS keyring (Secret Service); age/sops file as alternative; master passphrase entered once at dashboard login, held in RAM; secrets.token_urlsafe for generation

### Gmail Reader
Reads OTP codes AND extracts email-verification LINKS (new capability) for account-creation/forgot-password/signup flows; correlates by sender allowlist + recent timestamp + message-id (claimed in JobStore so neither session opens a single-use link twice).

_Tech:_ existing gmail_otp.py extended with an <a href> link classifier; gmail.readonly scope only; OAuth app set to 'In production' to avoid 7-day testing-token expiry; links opened in the shared Chrome (human taps from phone), never via raw fetch

### Reverse Proxy / Auth
Single LAN entry point for the phone, TLS termination, and the auth wall in front of EVERYTHING including the noVNC pane and WebSocket (walls bypass HTML login otherwise). Bind to the LAN IP only; never port-forward/UPnP/ngrok.

_Tech:_ Caddy (tls internal local CA, install root on phone once) reverse-proxying / → dashboard and /live → noVNC; signed-cookie session + single argon2 password; SameSite=Strict/Origin check on POSTs; slowapi rate-limit

## Job lifecycle (state model)
Each job row carries one explicit state, driven by a small table-driven FSM (dict[(state,trigger)]→state; illegal transitions hard-fail). Two kinds: AUTO (a worker holds a lease and drives) and WAIT (parked for a human tap; no worker holds it; moved only by a phone POST). Triggers: BOT (worker finished an action), TICK (phone resolved a gate), TIMER (lease/retry/reconciler).

States: discovered → matched | skipped_lowfit (brain score) → queued → claimed (atomic UPDATE…WHERE; the de-dup critical section vs the other Claude session) → opening → [filling] → needs_review (WAIT) → ready → [needs_captcha | needs_login | needs_account | needs_email_verify | needs_2fa | needs_consent] (WAIT) → submitting → submitted(terminal) | failed(re-queable, attempts cap) | needs_verify(terminal-until-human) | abandoned/skipped(terminal).

All needs_* WAIT states share one row shape: wait_reason, wait_prompt, resume_state, plus a cropped screenshot and nonce. The dashboard renders every WAIT job identically (card or noVNC); only wait_reason differs.

Critical rules: (1) The submit boundary is non-idempotent — write status=submitting (committed) immediately BEFORE adapter.submit(); on restart NEVER auto-resubmit a 'submitting' row → move it to needs_verify ('did this go through? check email, tick Submitted or Retry'). This converts impossible exactly-once into safe at-most-once + human reconciliation. (2) advance() must positively identify a Next button AND confirm NO Submit button before clicking, so a drifted adapter never submits a half-filled form. (3) Lease/heartbeat frees crashed-worker jobs back to queued; but WAIT states (esp. needs_captcha/needs_review) have effectively NO lease so a slow human tap isn't stolen. (4) Only submit() ever sends an application; the human approval gate before it is un-bypassable. (5) Resume is re-navigate + re-probe, never DOM snapshot restore; replay saved answers only if field_ids still match.

## End-to-end data flow
1) DISCOVERY (no browser, no walls): APScheduler fires the Discovery Service; httpx pulls Greenhouse/Lever/Ashby/Workday-CxS boards for the curated company list, normalizes + de-dupes, inserts rows as status=discovered. 2) MATCH: Role Matcher runs the deterministic pre-filter (kill ≥3-yr/senior/junk cheaply), then the Brain scores survivors → matched (queued) | ask_human (needs_review lane) | skip. 3) CLAIM: worker atomically claims the highest-priority queued job whose site is rate-limit-allowed (UNIQUE/lease blocks the other Claude session). 4) OPEN: worker attaches to the shared Chrome over CDP, navigates; a wall-detector classifies the page (clear | cloudflare | turnstile/recaptcha | login | otp | 2fa | consent). 5) WALL → PHONE: on anything but clear, worker writes a WAIT gate (+screenshot), ntfy deep-links the phone, which shows a native card (OTP keypad / Approve) or a noVNC pane for CAPTCHA; Vipul acts in the SAME live browser and taps Done → dashboard flips the row to resume_state. 6) FILL: form_filler extracts fields (across iframes/frames; handles ARIA comboboxes/typeaheads/Workday date-spinners with verify-and-retry); Brain answers from profile honestly; low-confidence/unknown fields are flagged. 7) REVIEW: worker parks at needs_review; phone shows editable answer cards (low-confidence first, provenance tags); Vipul edits/approves (autosaved server-side). 8) SUBMIT: worker writes status=submitting, calls adapter.submit() behind the final human tick; on confirmation → submitted and record the audit event; on crash mid-submit → needs_verify. Gmail Reader auto-reads OTP/verification links throughout; the two Claude sessions coordinate purely through the shared SQLite claim/lease.

## Key decisions (and why)
1) ONE shared Chrome, self-launched on the HOST at a residential IP, attached via connect_over_cdp — resolves the browser-location, stealth, and 'phone controls the same session' conflicts in one stroke (removes navigator.webdriver, survives crashes, residential IP is the dominant anti-detection variable). 2) SQLite WAL as the single store for queue+FSM+coordination+audit — chosen over Postgres (overkill, extra outage mode) and JSON files (no atomic claim → the double-apply race). Keep both sessions on the SAME local file; never split host/container. 3) Card-first human UX, noVNC only as a CAPTCHA escape hatch — native OTP/consent/approve inputs are far better on a phone than remote-controlling a 1366px canvas, and most walls aren't image-CAPTCHAs. 4) Explicit table-driven FSM with AUTO/WAIT split and 'park don't block' — the only model compatible with 'human taps the wall hours later' and always-on operation. 5) At-most-once submit + needs_verify — exactly-once across a crash is impossible; the honest design reconciles with a human tick. 6) Human-in-the-loop IS the anti-bot strategy — no solvers/proxies/spoofing; only survive long enough for a human to act, which drastically lowers the stealth bar and keeps it legitimate personal use. 7) Discovery via keyless ATS APIs, browser reserved for apply — avoids walls entirely for finding jobs. 8) Tiered automation by legal/account risk: Greenhouse/Lever/Ashby = autonomous fill + human submit; Workday/Oracle/Naukri = human taps wall then bot fills; LinkedIn/Indeed/Amazon = discovery-or-manual only (never auto-drive LinkedIn's logged-in session; highest ban risk).

## Risks & mitigations
1) Cloud/datacenter IP = instant Cloudflare block (dominant risk). Mitigation: mandatory home-LAN residential IP; hard-fail startup ASN guard; phone-tether as the only fallback. 2) Double-apply across the two Claude sessions. Mitigation: SQLite atomic claim + lease + UNIQUE(dedup_key); de-dup key = platform:company:req_id with URL-normalized and fuzzy title fallbacks. 3) Double-submit on crash. Mitigation: write 'submitting' before the click; restart routes it to needs_verify, never auto-resubmit. 4) LAN exposure of a browser holding live Gmail/job logins + stored passwords. Mitigation: bind dashboard to LAN IP only, Caddy TLS + token auth on EVERY endpoint incl. noVNC/WS, x11vnc -localhost + password, never port-forward/UPnP/ngrok (use Tailscale if off-WiFi is ever needed), encrypted vault with boot passphrase, LUKS disk. 5) Account suspension (esp. LinkedIn). Mitigation: LinkedIn discovery-only; human on final submit for login-walled sites; human-plausible pacing + per-domain rate limits + circuit breaker; stop-and-surface on hard-block, never evade. 6) Adapter drift silently mis-filling/mis-submitting. Mitigation: health_check anchors after open_form, advance() must confirm no Submit present, golden-HTML fixture tests, degrade breakage to the same phone-tap path. 7) Honesty failures (invented experience). Mitigation: brain never invents; unknown→needs_human; constrained typeaheads only accept listed options or escalate. 8) Secrets leaking into logs/screenshots (PII + OTP + passwords). Mitigation: never log password/OTP fields or login POST bodies; redact answer values in the shared log; 0700 artifact dirs with retention. 9) Phone background-tab/SSE stalls. Mitigation: GET /state reconnect snapshot + SSE keep-alives + ntfy push so a wall is never missed. 10) Containerized browser worsens detection. Mitigation: run the browser natively on the host; if Docker at all, network_mode: host, real google-chrome, fonts + swiftshader WebGL.

## Open questions for the user
1) Confirm the whole system runs on your own Fedora machine on home WiFi and is NEVER on a cloud VPS or behind a VPN (required; also enables the 'same-WiFi local link' phone model). 2) Auto-login with stored passwords: enable per-site (recommend ON only for low-risk ATS like Greenhouse/Lever/Ashby, LinkedIn human-only), and where do passwords live — OS keyring (recommended) vs age/Fernet file vs keep 'human types it'? Accept the blast-radius tradeoff. 3) Auto account-creation and forgot-password: recommend bot fills the form but HUMAN clears the wall + final create/reset step (these are the highest ban/CFAA-color actions); OK? 4) noVNC touch for v1 (defer Neko/WebRTC smoother transport) — acceptable, or invest up front? Recommend ship noVNC, keep transport swappable. 5) Volume caps: default ~10–20 apps/day total, ≤3–5/site/day, ≥5–15 min between same-site hits, run only in waking hours — confirm the numbers. 6) '2 years required' borderline roles: treat as apply-eligible (you have 1.3), skip only ≥3? And confirm comp is soft-rank-only, never a hard reject. 7) Dashboard off-WiFi access: LAN-only (recommended) or Tailscale? 8) Set the Gmail OAuth app to 'In production' so the always-on token doesn't expire every 7 days — OK with the one-time unverified-app warning? 9) Session identity for the two Claude sessions (e.g. JOBBOT_SESSION=cli-A/cli-B) so the shared store/dashboard can show ownership — confirm both point at the same SQLite path. 10) Scope confirmation: autonomous core = Greenhouse/Lever/Ashby; human-taps-wall = Workday/Oracle/Naukri; discovery-only = LinkedIn/Indeed/Amazon — agree?
