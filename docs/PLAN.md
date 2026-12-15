# Build Plan — Job Application Automation

> 2026-12-10. Incremental, risk-front-loaded. A usable phone-visible system exists after Stage 1.

## MVP scope (Stage 1)
A phone-openable web dashboard on the home LAN with a live job queue. Vipul pastes a Greenhouse or Lever job URL on his phone; an always-on worker process (attached to one real headful Chrome on the Fedora box via CDP, residential IP) opens the form, the existing brain answers fields from his profile, and the job PARKS at a review gate. Vipul sees the proposed answers as editable cards on his phone (low-confidence first), edits/approves, taps "Submit", and the bot submits in the shared Chrome. No noVNC, no discovery, no secret vault, no Docker yet. This is the existing CLI engine with (a) its blocking input() gate swapped for a DB-backed rendezvous the phone resolves, (b) Chrome self-launched and attached over CDP instead of launched by Playwright, and (c) a thin FastAPI dashboard over one SQLite file. The 61 existing tests stay green because the CLI gate remains behind the same Protocol.

## Stages

### Stage 1 — Walking skeleton: phone dashboard + queue + brain fills no-wall forms, human approves on phone (MVP)

**Goal:** Deliver the whole end-to-end loop visible on the phone for Greenhouse/Lever, and front-load the two riskiest plumbing changes (CDP-attach to a self-launched Chrome; replacing blocking input() with a DB-backed gate) plus the non-negotiable submit-safety and cross-session claim so later stages only ADD, never re-plumb.

**Tasks:**
- Define the Gate Protocol seam (typing.Protocol) with methods review(answers)->ReviewResult, resolve/poll. Extract today's human_loop.review() into CliGate implementing it so run.py and all 61 tests keep passing unchanged.
- Create JobStore on stdlib sqlite3 in WAL mode (busy_timeout=5000, synchronous=NORMAL): tables jobs(id, url, platform, status, dedup_key UNIQUE, lease_owner, lease_expires, attempts, answers_json, screenshot_path, nonce, created/updated), events(append-only audit). Add atomic claim UPDATE…WHERE status/lease and a free-crashed-lease reconciler. dedup_key = platform:company:req_id with URL-normalized fallback (prevents the two Claude sessions double-applying even before discovery exists).
- Add a minimal table-driven FSM covering just the MVP path: discovered→queued→claimed→opening→filling→needs_review(WAIT)→ready→submitting→submitted|failed, with needs_verify as the crash-recovery sink. Illegal transitions hard-fail.
- Switch src/browser.py from launch/launch_persistent_context to chromium.connect_over_cdp(127.0.0.1:9222) reusing contexts[0]; add a tiny start_chrome.sh that launches google-chrome-stable --user-data-dir=/data/chrome-profile --remote-debugging-port=9222 bound to 127.0.0.1. Verify the self-launched Chrome has no navigator.webdriver and survives a worker restart. Add a startup ipinfo ASN guard that hard-fails on a datacenter/VPN egress.
- Implement ServiceGate (Gate Protocol): on review, write status=needs_review + answers payload + resume_state + nonce to JobStore and block on a short DB poll; return when the phone resolves it. Idempotent resolve via compare-and-swap on nonce.
- Refactor applicator.apply() so it calls self.gate (injected) instead of human_loop.review() and the two input() prompts, and so the final submit writes status=submitting (committed) BEFORE adapter.submit(); on restart a 'submitting' row routes to needs_verify (at-most-once, never auto-resubmit). advance() must confirm a Next button AND no Submit button before clicking.
- Write the worker process: claim highest-priority queued job → attach to Chrome → run applicator with ServiceGate → park on walls → loop. Runs as its own OS process (sync Playwright).
- Build the FastAPI dashboard (uvicorn + Jinja2 + HTMX + SSE): job list with status badges, an add-URL box, a 'Needs You' review screen rendering answers as editable cards (low-confidence/needs_human first, provenance tags), Approve/Edit/Cancel POSTs that resolve the gate, and GET /state as the SSE reconnect snapshot. Bind to the LAN IP only.
- Manual LAN smoke test from the actual phone on the same WiFi against 1–2 real Greenhouse and Lever postings: paste URL, watch it fill, approve answers, confirm submit + audit record.

**Deliverable:** On his phone (same WiFi, LAN URL), Vipul pastes a Greenhouse/Lever job link, watches it move through the queue, reviews/edits the brain's answers as cards, taps Submit, and the application is sent by the shared Chrome — with an audit record. Nothing requires the terminal.

**Depends on:** Existing src/ engine (applicator, brain, form_filler, adapters, browser). No prior stage.

### Stage 2 — Live browser view (noVNC) + wall detection + phone-tap-the-wall + push notifications

**Goal:** Make the phone able to physically clear CAPTCHA/Cloudflare/login walls in the SAME live session, so login-walled ATS (and any Greenhouse/Lever that throws a challenge) become workable instead of dead-ending — the core 'collect the tick, then apply' promise.

**Tasks:**
- Run Chrome under Xvfb :99; add x11vnc (-localhost -rfbauth) + websockify + noVNC serving the live display. Make start_chrome.sh/supervisor bring up Xvfb→Chrome→x11vnc→noVNC in order.
- Add a wall-detector that classifies the current page after open/navigate: clear | cloudflare | turnstile/recaptcha | login | otp | 2fa | consent. On anything but clear, write the matching needs_* WAIT state + a cropped screenshot + resume_state; park (don't block) and let the worker pick the next job.
- Extend the FSM with the WAIT states needs_captcha | needs_login | needs_2fa | needs_consent, all sharing one row shape (wait_reason, wait_prompt, resume_state, screenshot, nonce). These WAIT states carry effectively no lease so a slow human tap is never stolen.
- Dashboard: render every WAIT job with one template — a native card for simple walls plus a noVNC iframe escape-hatch (/live) for interactive CAPTCHA, and a big 'Done' button that flips the row to resume_state. On resume the worker RE-NAVIGATES and RE-PROBES the page before trusting the tick; replay saved answers only if field_ids still match.
- Add the Notifier: ntfy POST (obscure topic) with Click deep-link to the exact job + a 'Done' action, fired whenever a WAIT state is created, so a wall is never missed when he's not watching.
- Add Workday/Oracle/Naukri to the 'human taps wall, then bot fills' tier using the same WAIT path; keep LinkedIn/Indeed/Amazon as discovery-or-manual-only (never auto-drive a logged-in LinkedIn session).

**Deliverable:** When a job hits a CAPTCHA or login, Vipul gets a phone notification, opens the live browser pane (or a native card), taps through the wall himself in the real session, hits Done, and the bot resumes filling and parks again at review. Login-walled sites now reach the form.

**Depends on:** Stage 1 (gate seam, FSM, CDP Chrome, dashboard).

### Stage 3 — Gmail OTP + verification-link opening for account-creation / forgot-password

**Goal:** Close the email loop so signup / account-creation / forgot-password flows complete: auto-read OTP codes and extract single-use verification LINKS, open them in the shared Chrome for the human to finish — without either Claude session burning a one-time link twice.

**Tasks:**
- Extend src/gmail_otp.py with an <a href> link classifier (verify/confirm/reset senders) alongside the existing OTP reader; correlate by sender allowlist + recent timestamp + message-id. Keep gmail.readonly scope only.
- Claim opened message-ids in JobStore so neither Claude session opens the same single-use link twice (reuse the atomic-claim pattern).
- Wire OTP/link retrieval into the needs_email_verify / needs_account WAIT states: bot surfaces an OTP keypad card or opens the verification link in the shared Chrome; the HUMAN clicks the final create/reset step from the phone (highest ban/CFAA-color action stays human).
- Set the Gmail OAuth app to 'In production' so the always-on token doesn't expire every 7 days (one-time unverified-app warning accepted).
- Links are opened only in the shared Chrome via the live pane, never raw-fetched.

**Deliverable:** For a site needing email verification or account creation, the bot reads the code / opens the verify link automatically, and Vipul finishes the create/reset step from his phone — the flow no longer stalls on 'check your email'.

**Depends on:** Stage 2 (WAIT states, live pane, notifications); existing gmail_otp.py.

### Stage 4 — Optional per-site auto-login with an encrypted secret vault

**Goal:** Allow opt-in automatic login (and the mechanical parts of account-creation/forgot-password) using a stored password the CODE types and the brain/logs never see — with the security tradeoff made explicit and blast-radius capped.

**Tasks:**
- Build the Secret Vault: argon2id-derived key + Fernet file (or OS keyring / Secret Service as the recommended default); master passphrase entered once at dashboard login, held only in RAM. Store the dashboard token here too.
- Add Browser.type_secret usage in adapter login flows so passwords are typed, never logged; redact password/OTP fields and login POST bodies from the audit log and screenshots.
- Per-site enablement flag in settings.yaml: recommend auto-login ON only for low-risk ATS (Greenhouse/Lever/Ashby), human-only for LinkedIn. Generate a unique password per site (secrets.token_urlsafe) to cap blast radius.
- Dashboard: a secrets screen to add/rotate per-site credentials behind the master passphrase; surface the 'stored password' tradeoff in the UI.
- Keep 'human types it' as a first-class option for any site he doesn't want stored.

**Deliverable:** Vipul can toggle auto-login per site; for enabled low-risk ATS the bot signs in by itself (password typed, never shown), and he sees/manages stored credentials on a passphrase-locked screen.

**Depends on:** Stage 2 (login WAIT path to fall back to); Stage 1 (dashboard, JobStore).

### Stage 5 — Job discovery/search via keyless ATS APIs + role matcher + cross-session coordination

**Goal:** Fill the queue automatically from bot-wall-free sources so Vipul stops hand-pasting URLs, while the deterministic+brain funnel keeps junk out and the shared store prevents double-apply.

**Tasks:**
- Build the Discovery Service on httpx (HTTP/2): pull Greenhouse boards-api, Lever postings, Ashby posting-api, Workday CxS (fail-soft) for a curated companies.yml; normalize to a common Posting shape; de-dupe (rapidfuzz fuzzy title fallback); insert rows status=discovered. Reserve the browser for applying only.
- Add the Role Matcher: src/role_filter.py deterministic pre-filter (reject >=3 yrs required / senior / junk cheaply; keep <=2 yrs; comp is soft-rank only), then Brain.score_role() on survivors returning strict JSON recommend=apply|ask_human|skip + reason, cached on the row.
- Run discovery on an APScheduler thread inside the worker (nightly crawl); enforce volume caps and pacing: ~10–20 apps/day total, <=3–5/site/day, 5–15 min between same-site hits, waking hours only, per-domain circuit breaker.
- Confirm the Stage-1 atomic claim + lease + UNIQUE(dedup_key) holds under two live Claude sessions pointed at the same SQLite path (JOBBOT_SESSION=cli-A/cli-B ownership shown in the dashboard).
- Dashboard: discovered/matched lanes with fit-score and reason, plus an 'ask_human' triage lane; optional JSearch/Adzuna for India breadth.

**Deliverable:** Overnight the queue fills itself with scored, deduped, seniority-appropriate roles from real company boards; Vipul opens his phone to a ranked list and just works the 'Needs You' and review lanes — no URL pasting.

**Depends on:** Stage 1 (JobStore claim/lease, FSM, brain). Independent of Stages 2–4 and could ship earlier, but is sequenced here per the goal of fastest-visible-apply-loop first.

### Stage 6 — Always-on hardening: TLS+auth, 24/7 supervision, optional host-network Docker

**Goal:** Make it safe to leave running on the LAN and resilient to reboots/crashes, since by now the dashboard fronts live Gmail/job logins and stored passwords.

**Tasks:**
- Put Caddy (tls internal, install local root CA on the phone once) in front of EVERYTHING — dashboard, /live noVNC, and the WebSocket/SSE — with a signed-cookie session + single argon2 password and SameSite=Strict/Origin checks on POSTs; slowapi rate-limit. Never port-forward/UPnP/ngrok (Tailscale only if off-WiFi is ever needed).
- Supervise the process tree (supervisord/tini as PID1): Xvfb → Chrome → x11vnc/noVNC → worker → dashboard, with restart policies; worker reconnects to the surviving Chrome over CDP; lease reconciler re-queues crashed AUTO jobs while leaving WAIT jobs untouched.
- Optional docker-compose with network_mode: host on the home machine ONLY (real google-chrome, fonts-liberation/noto, swiftshader WebGL) — but keep native-on-host as the recommended default because containerizing the browser worsens detection; keep the single SQLite file on a normal local disk (never a network/overlay mount, never a host/container split).
- Operational hygiene: 0700 artifact dirs with retention, LUKS disk note, boot passphrase for the vault, never log secrets, startup ASN guard enforced in the compose/supervisor entrypoint.
- End-to-end soak test: leave it running for a day, confirm it survives a Chrome crash, a worker crash, and a phone reconnect without losing or double-submitting a job.

**Deliverable:** Vipul reaches the dashboard over HTTPS with a password from his phone, the whole stack restarts itself after a reboot or crash, and he can leave it running unattended — the system is genuinely always-on.

**Depends on:** Stages 1–2 (processes to supervise, noVNC/WS to put behind auth); Stage 4 (vault boot passphrase). Pulls in all prior stages.

## Sequencing notes
Risk is front-loaded into Stage 1: the two genuinely uncertain pieces — attaching to a self-launched Chrome over CDP on a residential IP (the whole anti-detection bet) and replacing blocking input() with a DB-backed gate the phone resolves — are proven in the MVP before anything is built on them. Submit-safety (submitting→needs_verify, at-most-once) and the cross-session atomic claim/lease are also built in Stage 1 even though discovery arrives in Stage 5, because the moment two Claude sessions can both apply, double-apply and double-submit are live risks; they are cheap to add to the schema up front and painful to retrofit. The Gate Protocol seam means Stage 1 swaps the gate WITHOUT breaking the 61 CLI tests (CliGate stays). Stages 2–6 are purely additive: each introduces new WAIT states or new queue sources that reuse the Stage-1 FSM, gate, and store. Stage 5 (discovery) is technically independent of Stages 2–4 and could be pulled earlier if Vipul tires of pasting URLs, but it is sequenced after the human-wall and email stages so the fastest-visible-apply loop lands first. Stage 6 (TLS/auth/24-7) is deliberately last among infra because it only matters once the dashboard fronts real credentials; until then LAN-IP binding is an acceptable interim. Open questions to confirm before Stage 1: home-WiFi/residential-IP only (never VPS/VPN), and before Stage 4/5: where passwords live (OS keyring recommended) and the >=3-yr skip / <=2-yr apply threshold with comp as soft-rank-only.

## Effort estimate
Rough solo effort: Stage 1 (MVP) ~4–6 focused days — most of it is the CDP-attach + gate-seam refactor + a thin dashboard, reusing the existing engine. Stage 2 (noVNC + walls) ~3–4 days (Xvfb/x11vnc/websockify plumbing is the time sink). Stage 3 (Gmail links) ~1–2 days (extends existing gmail_otp.py). Stage 4 (vault/auto-login) ~2 days. Stage 5 (discovery + matcher) ~3–4 days. Stage 6 (Caddy + supervision + optional Docker) ~2–3 days. Total ~15–21 days, with a usable, phone-visible system after Stage 1.
