# Design Brainstorm — 30 dimensions (raw findings)

> Appendix to ARCHITECTURE.md. One section per design dimension.

## browser-in-docker: a less-bot-detectable Chromium in Docker that a phone can both VIEW and CONTROL

**Recommendation:** Build on noVNC + Xvfb + x11vnc wrapping ONE persistent, headful Chrome that Playwright drives, and make the phone view/control the SAME Chrome. Do not run a separate "automation browser" and "human browser" — the whole "collect the tick, then apply" model requires the bot and the human to share one Chrome process, one profile, one cookie jar, one CAPTCHA/login session. Concrete stack: base image mcr.microsoft.com/playwright:v1.4x (ships Chrome + all libs/fonts), add Xvfb (or Xorg + xf86-video-dummy for a stable virtual display), x11vnc bound to that display, and noVNC/websockify serving a web page on the LAN. Your existing applicator launches Chrome HEADFUL with the persistent profile on DISPLAY=:0 and --remote-debugging-port; Playwright attaches via connect_over_cdp. When the brain hits a wall, your existing human_loop just flips a "needs human" flag and surfaces the noVNC URL on the phone dashboard; the human taps/types in the live browser (same session), ticks done, the bot resumes on the identical page. Phone side is just a <iframe>/link to noVNC — no app install, touch-to-click works.

Keep ONE control-arbitration flag so the bot pauses CDP-driven actions while the human has control (prevents the cursor fight). Your human_loop already is this gate; extend it rather than add Kasm/Neko's own locking.

On detectability: the transport layer (VNC/WebRTC) does NOT change detection. What matters is (1) headful not headless — Xvfb gives you real headful in Docker, which is the point; (2) your already-persistent profile; (3) install fonts (fonts-liberation, noto) and pass --use-gl=angle/swiftshader so WebGL/Canvas fingerprints aren't blank; (4) THE IP. Docker is not the tell — datacenter IP + headless + blank GPU/fonts is. "Docker makes it worse" was really "cloud VPS + headless made it worse." Run the container on Vipul's OWN machine on his home network (host network or bridged) so traffic exits his residential IP, and most of the instant-block problem on Workday/LinkedIn/Naukri goes away for the first-load phase. You are NOT trying to beat CAPTCHA autonomously — the human solves it in the shared browser — so you only need to survive long enough for a human to act, which drastically lowers the stealth bar. Do not bother with heavy stealth forks for v1.

Swap-later option for phone UX: if VNC touch latency/precision on the phone is annoying (it can be), switch ONLY the transport to Neko (WebRTC, far smoother mobile touch, built-in multi-user + control lock) while keeping the exact same shared-Chrome-over-CDP design. Design the transport as replaceable so this is a 1-file change, not a rewrite.

**Alternatives:** Kasm Workspaces — streams a full containerized desktop with good mobile UX, but it's a heavyweight desktop-virtualization platform (overkill for one browser), has licensing considerations at scale, and you'd fight its session model to share one Chrome with Playwright. Rejected as too heavy. browserless — excellent CDP/headless farm but built for automation, NOT human co-viewing/control; its live/debug view is a dev tool, not a phone-friendly control surface, and it's commercial at scale. Rejected: wrong shape (no human-takeover model). selenium-standalone-chrome (built-in noVNC on :7900) — the noVNC IS interactive so a human can click, and it's the lowest-effort "view + control" out of the box; but it's chromedriver/Selenium, which (a) is a worse automation fingerprint than Playwright headful and (b) throws away your 61 passing Playwright tests and working adapters. Good for a 30-minute proof-of-concept, wrong for the real build. Camoufox / undetected-chromedriver / nodriver — these are stealth engines, not view/control layers; they address a problem (autonomous CAPTCHA pass) your human-in-the-loop design deliberately sidesteps, and recent benchmarks show they're unreliable on managed Turnstile anyway. Not needed for v1.

**Risks:** 1) VNC touch on a phone is usable but clunky — small targets (CAPTCHA checkboxes, consent ticks) can be fiddly; acceptable for v1, and the Neko fallback fixes it. 2) Single shared Chrome means a bug in the bot can click while the human is mid-solve — you MUST gate CDP actions on the "human in control" flag or you corrupt the human's CAPTCHA attempt. 3) noVNC on the LAN has no auth by default — anyone on the WiFi can drive the real logged-in browser; put a password / token on websockify. 4) Headful in Xvfb has no real GPU — WebGL via swiftshader is "software renderer," which is itself a (mild) fingerprint; fine while the human solves walls, not enough to go fully autonomous through Cloudflare. 5) If the container is ever run on a cloud VPS/datacenter IP, detection returns to "instant block" regardless of this stack — the IP is the dominant variable. 6) Current-facts caveat: 2026 benchmarks show stock Playwright/Firefox stealth tools still FAIL Cloudflare managed Turnstile while plain-CDP Chrome sometimes passes — i.e. no transport here makes autonomous CAPTCHA solving reliable, which is exactly why the human-in-the-loop design is correct, not a workaround.

**Decisions for user:** THE decision: where does the container run? It must be on Vipul's own machine on his home WiFi (residential IP, host/bridged networking), NOT a cloud VPS — this single choice is the difference between "survives first load" and "instant Cloudflare block," and it's also what makes the phone "same WiFi, open a local link" model work for free. Second: accept VNC touch for v1 and defer Neko, or invest in Neko up front for smoother phone control? (Recommend: ship VNC first, keep transport swappable.) Third, the security tradeoff you flagged on auto-login/stored passwords: because bot and human share ONE real logged-in Chrome reachable over LAN noVNC, you MUST put auth on the noVNC endpoint and treat the persistent profile as holding live credentials — stored passwords for auto-login make that browser a high-value target on the WiFi; gate it behind a token and bind it to localhost + the phone's IP, don't expose it broadly.

**Tools/libs:** Primary: Dockerfile FROM mcr.microsoft.com/playwright (has Chrome + deps) + Xvfb + x11vnc + noVNC/websockify; Chrome launched headful with persistent profile + --remote-debugging-port, Playwright connect_over_cdp. Fonts: fonts-liberation, fonts-noto. WebGL: --use-gl=angle --use-angle=swiftshader. Alternative transport (phone UX): Neko (m1k1o/neko, WebRTC, v3.x, multi-user + control-lock). Explicitly avoid for v1: Kasm Workspaces, browserless, selenium-standalone-chrome, Camoufox/undetected-chromedriver/nodriver.


## playwright-docker-integration

**Recommendation:** Flip the model: do NOT let Playwright own the browser. Launch ONE long-lived real Google Chrome yourself inside the container, under a virtual display, with a persistent --user-data-dir and --remote-debugging-port, then attach your existing engine with chromium.connect_over_cdp("http://127.0.0.1:9222"). That single Chrome window is BOTH what Playwright drives AND what the human sees/taps from their phone (via noVNC on the same virtual display). This directly serves "collect the tick, then apply."

WHY connect_over_cdp beats launch_persistent_context here (3 concrete reasons, not style):
1. Stealth. Playwright's own chromium.launch*/launch_persistent_context inject --enable-automation, which sets navigator.webdriver=true — a strong, trivially-read bot signal. When YOU launch Chrome and merely attach over CDP, that flag is absent and navigator.webdriver is false. Your current code adds --disable-blink-features=AutomationControlled to paper over this; self-launch removes the root cause.
2. Always-on survivability. With launch_persistent_context, the browser dies whenever the Python process dies/restarts — logging the user out mid-task and killing the window they may be mid-CAPTCHA on. With a self-launched Chrome, the browser (and its login cookies/session) outlives every script crash, redeploy, and the coordination between your two concurrent appliers. The persistent profile is owned by Chrome, not by a fragile script.
3. Live-view + human tap come for free. The human interacts with the exact same window the bot drives — no "ghost" second browser, no sync problem.

CONCRETE SETUP:
- Base image: mcr.microsoft.com/playwright/python:v1.XX-noble (ships all the shared libs). Then `apt-get install google-chrome-stable xvfb x11vnc` and pip-install websockify + the noVNC static bundle. Use real google-chrome-stable, not bundled Chromium, for a cleaner UA/fingerprint.
- Start script (PID 1 via a tiny supervisor like dumb-init or an entrypoint that backgrounds these):
    Xvfb :99 -screen 0 1366x900x24 &   (export DISPLAY=:99)
    google-chrome-stable --user-data-dir=/data/chrome-profile --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 --window-size=1366,900 --no-first-run --no-default-browser-check --password-store=basic &
    x11vnc -display :99 -rfbport 5900 -localhost -forever -shared -rfbauth /data/.vncpass &
    websockify --web=/usr/share/novnc 6080 localhost:5900 &
  Phone opens http://<box-lan-ip>:6080/vnc.html and sees/taps the live browser.
- Python attach (replaces Browser.start's persistent branch):
    self._browser = self._pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
    self.context = self._browser.contexts[0]            # the persistent default context — MUST reuse this
    self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
    self.context.set_default_timeout(...)
- Screenshots: page.screenshot() works unchanged over CDP (even for an occluded/background tab — Chrome renders offscreen). Keep it for your dashboard step-timeline/audit log (type="jpeg", quality=60, full_page=False). Use noVNC for the live/interactive pane and screenshots for the recorded history. Optionally CDP Page.startScreencast for lower-latency streaming, but noVNC already covers "watch + tap," so don't build screencast first.
- Keep save_state()/storage_state() working: context.storage_state(path=...) still functions over CDP, but it's now a backup — Chrome's own profile dir is the real source of truth, so persist /data/chrome-profile on a Docker volume.

**Alternatives:** (1) Keep launch_persistent_context + add Xvfb/VNC. Simplest diff from today's code and the profile still persists, BUT it keeps navigator.webdriver=true and the browser dies with the script — rejected for an always-on appliance. (2) Screenshot-polling only (no VNC): cheap, but the human can only LOOK, not tap — they can't actually solve the CAPTCHA/2FA, which is the whole point. Use screenshots to supplement, not replace, VNC. (3) CDP Page.startScreencast streamed into the dashboard instead of VNC: lower latency and prettier, but you then have to build input-injection (mouse/keyboard back-channel) yourself; noVNC gives bidirectional interaction out of the box. Build it later only if VNC feels laggy. (4) Cloud VPS deployment: rejected — datacenter IP is the single biggest bot-detection trigger. The box must sit on the user's home LAN (residential IP), which also matches the "same WiFi phone link" requirement.

**Risks:** See the risks field above (duplicated here because the schema requires it): the load-bearing ones are — reuse contexts[0] not new_context() over CDP; bind 9222 to localhost only and put a password on VNC; single-owner profile lock forces the two concurrent sessions to share one CDP endpoint or use separate profiles; residential IP (home LAN) is mandatory; and self-launched headful Chrome reduces but does not eliminate Cloudflare/2FA challenges — the human still taps those from the phone.

**Decisions for user:** 1. Real Google Chrome (recommended, better fingerprint) vs bundled Chromium (one less install) — recommend Chrome. 2. Live interactive VNC/noVNC (human can actually solve walls) vs screenshot-only timeline (look but can't act) — recommend noVNC as primary, screenshots as the audit log. 3. Confirm the box runs on your home LAN (residential IP), not a cloud VPS — this is non-negotiable for getting past bot checks AND for the phone-on-same-WiFi link. 4. Single shared Chrome for both concurrent appliers (needs serialization in the coordination store) vs a second Chrome+profile+port for the other session — pick based on whether they ever need to apply truly in parallel. 5. Accept storing the auto-login password + the VNC password on the box: convenient, but anyone with LAN access + the VNC password reaches live logged-in Gmail/job sessions — gate noVNC behind a password at minimum.

**Tools/libs:** google-chrome-stable (real Chrome, not bundled Chromium); mcr.microsoft.com/playwright/python base image (for deps + the maintained seccomp profile); Xvfb (virtual display); x11vnc + websockify + noVNC (phone-friendly live view + tap, served over plain HTTP — works in mobile Safari/Chrome, no app); Playwright sync_api chromium.connect_over_cdp; dumb-init/tini or a 10-line entrypoint as PID 1 to supervise the 4 background processes; Docker named volume mounted at /data for the chrome-profile. Avoid: headless-shell, puppeteer-based stealth stacks, and new_context() on a CDP connection.


## phone-live-control-ux

**Recommendation:** SHORT ANSWER: Do NOT build the human-tap step as "the user solves the CAPTCHA/login inside a remote desktop view of the bot's Chrome." A phone pinch-zooming a 1366x900 noVNC canvas to tap a Cloudflare Turnstile checkbox is technically possible but miserable, and worse, it often FAILS the challenge because the remote browser still has the datacenter-IP / automation fingerprint the challenge is scoring. You end up with a laggy, fiddly UI that still gets blocked. Split the problem into two different UX patterns depending on what the wall is.

RECOMMENDED ARCHITECTURE — "handoff, not remote-control":

1) DEFAULT PATTERN = "typed answer / tap-to-confirm card," NOT a live screen. For 80% of walls (OTP code, 2FA code, consent/declaration checkbox, "is this answer OK?", final submit), the phone never touches the remote browser at all. The bot (Playwright, running headful on the host) detects the wall, screenshots the relevant element, and pushes a card to a local mobile web dashboard. The card shows: a cropped screenshot of exactly the field/question, a plain-text prompt ("Enter the 6-digit code from your email", "Tick to confirm you consent", "Approve this answer: <text>"), and native mobile inputs — a numeric keypad field for OTP, a big Done/Approve button for ticks. The human types the code or taps Approve ON THE PHONE'S OWN KEYBOARD; the host-side Playwright code types it into the real browser. This is the "collect the tick, then apply" model and it is by far the best mobile UX: native keyboard, no zoom, no latency on input, works over cellular. gmail_otp.py already automates most OTP reads, so this card is the fallback when auto-read misses.

2) ESCAPE-HATCH PATTERN = live view, ONLY for interactive CAPTCHA (image-grid / Turnstile / hCaptcha) and first-time logins where the human genuinely must interact with the page itself. Here you DO need pixels on the phone. Use noVNC, but tuned hard for mobile, and accept it is a rescue tool, not the main flow.

Concrete stack for the live view:
- Server side: x11vnc attached to the existing headful Chrome's X display (or run Chrome inside a container with Xvfb + a window manager), fronted by websockify + noVNC served from your FastAPI/Flask dashboard. Prefer TigerVNC/x11vnc with `-ncache 0` and tight/zrle encoding; it is lighter than full RDP for one window.
- BETTER THAN RAW noVNC for touch: KasmVNC (fork of TigerVNC/noVNC) — it has a far better touch/gesture layer, built-in web client, adjustable quality/scaling, and handles mobile pinch-zoom and on-screen keyboard much more gracefully than stock noVNC. This is my specific recommendation if you keep a live view at all.
- Scaling: serve the view at a phone-friendly size. Either resize the Chrome window/Xvfb to a portrait-ish resolution (e.g. 800x1280) for the moments you hand off, or use noVNC/KasmVNC "remote resize"/scaling-to-fit so the whole page fits the phone width with no horizontal pan. Do NOT leave it at 1366x900 and make the user pan.
- Latency: on same-WiFi LAN this is fine (tens of ms); the pain is bandwidth/encoding, not RTT. Cap framerate, use a lossless-ish tight encoding for text. A CAPTCHA grid is static, so even 5-10 fps is plenty.
- Touch mapping: the real gotcha is that VNC sends mouse events; a tap maps to click, but drag-to-scroll inside the page vs. drag-to-pan-the-canvas conflict. KasmVNC's gesture config handles this; stock noVNC does not well. Give the user explicit on-screen buttons for scroll-up/down and a zoom toggle rather than relying on gesture guessing.

3) Push/attention: the phone must know a wall appeared without the user staring at the screen. Use Web Push (service worker + VAPID) from the local dashboard, or simplest: a persistent WebSocket that buzzes + plays a sound + shows a badge when a wall opens. Add a one-line "what site / what step" so the user knows context before tapping in.

**Alternatives:** - Full remote-desktop (Apache Guacamole, RDP via xrdp): rejected — heavy to run, and no better than KasmVNC for a single-browser handoff; more to secure.
- "Just run everything headless and let the phone solve CAPTCHAs via VNC": rejected — headless + datacenter IP is instant-blocked (already observed on JLL Workday); the live view inherits the block.
- Third-party CAPTCHA-solving services (2captcha/anti-captcha): out of scope for this dimension and ethically/ToS-dubious for the user's own accounts; the user explicitly wants a human to tap walls, so lean into that with good card UX instead.
- Streaming the browser via WebRTC (e.g. Neko, screenshare of a container): lower latency and better video than VNC, but heavier to stand up and still inherits the fingerprint problem; only worth it if the user wants a polished always-on shared browser later. KasmVNC is the pragmatic middle.
- Chrome DevTools Protocol screencast pushed to the dashboard + translating phone taps back to CDP Input.dispatchMouseEvent: a lighter, more controllable "live view" than VNC that reuses the Playwright CDP session (no X11/VNC stack at all), and lets you overlay your own zoom/scroll buttons. Rejected as default only because it's more custom code; worth considering if KasmVNC's touch handling disappoints.

**Risks:** See risks field above — primary risk is that a human solving the challenge inside the remote browser doesn't fix IP/fingerprint, so the tap can be wasted; secondary risks are mobile VNC clumsiness for typing, and exposing a logged-in browser on the LAN.

**Decisions for user:** 1) Where does the browser actually run? This dimension's success hinges on it. If it stays in Docker on a datacenter IP, the live-view CAPTCHA step will often fail regardless of UX quality — accept that, or move the browser to the user's own machine/residential IP for the hard sites. This is the single most important call.
2) Keep a live-view escape hatch at all, or go card-only? Card-only (native inputs + Approve) is dramatically better UX and covers OTP/2FA/consent/submit. Live view is only needed for interactive image CAPTCHAs. Decide if image-CAPTCHA sites are worth the KasmVNC complexity or whether those sites are simply dropped to "skip / do manually later."
3) Transport security: raw LAN URL+token (simple) vs Tailscale tailnet (safer, tiny setup). Given the browser holds Gmail/account logins, recommend Tailscale.

**Tools/libs:** KasmVNC (strongly preferred over stock noVNC for mobile touch/scaling) OR noVNC + websockify + x11vnc/TigerVNC + Xvfb if you want the lightest/most DIY path. FastAPI (or Flask) + Jinja for the dashboard, served on LAN; WebSocket (starlette/websockets) for live wall notifications; Web Push (pywebpush + VAPID) for background buzz. Tailwind or plain CSS for big-touch-target cards. Playwright already present does the actual typing/clicking on the host. For the cropped-element screenshots in cards: Playwright element.screenshot(). Do NOT reach for Guacamole (heavy Java/guacd stack, overkill for one browser) or TeamViewer/VNC apps that need an app install — keep it browser-based so the phone just opens a local URL.


## antibot-landscape

**Recommendation:** Treat the target sites as three tiers and architect the whole bot around that tiering, not around "autonomy everywhere."

TIER A — Hard walls, human-in-the-loop is mandatory (do NOT try to auto-pass):
- Workday (myworkdayjobs.com): behind Cloudflare/Akamai + its own account system. We already confirmed the Cloudflare "verify you are human" wall on JLL. Every employer is a separate Workday tenant with its own login/account-create/email-verify flow. This is the single biggest time sink. Realistic design: human passes the Cloudflare interstitial + login/CAPTCHA on their phone; once inside the authenticated multi-step form, the DOM is plain HTML (text inputs, selects, radio "My Experience" questions) and the brain CAN fill it. So Workday = human taps the wall, bot fills the long form, human does final review/submit.
- LinkedIn Easy Apply: aggressive behavioral + device fingerprinting, challenge pages, and account-ban risk if automated. Honestly: do not automate the LinkedIn session itself. Highest account-suspension risk of all targets. Treat LinkedIn as search/discovery only (or fully manual), never as an auto-fill-and-submit target.
- Indeed: protected by Cloudflare Turnstile + its own anti-bot; Indeed Apply embeds screening questions. Frequent CAPTCHA. Human-passes-wall model only.
- Naukri: Cloudflare + account login; India-centric, somewhat lighter than Indeed but still challenges datacenter IPs. Human login, then bot can fill.
- Amazon Jobs: DataDome/Cloudflare-grade protection, among the hardest. Assume every session hits a wall; human-in-loop only, low success expectation.

TIER B — ATS form hosts, mostly fillable once a human starts the session:
- Greenhouse (boards.greenhouse.io / job-boards.greenhouse.io): the sweet spot. Standard HTML forms the form_filler already handles well. BUT Greenhouse runs reCAPTCHA on submit and, at stricter spam settings, requires email verification before submit (confirmed in Greenhouse's own docs). So: bot fills everything, human solves reCAPTCHA + clicks submit. The gmail_otp reader already covers the email-verify step.
- Lever (jobs.lever.co): clean, predictable HTML forms, generally lighter protection than Greenhouse. Best automation candidate. Bot fills; human only needed if a CAPTCHA appears on submit.
- Ashby (jobs.ashbyhq.com): modern React SPA. No published hard anti-bot stack, but it is JS-rendered and uses dynamic field IDs, so selectors must key off labels/aria, not ids. Fillable; may show a Cloudflare Turnstile on submit. Good candidate.

TIER C — Direct employer career sites: case-by-case; many are Greenhouse/Lever/Ashby/Workday under the hood (detect by URL/network calls and route to the right adapter).

CONCRETE STANCE: Build for Greenhouse + Lever + Ashby as the autonomous core (bot fills 90%, human taps submit/CAPTCHA). Treat Workday/Indeed/Naukri as "human opens + passes wall, bot fills the authenticated form." Treat LinkedIn + Amazon as discovery-or-manual only. This matches the user's already-observed reality.

ANTI-DETECTION APPROACH (keep it minimal and honest): Do NOT invest in a CAPTCHA-solving / stealth arms race — the Zapply team tried exactly this on Greenhouse/Lever with Playwright, found captcha-solving unreliable, and pivoted to official APIs. Instead:
1. Keep the existing persistent HEADFUL Chrome profile (real user-data-dir, real cookies/logins persist). This is the single most effective measure and you already have it.
2. Add playwright stealth patches to reduce the cheap tells: navigator.webdriver, CDP leaks. Use patchright (a drop-in patched Playwright) or rebrowser-patches rather than the stale puppeteer-extra-stealth. These remove easy signals but will NOT beat DataDome/Cloudflare behavioral scoring — that is why the human taps the wall.
3. Run on the user's RESIDENTIAL IP, not datacenter/Docker-NAT'd cloud IP. This is critical: datacenter IP = instant block per the user's own observation. In Docker, use host networking so traffic exits the home residential IP; do NOT add datacenter proxies.
4. Human-like pacing: small randomized delays, real typing via Playwright's fill/type, scroll-into-view before interacting. Cheap, helps behavioral scoring marginally.

The "wall detector" is the key component to build: after each navigation, classify the page as (clear | cloudflare-interstitial | turnstile/recaptcha | login-required | 2FA/OTP | consent-tick) and, on anything but "clear," pause and surface the live browser to the phone dashboard for the human tap. That classifier is what makes "collect the tick, then apply" work.

**Alternatives:** - Full stealth arms race (camoufox/undetected configs + 2captcha): rejected — unreliable against behavioral scoring, high maintenance, ToS/ethics issues, and the Zapply precedent shows it fails on exactly Greenhouse/Lever.
- Official ATS APIs (Greenhouse/Lever Postings APIs): great for job DISCOVERY/search, but they are employer-side ingest APIs — there is no candidate-side public "submit my application" API, so they cannot replace form-filling. Use them only to find/enumerate jobs, then fill the public form.
- Cloud/VPS hosting: rejected for the browser — datacenter IP = instant block. The dashboard can be cloud-hosted, but the browser must run on the home residential connection.
- Residential proxy services: rejected — pay-per-GB, flagged by the same vendors, and unnecessary since the user already has a home residential IP.

**Risks:** - Account suspension is the biggest real risk, concentrated on LinkedIn (and to a lesser degree Indeed/Amazon). Automating a logged-in LinkedIn session risks a permanent ban of the user's PERSONAL account. Strong recommendation: never auto-drive LinkedIn's authenticated session.
- Anti-bot is probabilistic behavioral scoring now (Cloudflare/DataDome/Akamai score from first byte, with Playwright-specific signals), not a one-time checkbox. No stealth config reliably beats it headless on a datacenter IP. Any promise of "full autonomy on Workday/Indeed/Amazon" is false — budget for the human tap on every one of those.
- CAPTCHA-solving is a dead end here (unreliable per the Zapply case, plus ToS/ethics concerns). Design around human-solves, not auto-solves.
- Docker worsens detection (NAT'd/datacenter-looking egress, container fingerprints). If Dockerized, --network=host + the real residential IP is mandatory; otherwise expect near-100% blocks.
- Stealth patches are a maintenance treadmill — vendors patch tells continually (DataDome explicitly tracks Playwright). Keep the stealth surface small so you are not chasing it.
- ToS: automated submission technically violates several platforms' terms even for personal use. Keeping a human at the submit button (which the user wants anyway) materially reduces both detection and ToS exposure.
- Ashby/Workday use dynamic field ids — selectors must key on visible labels/aria-label, or adapters will silently mis-fill.

**Decisions for user:** 1. LinkedIn: confirm you accept LinkedIn as discovery-only / manual-apply (recommended), OR knowingly accept personal-account ban risk for Easy Apply automation. Strongly advise the former.
2. Residential IP vs Docker: if you insist on Docker, you must run it on the home machine with host networking (home IP). Are you OK NOT using any cloud VPS / datacenter proxy? (Required for this to work at all.)
3. Stealth level: minimal patches only (patchright + residential IP + human taps walls) — confirm you do NOT want a CAPTCHA-solver integration (I recommend against it).
4. Auto-login with stored password: acceptable on Tier B (Greenhouse/Lever/Ashby) and Tier A tenants IF stored encrypted (OS keyring / age-encrypted file, never plaintext). Flagging the tradeoff: storing site passwords raises blast radius if the box is compromised — recommend keyring-backed storage and excluding any high-value account.

**Tools/libs:** patchright (patched Playwright drop-in) OR rebrowser-patches — to strip navigator.webdriver/CDP tells; avoid the outdated puppeteer-extra-stealth. Keep Playwright persistent_context with the existing headful user-data-dir. Docker: run with --network=host so egress is the home residential IP (no datacenter proxy). Wall classification: a small heuristic on page content/network — detect Cloudflare (cf-chl, challenges.cloudflare.com, "verify you are human"), Turnstile (iframe src cf turnstile), reCAPTCHA (google.com/recaptcha, grecaptcha), Workday tenant login. For routing Tier C: inspect network requests / DOM to detect the underlying ATS (greenhouse/lever/ashby/workday) and dispatch to the matching existing adapter. Do NOT add 2captcha/anti-captcha solving services — unreliable here and raises ToS/ethics flags.


## ip-reputation

**Recommendation:** Run everything out of the home residential IP, headful, on the host network. For a personal job applier this is the single highest-leverage decision and it is free.

Why: Cloudflare's first-pass checks key heavily off the IP's ASN. A residential ISP ASN (your home line) is treated as ordinary traffic; datacenter ASNs are in maintained blocklists and get flagged instantly. That is exactly what you already observed on JLL Workday. Your home IP is an aged, single-user, real residential address — the best IP reputation you can possibly present, better than anything you can buy.

Critical reframe on Docker: Docker is NOT the IP problem. A container on your home machine with `network_mode: host` (or default bridge + NAT) egresses from the same home residential IP as the host. What makes "Docker worse" in practice is the correlated signals that usually ride along with it — headless Chrome, a server/VPS datacenter IP, a Linux server fingerprint, no GPU, missing fonts, clean/empty browser profile. So: keep Docker if you want it, but (a) run it on the home box, (b) use host networking, (c) keep the existing persistent HEADFUL Chrome profile (you already have this), (d) do not deploy to any cloud/VPS. The IP stays clean; you only have to manage fingerprint + behavior, which other dimensions own.

Volume math makes proxies pointless here: a personal search is ~5–40 applications/day across a handful of domains. That is nowhere near a rate that would get a residential IP throttled if you pace human-like (the real risk is per-account/behavioral, not IP-volume). Residential proxy infrastructure exists to solve SCALE (thousands of requests, many identities). You have neither problem, so you get all the cost/risk and none of the benefit.

Do NOT buy residential proxies. Three independent reasons: (1) Effectiveness — Cloudflare now ships an ML model that specifically fingerprints residential-proxy traffic and pins bot score to 29 on a match; a bought residential IP does not read as "clean residential," it reads as "proxied residential," which is often worse than your own home IP. (2) Shared reputation — rotating/pooled residential IPs carry whatever abuse the pool's other users generated; you inherit their bans. (3) You already have the best IP for free. If you ever truly get soft-blocked on your home IP, the correct cheap fallback is tethering to your phone's mobile data (a real mobile-carrier CGNAT IP, also excellent reputation) — not a proxy.

Concrete stance to implement: compose with `network_mode: host`; a startup self-check that curls `https://ipinfo.io/json` and ASSERTS the egress ASN is your residential ISP (abort loudly if it ever resolves to a datacenter/VPN ASN — catches accidental VPN or cloud deploy); keep the human-in-the-loop walls (CAPTCHA/2FA) since even a perfect IP won't make you fully invisible.

**Alternatives:** - Residential/ISP proxies ($1–10/GB, ~$1–1.8/GB budget tier): rejected — worse reputation than your own home IP (ML-flagged as proxied), inherited pool bans, tainted sourcing, and solves a scale problem you don't have.
- Datacenter proxies (cheapest): rejected outright — this is exactly the datacenter-ASN signal that already blocked you.
- Consumer VPN: rejected — egresses from known VPN/hosting ranges, often worse than bare datacenter.
- Cloud/VPS deploy with any proxy: rejected — compounds datacenter fingerprint; the whole point is to look like one ordinary human at home.
- Phone mobile tethering: accepted as the ONLY fallback if the home IP is ever soft-blocked (real carrier IP, clean, no third party, free).

**Risks:** - Home IP getting soft-flagged would also affect your own normal browsing of that site from home. Mitigated by low volume + human-in-loop + honest pacing; realistically minor for a personal search. Fallback = phone tether.
- CGNAT: many ISPs put you behind shared carrier-grade NAT, so your "home IP" is shared with neighbors. Usually fine (still residential ASN), but a neighbor's abuse could occasionally cause a shared-IP CAPTCHA. Nothing to do but retry / tether.
- Accidental reputation loss is the real failure mode: if someone later deploys this to a cloud VM or flips on a VPN, IP reputation silently collapses. The startup ASN-assert guard is the guardrail — make it hard-fail, not a warning.
- IP reputation is necessary but NOT sufficient. Cloudflare's own data (4 of 5 residential-proxy-range requests are legit) shows IP is one signal among TLS/JA3, browser fingerprint, and behavior. A clean home IP + bad headless fingerprint still gets blocked. So this dimension cannot be "solved" in isolation.
- Ethics/ToS of the proxy route (the reason to avoid it): residential proxy pools frequently source IPs from malware-infected or unwitting devices — in Jan 2026 Google's threat-intel team tied several residential-proxy brands to the IPIDEA network, and the FBI seized NetNut domains in Jul 2026. Routing your personal job applications through someone else's compromised home connection is both legally murky and ethically bad, and contradicts the project's "legitimate personal use" framing. Your own IP has none of this baggage.

**Decisions for user:** 1. Confirm the whole system runs on your home machine/network and is never deployed to a cloud VM or run behind a VPN. (Recommended: yes.)
2. Approve the "no paid proxies" stance — you save money and get a better IP. (Recommended: yes.)
3. Decide the fallback: are you OK tethering your phone's mobile data on the rare occasion the home IP gets a shared-IP CAPTCHA? (Recommended: yes; it's the clean option.)
4. Approve adding a hard-fail startup check that aborts the bot if the egress ASN is ever a datacenter/VPN rather than your residential ISP. (Recommended: yes — cheap insurance against silent reputation loss.)

**Tools/libs:** - `docker compose` with `network_mode: host` (Linux host; you are on Fedora so this works natively, unlike Docker Desktop on Mac/Win).
- Startup egress-IP guard: `curl -s https://ipinfo.io/json` (free, no key for low volume) or ip-api.com; parse `org`/`asn` and fail-fast if it is a hosting/datacenter ASN. ipinfo's privacy/VPN detection flags are useful here.
- Phone USB/WiFi tethering as the only sanctioned fallback IP (mobile carrier IP, clean reputation, no third party).
- AVOID: Bright Data / Oxylabs / Smartproxy / DataImpulse / NodeMaven / NetNut / IPIDEA-linked residential pools, and consumer VPNs (NordVPN/Mullvad etc. egress from flagged ranges).


## legitimate-stealth

**Recommendation:** THE CORE LINE (personal use): You may make an honest automated browser look like what it actually is — one real person, on one real machine, using one real browser profile, acting at human pace. You may NOT manufacture a false identity for that session: no forged/randomized fingerprints, no residential-proxy rotation, no third-party CAPTCHA-solving services, no headless-detection patches whose only purpose is to lie about being automated. The test: "Would I be comfortable if the site's anti-abuse team saw exactly what I'm doing?" Persistent real profile + human delays = yes. Fingerprint farm + solver API = no. For a legitimate personal job search, everything you NEED sits on the "yes" side.

WHAT TO USE (and you already have most of it):
1. Persistent, headful, REAL Chrome profile — keep `launch_persistent_context` with a real `channel="chrome"` (add this; it launches installed Google Chrome, not bundled Chromium — bundled Chromium ships a Chromium-branded UA + Headless hints that trip detection). This is your single biggest legitimate lever. Cookies, localStorage, and a warmed TLS/JA3 fingerprint persist, so after one human-solved challenge per site you usually sail through.
2. Non-headless, always. Headless=new still leaks (no plugins, headless UA token, WebGL quirks). Keep `headless: false` as a hard default; refuse to flip it for "unattended" runs on protected sites.
3. Real User-Agent matching the installed Chrome version — DON'T hand-set `user_agent` to a stale string (a UA claiming Chrome 120 on a browser that is Chrome 141 is MORE detectable than leaving it native). Set it to null and let the real profile emit its own, OR read the actual version. Drop the `user_agent` config override unless it exactly matches the running build.
4. Human-paced behavior: keep `slow_mo` modest (150–400ms), add randomized think-time between fields (e.g. `random.uniform(0.4, 1.5)s`), type into fields with `page.type(..., delay=random 40-120ms)` instead of instant `fill()` for visible text fields (keep `fill()` for the password path in `type_secret` — speed there is fine and it's code-typed anyway), and scroll an element into view before interacting. This is "legitimate" because a real human is in fact driving this; you're just not firing events at 0ms.
5. `--disable-blink-features=AutomationControlled` — KEEP. It only removes the `navigator.webdriver=true` flag that Playwright sets; it doesn't fabricate anything false, it stops advertising "I am webdriver." Borderline-but-defensible for personal use.
6. Your human-loop wall-tapping is the real anti-detection strategy. `wait_past_bot_check` is correct and should be the ONLY way CAPTCHAs/Turnstile get solved. Make that explicit in config: `captcha_policy: human_only` with no code path that calls a solver.

WHERE I'D DRAW IT re: the lightweight stealth libraries — `playwright-stealth` / `playwright_stealth`: these are a GREY ZONE. Their useful 20% (consistent navigator props, WebGL vendor sanity, chrome.runtime presence) overlaps "don't trip on trivially-fixed Chromium tells." Their harmful 80% is fingerprint spoofing. MY CALL: do NOT add `playwright-stealth` as a dependency. Using real Chrome (channel="chrome") + persistent profile gives you authentic versions of everything playwright-stealth tries to fake, without the fakery and without a fragile, frequently-broken dependency. Real > spoofed.

**Alternatives:** - `playwright-stealth` library: rejected. Its value is making Chromium lie convincingly; a real Chrome profile tells the truth and achieves the same pass rate without a fragile dependency that breaks on Chrome updates and drifts toward the spoofing side of the line.
- `undetected-chromedriver` / `nodriver` / SeleniumBase UC mode: rejected. Same spoofing philosophy, Selenium-based (you're on Playwright), and purpose-built to defeat detection rather than be honest. Overkill and over-the-line for one person's job search.
- Full headless with patched fingerprints: rejected — this is exactly the evasion the user said NOT to build, and it's also less effective than just showing a real window.
- CAPTCHA solver services (2Captcha etc.): rejected on principle — this is THE line. Human-taps-the-wall from the phone is the designed flow and the ethical one.
- Residential proxies: rejected — identity laundering, and unnecessary when running on the user's own home WiFi.
- Containerized browser with Xvfb + fake GPU strings: rejected — spoofing the renderer is the same lie as fingerprint farms, just hand-rolled; the honest alternative (host browser) is also more effective.

**Risks:** 1. DOCKER IS THE CENTRAL CONTRADICTION. The project goal is "Dockerized always-on," but the observed reality (correctly noted: Docker makes bot-detection WORSE) is fundamentally at odds with "real persistent Chrome profile on a real desktop." A container has no real GPU (software WebGL → SwViz/SwiftShader renderer string = a known bot tell), a Linux server UA, no desktop, and usually a datacenter IP. YOU CANNOT legitimately stealth your way out of this — the honest fix is NOT to spoof the GPU/IP, it's to run the browser on the user's REAL machine. DECISION FORCED (see decisions): the Docker container should orchestrate (dashboard, queue, brain, state store) but the BROWSER should run on the host, either via host networking to a real Chrome, or via Playwright connecting over CDP to a Chrome the user launches on their desktop/phone-adjacent machine. Containerizing the browser itself defeats the only legitimate anti-detection you have.
2. Residential IP, not datacenter. Even outside Docker, if this box is on a VPS/datacenter IP, Cloudflare scores you badly before fingerprinting even starts. Running on the user's home WiFi (which the phone-dashboard premise already implies) is both the legitimate choice and the effective one. If it's on a cloud VM, that's your worst detection factor and no stealth fixes it.
3. Stale UA override is actively harmful — a mismatched UA is more detectable than none. The existing `user_agent` config knob is a footgun; audit it.
4. `slow_mo` applies to ALL actions including the password path; very high slow_mo makes `type_secret` sluggish. Prefer targeted per-field randomization over a large global slow_mo.
5. Scope creep risk: once auto-login/account-creation/forgot-password land (now requested), the temptation to "just add a solver so it doesn't pause" will be strong. That single addition flips the whole system from legitimate-personal-use to ToS-violating automation-at-scale tooling. Guard it: no solver dependency in the tree, ever.
6. Legitimacy framing: ToS of LinkedIn/Indeed/Naukri generally prohibit automated access regardless of intent. "Legitimate personal use" is an ethical/risk judgment (one human, own job search, own accounts, human-paced, human-solves-walls), NOT a ToS exemption. The realistic worst case is account suspension, not legal action — but the user should know auto-login especially raises suspension risk on LinkedIn.

**Decisions for user:** 1. BROWSER LOCATION (must decide, blocks the architecture): Run the browser inside Docker (convenient, but you've already proven it gets blocked and no legitimate measure fixes the container GPU/UA/IP tells) vs. run Chrome on the host/home-network machine with the container connecting to it over CDP (`playwright.chromium.connect_over_cdp`). I strongly recommend host-browser + containerized-everything-else. Pick this before building further.
2. NETWORK: Confirm the machine runs on home residential WiFi, not a VPS/datacenter IP. If it's a cloud box, accept that protected sites (Workday/LinkedIn/Amazon) will wall you constantly and the phone-tap flow becomes the primary path, not the fallback.
3. AUTO-LOGIN SECURITY TRADEOFF (now requested): Storing site passwords to auto-login means plaintext-equivalent credentials at rest on the box. Decide: (a) OS keyring via Python `keyring` lib (recommended — uses the desktop secret store, not a file), vs (b) age/gpg-encrypted file unlocked per session, vs (c) keep the current "human types password" default and only auto-fill the non-secret fields. Also decide whether auto-login is enabled per-site (I'd enable it for low-risk ATS like Greenhouse/Lever and keep LinkedIn human-only, since LinkedIn auto-login most raises suspension risk).
4. Confirm the hard no-solver / no-proxy / no-fingerprint-spoofing policy as a written project rule so a future session (including the parallel Claude) doesn't "optimize" it in.

**Tools/libs:** KEEP: Playwright `launch_persistent_context`, `--disable-blink-features=AutomationControlled`. ADD: `channel="chrome"` to launch args (use installed Google Chrome, not bundled Chromium — the single highest-value change). ADD per-field randomized delays via Python `random` and `page.type(delay=...)`. DO NOT ADD: `playwright-stealth`/`undetected-chromedriver`/`nodriver` (spoofing, redundant with a real profile, and a maintenance liability); 2Captcha / Anti-Captcha / CapMonster / DeathByCaptcha (paid CAPTCHA-solving = terms violation and the hard line); residential/rotating proxy providers (Bright Data, Oxylabs, etc. — identity laundering); fingerprint-injection tools (Kameleo, Multilogin, GoLogin, fingerprint farms). Config additions: `captcha_policy: human_only`, keep `headless: false` as an enforced default, drop/align the `user_agent` override.


## ats-search-apis — public programmatic job search via ATS board APIs (Greenhouse, Lever, Ashby, Workday CxS)

**Recommendation:** Build the search layer around per-ATS public board APIs, NOT around aggregators (LinkedIn/Indeed/Naukri). These are the walls you already confirmed; the ATS APIs below are mostly open, keyless, JSON, and return canonical apply URLs the applicator can hand straight to the browser. Implement one `discovery/` module per ATS behind a common interface `search(company_slug, keywords, location) -> [Posting{title, location, url, ats, job_id, department, posted_at}]`.

CONCRETE ENDPOINTS (all read-only, no auth, confirmed current):

1) GREENHOUSE — most reliable. List: `GET https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs?content=true` (content=true embeds HTML descriptions + metadata/questions hints). Single job: `.../jobs/{job_id}`. Departments/offices: `.../departments`, `.../offices`. No keyword/location query params server-side — you fetch the whole board (usually tens to low-hundreds of postings) and filter client-side. `board_token` = the slug in `boards.greenhouse.io/{slug}` or `job_boards.greenhouse.io/{slug}`. Apply URL is in each job's `absolute_url`. Application POST needs Basic Auth (board-token-scoped key) — you will NOT have that, so apply via the browser adapter you already built, not the API.

2) LEVER — `GET https://api.lever.co/v0/postings/{company}?mode=json` returns a JSON array of all live postings; `&limit=`/`&offset=` paginate, and it DOES accept server-side filters: `?location=`, `?team=`, `?commitment=`, `?department=`. Each posting has `hostedUrl` (the apply page) and `applyUrl`. `{company}` = slug in `jobs.lever.co/{company}`. Keyless. This is the cleanest to query by location.

3) ASHBY — `GET https://api.ashbyhq.com/posting-api/job-board/{board_name}?includeCompensation=true`. Returns all published postings for the org in one call; `{board_name}` = slug in `jobs.ashbyhq.com/{board_name}`. Keyless, read-only, no server-side keyword/location filter — filter client-side. Each posting has `jobUrl`/`applyUrl` and an `isRemote`/`location` field. Growing fast among startups, worth including.

4) WORKDAY (CxS) — unofficial but works and is how the careers site itself renders. `POST https://{tenant}.{wdN}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs` with JSON body `{"appliedFacets":{}, "limit":20, "offset":0, "searchText":"backend engineer"}`. `searchText` gives you real server-side keyword search; location is via `appliedFacets` whose keys are per-tenant UUIDs (fetch `.../fvg/.../jobs` or read the first response's facet map to translate "Bengaluru" -> UUID). Response has `jobPostings[].externalPath`; the real apply URL = `https://{tenant}.{wdN}.myworkdayjobs.com/{site}{externalPath}`. The `{wdN}` (wd1/wd3/wd5/wd12...) varies per tenant — discover it from the public careers URL. No auth on the search endpoint, but see risks.

ARCHITECTURE: Maintain a small curated `companies.yml` (company -> {ats, slug/tenant, site, wdN}) seeded ~50-150 companies that hire Bengaluru backend/SDE. Nightly cron fans out to all four APIs, normalizes to the `Posting` shape, dedupes, writes to the SAME shared store the other Claude session reads (dedupe key = ats+job_id, plus a fuzzy title+company key to catch the same role cross-posted). The applicator consumes `url` from this store. This gives you honest, structured search WITHOUT touching a single Cloudflare wall — because you hit `api.*`/`boards-api.*` JSON hosts, not the rendered careers SPA.

Use plain `httpx` (async, HTTP/2) with a realistic User-Agent and 1-2 req/s per host. No Playwright needed for discovery — reserve the browser purely for the apply step.

**Alternatives:** - Aggregator APIs (LinkedIn Jobs, Indeed Publisher, Naukri): rejected — no open programmatic search for personal use, behind the exact Cloudflare/login walls already confirmed, and ToS-hostile to scraping. These stay in the human-tap browser lane.
- Third-party scrapers (Apify/RapidAPI actors): rejected as the primary path — they wrap these same free endpoints, add per-1K cost and an external dependency, and send your queries through a third party (privacy). Keep raw endpoints; an actor is only a fallback if you ever need Workday-wide breadth without maintaining tenant lists.
- Playwright-driven search of careers SPAs: rejected for discovery — slow, block-prone in Docker, and unnecessary when a JSON endpoint exists behind the same page. Reserve the browser for apply only.
- Official Greenhouse/Lever partner APIs (Harvest, etc.): rejected — those are employer-side, need per-company API keys you can't get as a candidate.

**Risks:** 1) COVERAGE GAP: These four ATSes cover a large slice of tech/startup hiring but miss big Indian-market employers. Naukri, LinkedIn, Indeed, Amazon jobs, and many enterprises on SuccessFactors/iCIMS/Taleo are NOT reachable this way — exactly the Cloudflare walls you hit. So the API search layer is additive, not total; the phone-tap browser path still carries the gated sites.
2) NO SERVER-SIDE SEARCH on Greenhouse & Ashby: you download the full board and filter locally. Fine per-company, but it means you MUST curate a company list — there is no global "search all Greenhouse for backend Bengaluru" endpoint. Building that list is the real work of this dimension.
3) WORKDAY CxS IS UNOFFICIAL: no Workday SLA, body/facet field names can change, facet UUIDs are per-tenant, and some tenants front even the CxS endpoint with Cloudflare/Akamai or rate-limit datacenter IPs — the same Docker/datacenter-IP block you observed can hit the API host too. Treat Workday discovery as best-effort with retry/backoff and expect occasional 403s; do NOT let a Workday block fail the whole run.
4) RATE-LIMITING / TOS: these are public but meant for careers-page rendering. Keep concurrency low (1-2 rps/host), cache, run nightly not continuously, send an honest generic UA. Aggressive polling risks IP blocks and is against the spirit of ToS even if technically open.
5) APPLY IS STILL GATED: the API gives you the apply URL and sometimes the screening questions, but you cannot submit through these public read endpoints — submission goes through your browser adapter + human-tap flow. Don't let the clean search API create the illusion of end-to-end autonomy.
6) STALENESS: postings can be filled but still listed; mark `posted_at`/first-seen and de-prioritize stale ones.

**Decisions for user:** 1) Seed company list: Do you want me to hand-curate ~50-150 Bengaluru-relevant companies across Greenhouse/Lever/Ashby/Workday (higher precision, manual upkeep), or also pull a broad Workday-wide index for volume (more noise, more blocks)? Recommend curated-first.
2) Include Workday CxS now or defer? It is the highest-value for enterprises but the least stable and most block-prone. Recommend: include but make it fail-soft and off the critical path.
3) Dedupe authority with the other live Claude session: confirm the shared-store schema and key (I propose ats+job_id primary, fuzzy company+title secondary) so neither session double-applies.

**Tools/libs:** httpx (async + HTTP/2, better than requests here); your existing Playwright browser ONLY for the apply step, never for discovery; a `companies.yml` seed list; rapidfuzz for cross-ATS dedupe; the existing shared store for coordination with the other session. No paid API needed. AVOID Apify/RapidAPI wrappers — they just re-sell these same free endpoints and add cost + a dependency; the raw endpoints are trivial. If you later want breadth without maintaining company lists, a single aggregator worth knowing is a Workday-wide index, but keep it optional.


## aggregator-search (job discovery across LinkedIn / Naukri / Indeed)

**Recommendation:** Split "discovery" from "application" and solve them with completely different tools. Do NOT scrape LinkedIn/Indeed/Naukri search result pages to find listings — use aggregator APIs for discovery, then hand only the final apply URL to the existing Playwright + human-in-loop apply flow.

CONCRETE DISCOVERY STACK (build a new `src/discovery/` module with a pluggable `Source` interface returning normalized `JobLead{title, company, location, url, source, posted_at, remote, jd_text}`):

1. JSearch (OpenWeb Ninja) via RapidAPI — PRIMARY. It aggregates Google-for-Jobs results, which in practice includes LinkedIn, Indeed, Naukri and company-site postings for India/Bengaluru. Free Basic tier is ~200 req/month; cheap paid tiers after. Single endpoint `/search?query=backend engineer in Bengaluru&page=1`. This is the single highest-leverage integration for an India-based backend search and gives you de-duped, structured JDs the brain can already parse. Requires a RapidAPI key stored like the other secrets (config).

2. Adzuna official API — SECONDARY / corroboration. Free app_id+app_key, ~1000 calls/month, has a real India endpoint (`https://api.adzuna.com/v1/api/jobs/in/search/1`). Weaker than JSearch for India depth but it's a genuine first-party API (no ToS gray area) with salary data and category filters. Good as a free backfill and to cross-check JSearch coverage.

3. Greenhouse + Lever public job-board JSON — FREE, first-party, zero ban risk. You already have greenhouse/lever adapters. Both expose official public endpoints: `https://boards-api.greenhouse.io/v1/boards/{company}/jobs` and `https://api.lever.co/v0/postings/{company}?mode=json`. Maintain a small curated list of target companies' board tokens; poll these directly. These feed STRAIGHT into your existing apply adapters, so discovery→apply is seamless and fully autonomous (no wall) for those ATSes.

4. USAJOBS API — only if the user wants US-federal roles (free, official). Likely irrelevant for a Bengaluru backend search; include the Source stub but leave disabled.

DO NOT rely on, for discovery: direct LinkedIn/Indeed/Naukri scraping, LinkedIn's APIs (Talent/Job-posting APIs are partner-gated and employer-side; there is no individual job-search API; Easy Apply integration was fully deprecated May 2026), or Indeed's old Publisher API (retired — access now runs through partner-approved Job Sync/Sponsored-Jobs APIs you won't get as an individual). Naukri has no official API and no RSS.

OPERATIONAL DESIGN:
- Run discovery on a schedule (e.g. every few hours), write leads into the SAME shared store used to prevent double-applying (dedupe key = normalized company+title+location, plus canonical URL). This is also how you coordinate with the other live Claude session.
- Discovery is read-only API traffic from Docker — totally safe (no bot detection on APIs). The Cloudflare/CAPTCHA reality only bites at the APPLY step, which stays headful + human-walled. Keep that boundary firm: APIs discover, the browser + phone-tap applies.
- Keep a thin, DISABLED-by-default "direct browser search" fallback for Naukri/LinkedIn that reuses the persistent headful Chrome profile at very low rate (<1 search/min, jitter, only when a human session is already open on the phone) for cases the APIs miss. Treat it as manual-assist, never a batch crawler.

**Alternatives:** - Direct Playwright scraping of each site's search pages: rejected — Cloudflare/CAPTCHA (already confirmed on Workday/JLL), ToS violation, and account-ban risk on LinkedIn; worse from Docker/datacenter IP. Keep only as a disabled low-rate human-present fallback.
- Apify / third-party Naukri+LinkedIn scraper actors: rejected for a standing autonomous system — ongoing cost, still ToS-violating, and brittle when sites change; fine only as a one-off manual experiment, not in the pipeline.
- LinkedIn / Indeed official APIs: rejected — both are partner/employer-gated or retired for individual job-seeker search (Indeed Publisher API retired; LinkedIn has no individual search API, Easy Apply deprecated May 2026).
- RSS feeds: rejected — Indeed's job RSS is effectively gone and Naukri never offered one; no reliable RSS discovery path exists for these three. Greenhouse/Lever JSON is the modern equivalent and is first-party.
- Google for Jobs direct: no official API, so accessed only through JSearch rather than scraping Google SERPs (which is itself bot-detected).

**Risks:** See risks field above (kept here for schema).

**Decisions for user:** 1. Target geography: confirm India/Bengaluru + remote-India is the scope (drives Adzuna `/in/` endpoint and makes USAJOBS irrelevant). 2. Willing to pay? A ~$10-30/mo JSearch tier removes the 200-call ceiling and is the single biggest recall upgrade — approve or stay on free tier with tighter polling. 3. Curated company list: do you want to supply (or have the bot build) a list of ~30-50 target companies' Greenhouse/Lever tokens for the fully-autonomous zero-wall path? 4. Naukri is important to many India seekers but has NO safe API — accept missing some Naukri-exclusive roles, or explicitly opt into the low-rate human-present browser fallback for Naukri despite its ToS/ban risk?

**Tools/libs:** JSearch API (OpenWeb Ninja) on RapidAPI; Adzuna REST API (free app_id/app_key, `/jobs/in/` India endpoint); Greenhouse Boards API (`boards-api.greenhouse.io/v1/boards/{co}/jobs`); Lever postings JSON (`api.lever.co/v0/postings/{co}?mode=json`); USAJOBS API (optional, US-fed only); `httpx` or `requests` for API calls (not Playwright); reuse existing config for API-key storage and the shared dedupe store. Google for Jobs has NO official API — reach it only via JSearch. Avoid: Apify Naukri/LinkedIn scrapers (3rd-party, ToS-violating, costs + ban exposure), LinkedIn Talent/Job-posting APIs (partner-gated), Indeed Publisher API (retired).


## role-matching

**Recommendation:** Use a TWO-STAGE funnel: a cheap deterministic pre-filter in Python that kills ~70-80% of junk for free, then the claude-brain ONLY on survivors to produce a structured fit score. Do NOT send every raw listing to the brain — it is slow (claude CLI is ~5-20s/call via subscription) and you will waste your Claude Max usage budget on roles a regex could reject.

STAGE 1 — deterministic pre-filter (new module src/role_filter.py, pure Python, no LLM, fully unit-testable like the existing 61 tests):
Parse each discovered job into a dataclass RoleCandidate(title, company, location, min_years, max_years, comp_min, comp_max, description, url, source). Then apply hard gates against profile.yaml:
1. Seniority gate (title regex): REJECT if title matches r'(?i)\b(senior|sr\.?|staff|principal|lead|架构|architect|manager|head|director|vp|ii+\b|III|L[4-9])\b' or "SDE-?2/3", "SDE II/III". ACCEPT title match r'(?i)\b(sde|software (dev|engineer)|backend|full.?stack|junior|jr|graduate|new grad|associate|L1|SDE-?1|I\b)\b'. Ambiguous title (no signal) → pass through to Stage 2, don't reject.
2. Experience gate: extract required years from the description with a regex set like r'(\d+)\s*\+?\s*(?:to\s*\d+\s*)?years?', r'(\d+)\s*-\s*(\d+)\s*years?'. Vipul has 1.3 yrs. REJECT if min_years >= 3 (the user's stated wall). Treat 2 as borderline → pass to Stage 2. If no years found → pass to Stage 2 (don't reject on silence).
3. Comp gate: parse "X LPA", "X-Y LPA", "₹X", "X lakhs". Target band 10-15 LPA, but per the user's "apply-without-fit-filtering otherwise" rule, comp is SOFT: only reject if an explicit max is clearly below ~7 LPA or the role is unpaid/intern-only. Never reject for comp being high. Missing comp (the common case in India) → pass.
4. Domain/location sanity: soft, non-rejecting. Flag remote/Bengaluru as bonus, don't reject on location.
Each gate returns (verdict, reason) so logs/dashboard can show WHY a role was dropped — important for the phone dashboard and for the user to tune.

STAGE 2 — claude-brain classifier (reuse src/brain.py backend, add a Brain.score_role() method with its OWN system prompt, separate from the form-filling prompt). Feed it the profile summary + the full JD and demand STRICT JSON:
{"fit_score": 0-100, "seniority_ok": bool, "years_required": int|null, "key_matches": [..], "key_gaps": [..], "dealbreakers": [..], "recommend": "apply"|"skip"|"ask_human", "reason": "<1 sentence>"}
Prompt rules mirror the existing honesty rules: never invent fit; if the JD demands skills Vipul lacks (explicitly note "no voice-AI, no LLM-testing" from honesty_rules), list them as gaps not matches; treat 3+ years hard-required as recommend=skip; borderline (2 yrs, unclear seniority, or a stack mismatch) → recommend=ask_human so it surfaces on the phone rather than auto-applying or auto-dropping.

DECISION POLICY (deterministic, in Python, on top of the score):
- Stage-1 reject → never shown, logged only.
- recommend=apply AND fit_score >= 55 → queue for application.
- recommend=ask_human OR 40 <= fit_score < 55 → "needs tick" lane on the dashboard (human triages on phone).
- recommend=skip OR fit_score < 40 → dropped, logged with reason.
Keep thresholds in settings.yaml (role_matching.min_fit_score, max_required_years, seniority_blocklist) so the user tunes without code changes. Given "apply-without-fit-filtering otherwise", set the default min_fit_score LOW (~50-55), not 70 — the user explicitly wants wide application once seniority/years pass.

DEDUP / COORDINATION (the other live Claude session): role-matching must write a decision record keyed by a canonical job id BEFORE scoring, into the shared store. Canonical key = sha1(normalize(company) + "|" + normalize(title) + "|" + normalize(location)), plus store the source URL. Check-and-claim: if the key exists with status in {scored, queued, applied}, skip. This prevents both sessions from spending brain calls on the same role and prevents double-apply. Cache the fit_score + verdict on that record so a re-encounter of the same JD never re-calls the brain (idempotent, saves subscription usage).

**Alternatives:** - Pure-LLM scoring of every listing (no Stage 1): simpler code, but burns subscription usage and latency on obvious junk, and gives the two sessions nothing cheap to dedup on. Rejected — the deterministic pre-filter is the single biggest efficiency win.
- Pure rules / keyword scoring, no LLM: fully deterministic and free, but can't read nuanced JD prose ("you'll own X, needs deep Y") and will both over- and under-match. Rejected as the sole method; kept as Stage 1.
- Embedding similarity (resume vector vs JD vector, e.g. sentence-transformers / a local model): ranks roles by semantic closeness and is cheap after setup, BUT (a) adds a heavy dependency and a model download into an already bot-detection-sensitive Docker image, (b) similarity != fit — it ignores seniority and required-years, the two things that actually matter here, and (c) it rewards keyword overlap on skills Vipul doesn't have, fighting the honesty rules. Rejected for the primary path; could later rank within the apply queue only.
- A fine-tuned/classifier model: overkill for one user's job search; no training data. Rejected.
- Using opus for scoring: marginally better judgment, not worth the usage cost for a binary-ish classification. Rejected in favor of sonnet.

**Risks:** (see risks field)

**Decisions for user:** 1. Threshold for "apply vs ask_human": the user said "apply-without-fit-filtering otherwise", which argues for a LOW bar (auto-apply at fit>=50, tiny ask_human band). Confirm he wants volume over precision — i.e. is wasting a few applications on weak-fit roles acceptable to avoid missing good ones? I recommend yes given his stated intent.
2. The "2 years required" borderline: strict skip, or treat as apply (he has 1.3)? Many Indian SDE-1 roles say "1-2" or "2+". I recommend treating up to and including 2 as apply-eligible, reserving skip for >=3. Needs his sign-off since it defines the core filter.
3. Scoring model: sonnet (default, cheap/fast) vs opus for the matcher. I recommend sonnet — classification is easy and this preserves Max usage budget. Confirm.
4. Should comp ever reject? He wants 10-15 LPA but "apply otherwise". I recommend comp is display-only / soft-rank, never a hard reject (Indian JDs rarely list comp anyway). Confirm he doesn't want a hard comp floor.
5. Does he want a human-visible "why skipped" log on the dashboard for Stage-1 rejects, or only for the queued/ask_human roles? Logging all rejects costs nothing and lets him tune the blocklist; I recommend showing them.

**Tools/libs:** - src/brain.py (reuse): add score_role() with a dedicated SYSTEM_PROMPT_ROLE; keep backend='auto' (CLI on Max subscription, no API key). Same subprocess claude -p --output-format json pattern already in the codebase. Use cli_model="sonnet" for scoring (cheaper/faster than opus; classification doesn't need opus) — a real cost lever since every survivor costs one call.
- New src/role_filter.py for Stage 1: plain Python + re. No new deps. Unit-test it like the existing suite.
- For years/comp extraction: hand-rolled regex is enough and debuggable; do NOT reach for an NLP lib. Optionally rapidfuzz (pip) for title/skill fuzzy-matching and for the dedup canonicalization, but std difflib.SequenceMatcher avoids a dependency.
- shared store for dedup: whatever the project already uses (a SQLite file or the applications/ dir). SQLite with a UNIQUE index on the canonical key gives you atomic check-and-claim across both sessions for free — strongly prefer it over JSON files to avoid races between the two Claude sessions.
- Reuse profile_store.Profile for the profile summary fed to the brain; build a compact text summary (title, 1.3 yrs, stack list, honesty_rules) once and cache it — don't dump the whole YAML into every prompt.
- models.py: add a RoleCandidate and RoleScore dataclass alongside FormField/FieldAnswer for consistency.


## dedup-coordination

**Recommendation:** Replace the current "one JSON file per attempt" scheme (src/applicator.py:_save_record) with a SINGLE shared SQLite database as the source of truth for dedup AND cross-session coordination. SQLite in WAL mode is the right tool: it is ACID, it is already in the Python 3.14 stdlib (no dependency), it gives you real atomic claims via a UNIQUE index, and two local sessions on the same WiFi/host can hammer the same file safely. Do NOT use the JSON files or an in-memory set for coordination — those are the whole problem.

CONCRETE DESIGN (new module src/jobstore.py, DB at data/jobstore.db):

1) SCHEMA — one `jobs` table keyed by a canonical dedup key:
   CREATE TABLE jobs(
     dedup_key TEXT PRIMARY KEY,        -- the dedup identity, see below
     company   TEXT, title TEXT, platform TEXT, req_id TEXT, url TEXT,
     status    TEXT NOT NULL,           -- state machine, see below
     claimed_by TEXT,                   -- session id, e.g. "cli-A" / "cli-B"
     lease_until REAL,                  -- epoch secs; claim expires if crashed
     attempts  INTEGER DEFAULT 0,
     created_at REAL, updated_at REAL,
     note TEXT
   );
   PLUS a url_seen table (url_norm TEXT PRIMARY KEY -> dedup_key) so a different URL that resolves to the same job still collapses.
   Set PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; on every connection.

2) DEDUP KEY (the core deliverable). Build a canonical key with graceful fallback, most-specific first:
   - PRIMARY: f"{platform}:{company_slug}:{req_id}" when a requisition id is extractable. Req ids are reliably in the URL for the platforms you already have adapters for — e.g. Workday ".../job/Bengaluru-KA/Data-Engineer-1_REQ544992" -> REQ544992; Greenhouse "/jobs/7654321" -> gh:7654321; Lever "/<uuid>" -> the uuid; Naukri "-<jobid>.htm"; LinkedIn "/jobs/view/<id>". Put a `req_id_pattern` regex on each adapter in src/adapters/* (they already encapsulate per-platform knowledge — this is the natural home).
   - FALLBACK when no req id: f"url:{normalize_url(url)}" where normalize strips scheme, www, query string, trailing slash, locale segments (/en-GB/, /en-US/), and tracking params (utm_*, gh_src, src). Record it in url_seen.
   - LAST-RESORT cross-source collapse (same job posted on Greenhouse AND the company site): f"ft:{company_slug}:{title_slug}" where title_slug = lowercase, strip seniority noise words and roman numerals, collapse whitespace. Keep this as a SECONDARY lookup you check before claiming, not the primary key, because it has false positives. Use rapidfuzz (token_set_ratio >= 90) for the company+title comparison rather than exact match — fast, pure-Python wheel, no native pain on 3.14.
   company_slug = lowercase company name, strip Inc/Ltd/Pvt/LLC/Technologies/India, non-alnum -> nothing.

3) ATOMIC CLAIM (coordination between the two live sessions). The claim is a single SQL statement, not a read-then-write:
   - Try: `INSERT INTO jobs(dedup_key,...,status,claimed_by,lease_until,created_at) VALUES(?,...,'claimed',?, now+LEASE, now)`. If it raises IntegrityError, the row exists -> someone already saw this job; SELECT it and decide.
   - To (re)claim an existing row safely, use a conditional UPDATE guarded in the WHERE so only ONE session wins even if both fire at once:
     `UPDATE jobs SET status='claimed', claimed_by=?, lease_until=?, attempts=attempts+1, updated_at=? WHERE dedup_key=? AND (status IN ('new','failed','skipped') OR (status='claimed' AND lease_until < ?))`
     then check cursor.rowcount==1 -> you got it; ==0 -> the other session owns it, skip. Wrap in `with conn:` (implicit BEGIN IMMEDIATE on write) so the UPDATE is serialized by SQLite's write lock.

4) STATUS STATE MACHINE: new -> claimed -> (filling) -> submitted (terminal) | failed (re-claimable) | skipped (re-claimable, with reason) | needs_human (parked, waiting on the phone tick). Only 'submitted' blocks future attempts permanently. 'claimed' blocks OTHER sessions but self-heals via the lease.

5) LEASE / CRASH RECOVERY: lease_until = now + e.g. 1800s, renewed by a heartbeat (UPDATE lease_until) at each form step and across the human-tick wait (bump the lease whenever you park in needs_human so a slow human tap doesn't let the other session steal the job). This is the only safe way to free a lock held by a crashed Docker container or killed CLI — do not use OS file locks (flock) for this; they vanish on crash and give you no audit trail or TTL.

6) WIRING: at the top of Applicator.apply(), compute dedup_key and call store.claim(key, meta); if it returns False, print "already handled by {claimed_by}/{status}" and return early BEFORE opening the browser. On submit, store.mark(key,'submitted'); on exception, store.mark(key,'failed'). Migrate the existing applications/*.json into the DB once at startup (backfill as status='submitted' where submitted==true).

**Alternatives:** - Keep per-file JSON + glob/scan for dedup: rejected — reading 200 files on every job is slow, and there is NO atomic claim, so two sessions race and both apply. This is exactly the bug to kill.
- flock()/fcntl file locks on a lockfile: rejected for the CLAIM semantics — no TTL, lock dies on crash (could be good or bad), no per-job granularity, no record of WHO/WHY/WHEN. Fine only as a belt-and-suspenders mutex around DB init, not as the dedup mechanism.
- Redis with SET NX PX (classic distributed lock): technically a clean fit for claim+TTL, but adds a service/container for two local processes — not worth the ops weight; SQLite gives you the same atomic-claim guarantee plus durable dedup history in one file.
- A tiny Flask/FastAPI "coordinator" service both sessions POST to: cleaner API, single writer (no lock contention), and you likely want a local web server anyway for the phone dashboard — if that dashboard backend exists, fold the jobstore into it and have both CLI sessions claim via HTTP instead of touching the DB directly. This is the better END state; SQLite-direct is the faster thing to ship now and the server can wrap the same DB later.
- Postgres: overkill for a single-user single-host personal tool.

**Risks:** 1) SQLite + Docker bind mounts: WAL does NOT work reliably over a network filesystem, and can corrupt over some overlay/9p mounts. The DB file must sit on a normal local volume (a named Docker volume or host bind mount on the same machine), and BOTH sessions must open the literal same path. If one session runs in Docker and the other runs on the host against a bind-mounted copy, WAL locking across the container boundary is the one genuinely dangerous footgun — keep them on the same filesystem view.
2) "writer starvation / database is locked": with two writers, long transactions block. Keep write transactions tiny (claim/mark are single statements); never hold a transaction open across a browser action or a human wait. busy_timeout=5000 absorbs the rest.
3) Dedup false NEGATIVES (double-apply): same job, two URLs, no req id (e.g. a company careers page vs its Workday mirror). The fuzzy ft: fallback catches most but not all; a req id present on one source and absent on the other won't collapse. Residual double-apply risk is real but low and non-destructive (an extra application, not data loss).
4) Dedup false POSITIVES (skipping a job you should apply to): fuzzy title match can merge two genuinely different reqs at the same company (e.g. "Backend Engineer" vs "Backend Engineer, Payments"). That's why ft: is a secondary advisory check, never the primary key, and req_id (when present) always wins. Tune token_set_ratio conservatively high (>=90) and keep seniority words IN the title_slug so "SDE I" vs "SDE II" don't merge.
5) Lease too short -> the other session steals a job while a human is slowly tapping the CAPTCHA on their phone; lease too long -> a crashed session blocks a job for 30 min. Mitigate by heartbeating the lease on every step and whenever parked in needs_human.
6) Stale 'claimed' after a hard kill -9 with no cleanup: handled by the lease, but set lease defensively (not hours).

**Decisions for user:** 1) Direct-SQLite-shared-file now, or a small coordinator HTTP service from the start? If the phone dashboard will already run a local web server (it should), I'd put the jobstore behind it so there is exactly one writer and claims go over HTTP — cleaner and it unifies with the dashboard. Pick based on whether the dashboard backend lands in this same build.
2) Fuzzy cross-source dedup threshold: how aggressive? Conservative (>=90, roman numerals/seniority kept) risks a rare double-apply; aggressive risks silently skipping a real job. For a personal search I recommend conservative — a duplicate application is cheaper than a missed one.
3) Both sessions MUST agree on one DB path and one filesystem (see risk #1). Decide now: both on host, OR both in the same container, OR a shared named volume — not a host/container split.
4) How to treat 'failed'/'skipped' on re-run: auto-retry (re-claimable, as designed) vs require manual reset. I recommend auto-retry with an attempts cap (e.g. skip permanently after 3 fails) so a broken form doesn't ping-pong between the two sessions forever.
5) Session identity: give each live session a stable id (claimed_by), e.g. env var JOBBOT_SESSION=cli-A / cli-B, so the dashboard and logs can show which session owns what.

**Tools/libs:** sqlite3 (stdlib, Python 3.14) in WAL mode with busy_timeout — the shared store and the lock, in one. rapidfuzz (pip, pure-ish, 3.14 wheels fine) for fuzzy company+title fallback matching. No Redis, no Postgres, no file-lock library — overkill for two local processes on one host. slugify logic hand-rolled (or python-slugify if you want). Put per-platform req_id regexes on the existing adapter classes in src/adapters/. New module src/jobstore.py; DB file data/jobstore.db (add to .gitignore and to a Docker volume so it persists across container restarts — the DB living only inside the container would silently reset dedup state).


## state-machine

**Recommendation:** Make the job lifecycle an EXPLICIT, PERSISTED finite state machine that is the single source of truth. The current applicator.py is a synchronous straight-line flow built on blocking input() — that cannot survive the async "phone taps the wall later" model. Replace the implicit control flow with a stored `state` column per job + an event-driven reconciler.

STATE SET (per job row). Two kinds of states: AUTO (a worker owns it, bot drives) and WAIT (parked for a human tap; no worker holds it):
- discovered (AUTO) — found by a search source, not yet scored
- matched / skipped_lowfit (AUTO→terminal) — brain scored fit vs profile
- queued (AUTO) — eligible to apply, waiting for a worker slot
- claimed (AUTO) — a worker locked it (dedupe point; see coordination)
- opening (AUTO) — navigating, running adapter.open_form
- needs_account (WAIT) — signup required; human or auto-signup
- needs_login (WAIT) — login page hit; human types password OR auto-login if enabled
- needs_captcha (WAIT) — Cloudflare / hCaptcha wall; HUMAN ONLY
- needs_email_verify (WAIT) — Gmail link/OTP step; mostly bot (gmail_otp) but can park
- filling (AUTO) — extract fields + brain.answer_fields
- needs_review (WAIT) — low-confidence / always-ask / consent fields pending tick
- ready (AUTO) — all answers approved, nothing blocking
- needs_2fa (WAIT) — OTP/2FA at submit — HUMAN ONLY
- submitting (AUTO) — adapter.submit in flight
- applied (terminal) — confirmation captured
- failed (AUTO→retry or terminal) — error with attempt counter
- abandoned / skipped (terminal) — human said no, or expired/duplicate

Collapse the many `needs_*` WAIT states into ONE table-driven pattern: a job in any wait state stores `wait_reason` (enum: account|login|captcha|email|review|twofa|consent), `wait_prompt` (what to show the phone), and `resume_state` (where the bot continues after the tick). The dashboard renders every WAIT job identically ("here's the wall, here's the live browser, tick done"); only wait_reason differs. This keeps the FSM from exploding and matches "collect the tick, then apply."

TRANSITIONS & TRIGGERS. Each transition is one of three triggers: (1) BOT — a worker completes an action; (2) HUMAN TICK — a POST from the phone flips a WAIT state to its resume_state; (3) TIMER/RECONCILER — timeouts, retries, lease expiry. Key edges:
- discovered →(bot score)→ matched | skipped_lowfit
- matched →(bot)→ queued →(bot claim)→ claimed →(bot)→ opening
- opening →(bot detects wall)→ needs_captcha | needs_login | needs_account | needs_email_verify; →(bot, form visible)→ filling
- any WAIT →(HUMAN TICK)→ resume_state (bot re-probes page before trusting the tick — never blind-trust)
- filling →(bot)→ needs_review (if any answer.needs_human) | ready
- needs_review →(HUMAN TICK: approve/edit per field)→ ready
- ready →(bot, if submit needs OTP)→ needs_2fa →(HUMAN TICK)→ submitting; else ready→submitting
- submitting →(bot)→ applied | failed
- failed →(reconciler, attempts<N)→ queued; else → abandoned

IMPLEMENTATION. Do NOT hand-roll scattered if/else. Use the `transitions` library (pytransitions) for a declarative machine with before/after callbacks, OR a tiny explicit `TRANSITIONS: dict[(state,event)] -> state` table (~40 lines) if you want zero deps and full auditability — I lean to the explicit table here because every transition must be logged for the "SEES the steps" timeline and because illegal transitions must hard-fail, not silently self-loop. Persist in SQLite (WAL mode) as the shared store: a `jobs` table (id, url, dedupe_key, state, wait_reason, wait_prompt, resume_state, attempts, lease_owner, lease_expires, updated_at) plus an append-only `events` table (job_id, from_state, to_state, trigger, actor, ts, payload) that doubles as the phone's live activity feed. SQLite handles the concurrency between the FastAPI dashboard process, the worker(s), and the second live Claude session.

CORE LOOP. A reconciler coroutine polls for actionable jobs: picks AUTO-state jobs whose lease is free, leases one (atomic UPDATE ... WHERE lease_owner IS NULL), runs the bot action for that state, writes the resulting transition + event. WAIT-state jobs are untouched by the reconciler — they move only on a phone POST. This cleanly decouples "bot work" from "human taps," which is the whole point of the redesign.

COORDINATION / NO DOUBLE-APPLY. The dedupe_key = normalized(company + title + canonical_url). `claimed` is the critical section: claiming is an atomic conditional UPDATE in the shared SQLite so the OTHER Claude session (also applying) cannot claim the same dedupe_key — add a UNIQUE index on (dedupe_key) for non-terminal states, or check-and-insert in one transaction. Treat the lease like a lock with a TTL so a crashed worker's job returns to queued.

MAP TO EXISTING CODE. applicator.apply() becomes per-state handlers: open_form→opening handler; get_fields+answer_fields→filling handler; human_loop.review (currently blocking CLI) is REPLACED by writing needs_review + the proposed answers to the store and returning — the phone UI becomes the review gate; adapter.submit→submitting handler. The final input('type submit') gate becomes the ready→needs_2fa-or-submitting edge driven by a tick.

**Alternatives:** Temporal/Prefect/Celery-based durable workflows: correct for distributed systems but massive overkill for one user on one Docker box, and add infra that compounds the bot-detection fragility already noted — rejected. Keeping the implicit control-flow FSM inside applicator.apply() (status quo): fails the moment a human must tap later, because blocking input() holds a browser+worker hostage and nothing is resumable after a restart — rejected. A pure event-sourced log with no materialized state column: elegant but forces a replay to answer "what state is job X in?", which the phone dashboard needs constantly — rejected in favor of materialized `state` column + append-only events table (best of both). Per-job JSON files as the store (matches current applications/*.json): no atomic claim, so the two Claude sessions race and double-apply — rejected for the live state, keep JSON only for the final submitted-record archive.

**Risks:** See risks field above.

**Decisions for user:** (A) Auto-login / auto-signup / forgot-password: if enabled, needs_login/needs_account become AUTO (bot) instead of WAIT (human). SECURITY TRADEOFF — this requires a stored plaintext-recoverable password (the CODE types it; see adapter.login where the AI never sees it). Decision: which sites may auto-login vs always park for a human tick? Recommend a per-platform `auto_login` flag (already exists on adapters) defaulting to OFF; captcha and 2FA stay HUMAN-ONLY regardless. (B) Retry policy: max attempts N and backoff before failed→queued vs failed→abandoned (recommend N=2, no auto-retry past a submitting crash). (C) WAIT timeout: how long a parked job waits for a phone tap before auto-skipping (recommend 24h). (D) FSM mechanism: pytransitions (nice callbacks, a dep) vs explicit table (auditable, zero dep) — recommend the explicit table for this safety-critical, fully-logged flow.

**Tools/libs:** SQLite (stdlib sqlite3, WAL mode) as the shared state+event store — zero infra, handles multi-process/multi-session concurrency, survives container restart. `transitions` (pytransitions) for a declarative FSM, OR a ~40-line explicit `dict[(state,event)]->state` table with a logged `fire(job, event)` function (my preference: auditable, illegal transitions raise). FastAPI + a thin async reconciler task (or a separate asyncio worker process) to drive AUTO states. Pydantic enums for State/WaitReason/Trigger. An append-only events table doubles as the phone's live timeline. Avoid Celery/Redis/Temporal here — overkill for one user on one box and adds the exact infra fragility Docker already worsens.


## persistence

**Recommendation:** Use SQLite in WAL mode as the single source of truth — queue, state machine, and audit log — accessed through the Python stdlib `sqlite3` module behind a thin repository layer. Do NOT use Postgres here, and do NOT keep the current per-application JSON files as the system of record.

WHY SQLITE (not Postgres): This is one user, one box, low write rate (a few applications/minute at most), and the dashboard is a local FastAPI/Flask app on the same machine. SQLite in WAL mode gives you concurrent readers + one writer with zero ops burden, no extra container, no network socket, instant startup, and a single file you can `cp` to back up. Postgres buys you nothing real here and adds a container, a migration toolchain, connection pooling, and a failure mode (DB container down => whole app down). The ONE honest argument for Postgres is the "second Claude session applying live" coordination requirement — but SQLite handles that fine via atomic `UPDATE ... WHERE` claim/lease (below). Pick Postgres only if you later fan out to multiple machines; you won't.

CONNECTION SETUP (do this exactly, it is where SQLite bites people):
  con = sqlite3.connect(db_path, timeout=30, isolation_level=None)  # autocommit; manage txns explicitly with BEGIN IMMEDIATE
  con.execute("PRAGMA journal_mode=WAL")
  con.execute("PRAGMA busy_timeout=10000")
  con.execute("PRAGMA foreign_keys=ON")
  con.execute("PRAGMA synchronous=NORMAL")   # safe with WAL, much faster
Open ONE connection per process/thread (don't share a connection across threads). For writes from two processes, wrap in `BEGIN IMMEDIATE` so the writer lock is grabbed up front and `busy_timeout` makes the loser wait-and-retry instead of erroring.

SCHEMA (5 tables: jobs, applications, steps, answers, events):

jobs — the dedup'd queue of distinct postings
  id INTEGER PK
  job_key TEXT UNIQUE NOT NULL        -- sha256 of canonical URL (idempotency anchor)
  url TEXT NOT NULL
  platform TEXT                        -- greenhouse/lever/workday/...
  title TEXT, company TEXT, location TEXT
  status TEXT NOT NULL DEFAULT 'new'   -- new|claimed|applying|needs_human|applied|skipped|failed
  claimed_by TEXT                      -- session id ("session-A"/"session-B")
  claimed_at TEXT                      -- ISO8601 UTC; lease expiry derived from this
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL

applications — one attempt/run against a job
  id INTEGER PK
  job_id INTEGER NOT NULL REFERENCES jobs(id)
  attempt INTEGER NOT NULL DEFAULT 1
  status TEXT NOT NULL                 -- in_progress|paused_wall|submitted|abandoned|error
  wall_kind TEXT                       -- captcha|2fa|consent|login|null  (why it paused)
  submitted INTEGER NOT NULL DEFAULT 0
  session_id TEXT, started_at TEXT, finished_at TEXT
  UNIQUE(job_id, attempt)

steps — multi-step form progress, resume-safe
  id INTEGER PK
  application_id INTEGER NOT NULL REFERENCES applications(id)
  idx INTEGER NOT NULL                 -- 0-based step number
  name TEXT, status TEXT NOT NULL      -- pending|filled|advanced|done
  idempotency_key TEXT UNIQUE          -- sha256(application_id|idx|'fill') => replay-safe
  UNIQUE(application_id, idx)

answers — every field answer (migrate your FieldAnswer dataclass straight in)
  id INTEGER PK
  step_id INTEGER NOT NULL REFERENCES steps(id)
  field_id TEXT NOT NULL, label TEXT, kind TEXT
  value TEXT, confidence REAL, needs_human INTEGER, edited_by_human INTEGER,
  reasoning TEXT, created_at TEXT
  UNIQUE(step_id, field_id)            -- re-propose overwrites, never duplicates

events — append-only audit log (the thing you'll actually debug from)
  id INTEGER PK
  application_id INTEGER REFERENCES applications(id)  -- nullable: some events are job-level
  job_id INTEGER REFERENCES jobs(id)
  ts TEXT NOT NULL
  type TEXT NOT NULL                   -- claimed|login|otp_read|fields_extracted|answers_proposed|
                                       -- human_requested|human_done|filled|advanced|submitted|error|skipped
  actor TEXT                           -- 'bot'|'human'|'brain'|session_id
  idempotency_key TEXT UNIQUE          -- dedupes replayed events on resume
  payload TEXT                         -- JSON blob (store the messy detail here, use JSON1 to query)

IDEMPOTENCY KEYS — three levels, all enforced by UNIQUE constraints so correctness survives crashes/double-sessions:
1. job_key = sha256(canonical_url). Canonicalize first: lowercase host, strip tracking params (utm_*, gh_src, etc.), drop fragments, normalize Workday/Greenhouse req IDs. This is THE no-double-apply guarantee. `INSERT ... ON CONFLICT(job_key) DO NOTHING` when enqueuing.
2. step idempotency_key = sha256(application_id|idx|action). On resume after a wall, re-running the fill is a no-op insert, so you never double-type/double-advance.
3. event idempotency_key for any externally-visible side effect, especially the final submit: write a 'submitted' event with a deterministic key and check-before-click, so a resumed run that already clicked Submit never clicks twice.

COORDINATION (two live Claude sessions) — atomic claim with lease, no locks library needed:
  UPDATE jobs SET status='claimed', claimed_by=:sid, claimed_at=:now
   WHERE id=:id AND (claimed_by IS NULL OR status='new'
                     OR claimed_at < :lease_cutoff);   -- cutoff = now-15min reclaims dead sessions
Then check `cur.rowcount == 1` to know you won the claim. Wrap in BEGIN IMMEDIATE. This is a correct distributed-ish mutex on one file; the lease auto-reclaims jobs orphaned by a crashed/paused session.

MIGRATIONS: don't pull in Alembic for a single file. Use a `PRAGMA user_version` integer plus an ordered list of idempotent `CREATE TABLE IF NOT EXISTS` / `ALTER TABLE` steps applied at startup, or `yoyo-migrations` if you want plain-SQL files. Ship a `migrate()` that runs on app boot.

MIGRATE EXISTING DATA: write a one-shot importer that reads applications/*.json into jobs+applications+answers so the two existing records aren't lost; then make JSON an export format only.

**Alternatives:** Postgres: rejected — correct but overbuilt for one user/one box; adds a container, migration tooling, and a new outage mode for coordination that SQLite's atomic claim already solves. Reconsider only on multi-machine fan-out. | Keep flat JSON files (status quo): rejected — no atomic claim (the two-session race corrupts on concurrent writes), no queryable audit log, no dedup index, and reconstructing "what's pending / what paused at a wall" for the phone dashboard means scanning/parsing every file on each request. | DuckDB: wrong tool — it's an analytics/OLAP engine, poor for the many-small-transactions OLTP write pattern here. | Redis/SQLite-as-queue libs (huey, rq): unnecessary dependency and a second datastore; the jobs table + lease IS the queue. | TinyDB/shelve: no real concurrency control, same race problem as JSON. | SQLModel/SQLAlchemy ORM + Alembic: viable but heavier; the pydantic/3.14 surface is added risk and the schema is small enough to own by hand.

**Risks:** 1. SQLITE ON NETWORK/CONTAINER FS CORRUPTS WAL. If the DB file lives on an NFS/SMB share, or on certain overlay/Docker volume drivers, WAL locking is unreliable and the file can corrupt. MUST be on a local-disk bind mount (e.g. a host path mounted into the container), never inside the container's writable layer (lost on rebuild) and never on a network mount.
2. SECRETS DO NOT BELONG IN THIS DB. Stored passwords for auto-login must NOT go in SQLite plaintext — the audit log + a single file is exactly what leaks. Keep credentials out of jobs/events entirely; reference a separate secret store (OS keyring / an encrypted file / env) by key only. Never log OTPs or passwords into events.payload — scrub before insert.
3. The whole no-double-apply guarantee rests on URL canonicalization. If you don't normalize Workday/Greenhouse/Lever URLs consistently, the same posting gets two job_keys and you double-apply — the one rule the user explicitly set. Unit-test the canonicalizer against real URLs from each adapter.
4. SQLite "database is locked" under two writers if you forget busy_timeout or hold a transaction open across a slow Playwright call. Keep transactions short: do browser I/O OUTSIDE the DB transaction, then write the result in a quick BEGIN IMMEDIATE…COMMIT.
5. Lease reclaim is time-based; if the human is legitimately paused at a wall for >15min, another session could reclaim the job. Make the lease long for applications already in needs_human state, or exclude paused_wall rows from reclaim.
6. Backups: a single file is easy to lose. Schedule `VACUUM INTO` or sqlite3 `.backup` to a dated copy (cheap, hot-safe) rather than copying the live WAL file mid-write.

**Decisions for user:** 1. AUTO-LOGIN SECRET STORAGE: you now want optional stored-password auto-login. Decide WHERE the password lives — OS keyring (best), an age/gpg-encrypted file, or env var — but confirm it will NOT be in the SQLite DB or the event log. This is the security tradeoff to accept explicitly: a stored password + a persistent headful profile means anyone with the box/file has your job-site logins.
2. DB FILE LOCATION: pick the host bind-mount path for the DB (e.g. a data/ dir mounted in) so it survives container rebuilds and stays off any network FS.
3. LEASE DURATION: how long before an un-touched claimed job is reclaimed by the other session (suggest 15 min for active, effectively infinite while paused_wall)?
4. RETENTION: keep the events audit log forever, or prune after N days? (Recommend keep — it's tiny and it's your debugging record.)
5. Confirm it's acceptable that the existing applications/*.json become export-only artifacts after the one-shot import.

**Tools/libs:** Stdlib `sqlite3` (Python 3.14) as the driver — no ORM. Thin hand-written repository module (e.g. src/store.py) exposing enqueue_job/claim_job/record_event/save_answers. PRAGMAs: journal_mode=WAL, busy_timeout, foreign_keys=ON, synchronous=NORMAL. JSON1 extension (built into SQLite) for querying the events.payload blob. For schema versioning: PRAGMA user_version, or `yoyo-migrations` if you prefer SQL files. Avoid SQLModel/SQLAlchemy-ORM/Alembic here — pydantic/SQLAlchemy-on-3.14 compatibility is an added risk for near-zero gain at this scale; if the dashboard team wants typed rows, SQLAlchemy *Core* (not ORM) is the ceiling. For the dashboard's live view, have FastAPI open its own read-only WAL connection (`PRAGMA query_only=ON`) so reads never block the applying processes.


## scheduler-loop

**Recommendation:** WORKER MODEL — a single-process asyncio supervisor, NOT Celery/Redis/multiprocessing. One long-lived Python process owns one Playwright **async** browser context (the persistent headful Chrome profile that already beats bot checks). Do NOT spin up N parallel browsers for "concurrency": every extra headful context is another fingerprint, another login, and worse bot detection — the exact thing that got blocked on JLL Workday. Realistic effective concurrency is 1, maybe 2 (one anti-bot profile + optionally one throwaway context reserved for API-friendly ATSes like Greenhouse/Lever that don't need the warmed profile). Sell "mostly-serial with parking," never "10 jobs at once."

THE CORE TRICK — park, don't block. The killer problem is that a job can stall for minutes-to-hours at a human wall (CAPTCHA/2FA/consent). A blocking input() (as today) freezes the whole system. Model each application as a **suspendable state machine (saga)** persisted in SQLite. States: discovered → queued → claimed → in_progress → awaiting_human(wall_type, tab_id) → ready_to_resume → submitting → applied | failed | skipped | dead. When a worker hits a wall it transitions the job to awaiting_human, LEAVES that Chrome tab open (keeps form state/session), opens a NEW tab, and picks the next job. A per-job asyncio.Event (or a poll of the SQLite status column) is what the parked coroutine awaits; the dashboard's "tick done" handler sets status=ready_to_resume, the supervisor wakes the coroutine, re-focuses that tab, and finishes. This is what makes it feel concurrent without parallel browsers.

SHARED STORE + COORDINATION — SQLite in WAL mode (via aiosqlite) is the single source of truth AND the coordination channel with the other live Claude session. Atomic claim: `UPDATE jobs SET status='claimed', worker_id=?, lease_expires=? WHERE id=? AND status='queued'` then check rowcount — whoever flips the row wins, the loser moves on. A UNIQUE index on a normalized (company, role_title) hash hard-blocks double-apply. Give claimed/in_progress rows a lease (heartbeat timestamp); a janitor task reclaims rows whose lease expired (crashed worker). Keep transactions tiny to dodge "database is locked"; if contention bites, make one small FastAPI service the sole writer and both sessions call it.

NEXT-JOB SELECTION — priority queue scored at pick time: freshness + brain match-score + site-success-prior (Greenhouse/Lever high; Workday/LinkedIn/Naukri/Indeed low) − penalties for (site rate-limit not yet elapsed, site circuit-breaker open, job already awaiting_human). Pick the highest-scoring job whose site is allowed RIGHT NOW, and round-robin across domains so you don't hammer one site.

PER-SITE POLITENESS — per-domain token/leaky bucket keyed on registrable domain, state stored in SQLite (last_hit, count_today). Enforce a jittered min-interval (e.g. 1 application per 5–15 min/site) and a hard daily cap per site, plus a global daily cap. Add working-hours gating: only run roughly when Vipul is awake — this both looks human and ensures walls get tapped promptly instead of piling up overnight. Library: pyrate-limiter, or ~30 lines of custom async limiter.

RETRY/BACKOFF — classify failures, never blanket-retry: (a) transient (network, nav timeout, element-not-found) → exponential backoff + jitter, capped at ~3 tries — use tenacity; (b) wall (CAPTCHA/2FA/consent) → NOT a retry, transition to awaiting_human; (c) permanent (404, job closed, rejected) → dead, no retry. Add a per-domain circuit breaker: after K consecutive bot-blocks on a site, open the breaker for a cooldown (hours), stop scheduling that site, surface it on the dashboard. This prevents a bot-wall from burning your whole daily quota retrying.

SCHEDULING MECHANICS — plain asyncio supervisor loop for the apply pipeline; use APScheduler ONLY for the periodic job-discovery/search crawl (a cron-like job every N hours that inserts new rows as status=discovered). Don't reach for Celery — wrong tool for one box, one user, tens of apps/day, and its multiprocess workers each want their own browser.

**Alternatives:** Celery + Redis broker with multiple workers — rejected: each worker needs its own browser (fingerprint/login duplication, worse bot detection), heavy infra for tens-of-apps/day single-user scale. Multiprocessing worker pool — same browser-per-process problem. A pure cron/systemd-timer firing `run.py apply <url>` per job — rejected: no shared live state, no parking (each process would block on its own wall), no cross-job rate-limiting or dedup. Postgres instead of SQLite — overkill for one box; SQLite+WAL handles two writers fine at this volume. Keeping the current blocking input() gate — fundamentally incompatible with a 24/7 loop because one wall freezes everything.

**Risks:** (see risks field)

**Decisions for user:** 1) Global and per-site daily caps (throughput vs ban-risk) — I'd default to ~10–20 apps/day total, ≤3–5/site/day, ≥5–15 min between same-site hits. 2) Working-hours window to run in (recommend yes, e.g. 08:00–23:00 local) so walls get tapped quickly and traffic looks human — or accept 24/7 with walls piling up. 3) Whether to allow a SECOND browser context dedicated to API-friendly ATSes (Greenhouse/Lever) to get real 2-wide concurrency on the safe sites, accepting slightly more setup. 4) How long to hold a parked (awaiting_human) job before auto-abandoning. 5) Coordination model with the other Claude session: shared SQLite file directly, or a single FastAPI writer service both call (safer, more moving parts).

**Tools/libs:** Python asyncio supervisor (custom, ~300 lines) as the loop. Playwright **async_api** (migration needed — current browser.py/session() is sync and blocking input()). SQLite in WAL mode via aiosqlite as the queue + state machine + cross-session coordination store. tenacity for classified retry/backoff. pyrate-limiter (or a small custom token bucket) for per-domain politeness. APScheduler for the periodic discovery crawl only. Optionally a thin FastAPI single-writer service if SQLite lock contention appears (also likely shared with the dashboard dimension). AVOID: Celery, Redis, RabbitMQ, multiprocessing worker pools, and multiple parallel headful browsers.


## resume-crash-recovery

**Recommendation:** MAKE SQLITE THE SINGLE SOURCE OF TRUTH AND MODEL EACH APPLICATION AS A PERSISTED STATE MACHINE. Today everything lives in memory in `applicator.apply()` (the `while` loop, `all_approved`, the human gate via `input()`), and a record is only written by `_save_record` at terminal states. A container restart loses all of it. Replace this with a durable, per-step checkpoint.

1) STORE: one SQLite file (stdlib `sqlite3`, no new dep) opened with `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;`. WAL gives atomic transactions + concurrent readers, which doubles as the shared coordination store for the other Claude session. Keep the existing `applications/*.json` as export/audit only. One `applications` table:
   job_key TEXT UNIQUE (canonical platform+job_id or normalized URL), idempotency_key TEXT (uuid minted at claim), status TEXT, step INT, wall_type TEXT NULL (captcha|2fa|consent|login), answers_json TEXT, worker_id TEXT, pid INT, lease_until TEXT, attempt INT, created/updated_at. The UNIQUE constraint is your double-submit backstop.

2) STATE MACHINE (status column, explicit transitions, each transition its own committed txn):
   DISCOVERED -> QUEUED -> CLAIMED -> LOGIN -> FORM_OPEN -> FILLING(step N) -> AWAITING_HUMAN(wall_type) -> READY_TO_SUBMIT -> SUBMITTING -> SUBMITTED | FAILED | NEEDS_VERIFY | ABANDONED. Do NOT pull in the `transitions` library — a string column plus a dict of legal transitions is clearer and auditable.

3) CHECKPOINT GRANULARITY = one commit per completed step. After each step's extract->Claude-answer->human-approve->fill cycle, write status=FILLING, step=N, and append that step's approved answers to answers_json in a single transaction. The payoff on resume: you replay saved answers instead of re-calling the `claude` CLI (saves subscription tokens) and instead of re-prompting the human.

4) RESUME IS RE-NAVIGATE, NOT RESTORE. The live Playwright page / CDP state is NOT serializable — never try to snapshot it. On restart the worker relaunches the persistent Chrome context (user-data-dir on a Docker volume, so cookies/localStorage/logins survive), re-navigates to job_url, re-detects the current form step via the adapter, and fast-forwards: for each already-approved step, if the live fields match the saved field_ids, re-apply saved values silently; otherwise fall back to a fresh fill of that step. Treat checkpoints as logical progress markers, not DOM snapshots.

5) THE SUBMIT BOUNDARY IS THE WHOLE GAME. Browser submit is non-idempotent and non-transactional: a crash between 'click submit' and 'server accepted' is indistinguishable from either outcome. So: write status=SUBMITTING (with idempotency_key + timestamp) in a committed txn IMMEDIATELY BEFORE `adapter.submit()`, and keep that critical section tiny. On startup, the recovery sweep must NEVER auto-resubmit a SUBMITTING row — move it to NEEDS_VERIFY, which surfaces on the phone dashboard as 'Did this application go through? Check your email / the portal, then tick Submitted or Retry.' This converts an impossible 'exactly-once' into a safe 'at-most-once + human reconciliation.'

6) HUMAN WALLS MUST BE PERSISTED, NOT IN-MEMORY. The current blocking `input()` gate dies with the process. Replace it with: set status=AWAITING_HUMAN + wall_type, commit, and let the dashboard poll SQLite. The phone shows the pending tick; the worker loop blocks on a DB poll (status flips to the next state when the user ticks). A crash now loses nothing — the tick is still pending in the DB after restart.

7) LEASE / HEARTBEAT FOR CRASH DETECTION. Each worker stamps lease_until = now + N min on its owned row every step. Startup recovery sweep reclaims rows whose lease expired back to QUEUED (attempt++), EXCEPT: SUBMITTING -> NEEDS_VERIFY (rule 5), and AWAITING_HUMAN must have NO short lease (a long/none, configurable) because the human may take hours to tap a wall from their phone — otherwise you'll reclaim and restart apps a human is mid-way through.

8) CLAIMING (prevents the two live Claude sessions from both grabbing a job): atomic `UPDATE applications SET status='CLAIMED', worker_id=?, lease_until=? WHERE job_key=? AND status='QUEUED'` and check rowcount==1. Only the winner proceeds.

9) GRACEFUL SHUTDOWN: trap SIGTERM (Docker gives ~10s), finish/commit the current step checkpoint, and if inside the submit critical section let it complete or leave it as SUBMITTING. Docker restart policy `unless-stopped`.

**Alternatives:** - Pure JSON-file checkpoints (extend the current applications/*.json): rejected — no atomic compare-and-set for claiming, no UNIQUE dedupe, torn writes on crash mid-write, and racey with two live Claude sessions.
- Redis for state + locks: rejected — not durable by default (needs AOF tuning), adds a service to the Docker stack, and gives nothing SQLite+WAL doesn't for one box.
- A full job queue (Celery/RQ/Temporal): Temporal actually fits 'durable workflow with resume' conceptually, but it's a huge operational dependency for a personal tool and still can't make a browser submit idempotent — the hard problem (rule 5) is unchanged. Rejected as over-engineering.
- Snapshotting the browser (CDP session, storage state replay to mid-form): rejected — Playwright can persist storageState (cookies/localStorage) but NOT in-flight page/DOM/JS state; mid-form restore is not achievable, so re-navigate is the only honest design.
- Auto-resubmit-with-detection (parse the page after restart to decide if submit succeeded): tempting but fragile — success pages vary wildly per platform and confirmation emails lag; a wrong guess double-applies. Rejected in favor of explicit human NEEDS_VERIFY.

**Risks:** - EXACTLY-ONCE SUBMIT IS IMPOSSIBLE across a crash. Anyone promising it is wrong. The only safe posture is at-most-once + a NEEDS_VERIFY human reconciliation state. If you instead auto-resubmit SUBMITTING rows on restart, you WILL double-apply to some jobs — a visible embarrassment to recruiters and a direct violation of the 'don't double-apply' rule.
- Resuming a half-solved CAPTCHA/2FA is futile: the challenge token/nonce has almost always expired by the time the container is back. Restart that step fresh (re-navigate), do not try to 'continue' it.
- DOM/field drift on resume: the form may render differently on the second navigation (A/B, session-expired redirect, multi-step forms that reset to step 1). Fast-forward must verify saved field_ids still exist before replaying values; silently replaying stale values is a correctness bug. Always re-verify, never trust the checkpoint blindly.
- SQLite multi-writer contention: two workers + the dashboard writing concurrently can hit 'database is locked' without WAL + busy_timeout. Set both. Keep transactions short; never hold one open across a Playwright await or a human wait.
- Lease timeout vs. slow humans: too short a lease on AWAITING_HUMAN reclaims applications the user is actively working from their phone, causing thrash and re-prompts. AWAITING_HUMAN needs effectively no lease.
- Persistent Chrome user-data-dir corruption: Chrome leaves SingletonLock/profile locks if killed hard; on restart launch can fail. Clear stale lock files in the recovery sweep before relaunching the context, and mount user-data-dir on a named Docker volume (a bind mount with wrong uid perms is a common silent failure).
- Session expiry: cookies survive on disk but the server-side session may be dead after a long downtime — resume can land on a login wall mid-flow. Handle by transitioning back to LOGIN rather than assuming logged-in.
- The 10s SIGTERM grace can truncate a step mid-fill; that's fine ONLY because the checkpoint is the last committed step, not the in-progress one — never mark a step complete before its fill is committed.

**Decisions for user:** 1) SUBMIT-CRASH POLICY (most important): confirm you accept 'at-most-once + human verify' — on restart, any application that was mid-submit is marked NEEDS_VERIFY and shown on your phone for you to confirm/retry, rather than the bot auto-resubmitting. I strongly recommend this; the alternative risks double-applying.
2) LEASE TIMEOUT for reclaiming stalled workers (suggest 15-30 min for active steps), AND confirm that AWAITING_HUMAN has effectively no timeout (so a job you're slow to tap from your phone isn't reclaimed). Pick the numbers.
3) MIGRATION: make SQLite authoritative and demote applications/*.json to export-only (recommended), or keep dual-write? Dual-write is redundant and a drift risk; I'd drop JSON as the source of truth.
4) CHECKPOINT ANSWER REUSE: on resume, silently replay previously-approved answers without re-asking you (saves time + subscription tokens) — OK? Or re-show the review gate on every resume for safety? I'd replay silently but still require a fresh final 'submit' tick.
5) SCOPE/EFFORT: this is a real refactor of the in-memory loop in applicator.py into a DB-backed state machine with a startup recovery sweep. Confirm you want it built now vs. a minimal version (just the SUBMITTING-marker + NEEDS_VERIFY sweep, which alone eliminates the double-submit risk).

**Tools/libs:** - SQLite via Python stdlib `sqlite3` (WAL mode) — the state store AND the shared coordination store; no server, survives restarts as one file on a Docker volume. Preferred over JSON files (no atomic multi-field updates, no UNIQUE constraint, racey under two workers) and over Redis/Postgres (needless infra for a single-box personal tool; Redis isn't durable-by-default anyway).
- `filelock` (pypi, pure-python) — optional, only if you keep any non-SQLite shared file; otherwise SQLite transactions make it unnecessary.
- Playwright persistent context (`launch_persistent_context` with user-data-dir) — already in use; mount user-data-dir + the SQLite file on named Docker volumes. This is what makes logins and the DB survive `docker restart`.
- `tenacity` — ONLY for retrying idempotent steps (navigate, field extract, Claude answer). Explicitly exclude `adapter.submit()` from any retry decorator.
- Standard library `signal` for SIGTERM trapping; `uuid` for idempotency_key.
- AVOID: the `transitions` state-machine lib (overkill — a status string + legal-transitions dict is enough), Celery/RQ (heavyweight for a single-node two-worker setup), and any attempt at a browser-session serialization library (none can restore live CDP state).


## dashboard-stack

**Recommendation:** Use FastAPI + Jinja2 + HTMX + server-sent events, styled with Tailwind via CDN. Do NOT use React, and do not use Flask.

Concrete stack:
- Server: FastAPI + uvicorn (single process, `uvicorn app:app --host 0.0.0.0 --port 8000`). FastAPI because it is async-native (the existing code already relies on Playwright's async API and subprocess calls to the `claude` CLI), has first-class WebSocket/SSE support, and lets the dashboard share the same event loop/state objects as the applicator. Flask would force a second sync world or gevent hacks; not worth it.
- Templates: Jinja2, one `base.html` + partials. Mobile-first, single column, big tap targets.
- Interactivity: HTMX (one <script> tag, ~14KB). It gives you AJAX, form posts, and SSE with zero build step and zero JS you have to write. The "TICK done" button is literally `<button hx-post='/step/{id}/done'>`. No bundler, no node_modules, no npm — which matters because this box is Python 3.14 only and you want it reproducible in Docker.
- Live push (the "SEES the steps live" requirement): HTMX SSE extension (`hx-ext='sse'`) consuming a FastAPI SSE endpoint. Serve it with the `sse-starlette` package (`EventSourceResponse`) — don't hand-roll SSE framing. The applicator pushes step events (searching → filling → waiting-on-human → applied) onto an `asyncio.Queue` per run; the SSE endpoint drains the queue. State changes appear on the phone with no polling and no page reload.
- CSS: Tailwind Play CDN (`<script src='cdn.tailwindcss.com'>`) for speed now; if you ever want to kill the CDN dependency, precompile the standalone Tailwind CLI binary once. Fine to defer.

Split the two different "live" needs — they are NOT the same tech:
1. VIEW the browser + see steps + tick done: HTMX/SSE as above. For showing what the bot sees, push Playwright `page.screenshot()` JPEGs (quality ~50, ~1-2 fps) as base64 over a WebSocket (FastAPI `@app.websocket`) into an `<img>` whose src you swap. Cheap, works on any phone, view-only.
2. The human ACTUALLY TOUCHING the browser to clear a CAPTCHA/2FA from the phone: screenshots can't do this — they are one-way. You need noVNC + websockify in front of an X server (Xvfb/x11vnc) running the headful Chrome, embedded as an `<iframe>` in the dashboard page. This is a Docker/container concern, not a web-framework concern, but the dashboard is where it surfaces. This is the single biggest design decision (see risks).

So: FastAPI+HTMX+SSE/WS is the whole app framework; noVNC is a bolt-on iframe for the hands-on-the-wall moments.

**Alternatives:** - FastAPI + React (Vite/Next): rejected. Adds a Node toolchain, build step, and a second language for a single-user LAN app where every "page" is a status list and a few buttons. No payoff; slows iteration. React only earns its keep with heavy client state, which this UI doesn't have.
- Flask + HTMX: workable and also no-build, but Flask is sync; you'd fight it to coexist with async Playwright and to stream SSE/WS cleanly (needs gevent/eventlet or threads). FastAPI gives async SSE/WebSockets natively and shares the applicator's event loop. Pick FastAPI.
- Streamlit / Gradio: tempting for speed, rejected. Both own the event loop and the render model, making a custom live-screenshot pane, an embedded noVNC iframe, per-run WebSockets, and auth awkward. You'd outgrow them immediately.
- Plain WebSocket for everything instead of SSE: fine, but SSE is simpler for one-way step/status push and HTMX supports it declaratively. Use WS only where you need it (the screenshot stream, and any bi-directional control). Mixing both is normal and correct here.
- True video stream (WebRTC) of the browser instead of noVNC: much more complex, overkill on LAN; noVNC is the pragmatic interactive option.

**Risks:** See the risks field above (duplicated here because schema requires it): the view-vs-control distinction (screenshots can't solve CAPTCHAs — only noVNC lets the phone tap walls), Docker worsening bot detection regardless of UI, SSE connection drops on phone sleep (mitigate with heartbeat + HTMX auto-reconnect), 0.0.0.0 LAN exposure of a dashboard that can auto-login with stored passwords (add a token, bind to LAN IP), Tailwind CDN needing network at load, and per-run stream keying so concurrent applications don't cross-wire.

**Decisions for user:** 1. The big one: do you want the human to actually CONTROL the containerized browser from the phone (tap CAPTCHA/2FA in place)? If yes, commit to noVNC + Xvfb/x11vnc/websockify in the Docker image now. If no (human instead switches to a real browser/device for walls, and the dashboard only shows status + collects the tick), you can ship with just FastAPI+HTMX+SSE + a view-only screenshot stream and skip noVNC entirely — much simpler. This choice drives the whole container design, so make it first.
2. Auth level for the LAN dashboard: shared-secret token in the URL (easiest) vs HTTP basic-auth vs nothing. Given it can hold stored passwords and trigger auto-login/account-creation, pick at least a token. Recommend a token, bound to LAN IP only.
3. Tailwind: CDN now (accept the console warning + load-time internet) vs vendor the standalone build (offline-proof). Recommend CDN now, vendor later.

**Tools/libs:** fastapi, uvicorn[standard], jinja2, sse-starlette (SSE), htmx (vendored static file or CDN), htmx SSE extension, Tailwind Play CDN. Live-interactive browser: noVNC + websockify + x11vnc + Xvfb (OS packages in the Docker image, not pip). Screenshot stream uses the Playwright page already open. Optionally `python-multipart` for form posts. No React, no Vite, no npm, no Node runtime.


## realtime-updates

**Recommendation:** Use Server-Sent Events (SSE) for server→phone live updates, plus ordinary HTTP POST for the phone→server "tick done" signal. Do NOT reach for WebSocket, and do NOT build this on polling.

WHY SSE WINS HERE
The data flow is deeply asymmetric. The server emits a near-continuous stream of state ("searching jobs", "filling field 3/12", "waiting: CAPTCHA on Workday", "verification email arrived", "submitted"). The phone sends rare, tiny, discrete events (a tapped checkbox). That is the exact shape SSE is designed for: one long-lived server→client event stream, with the reverse channel handled by normal request/response. You get auto-reconnect with Last-Event-ID replay for free in the browser's EventSource, it rides plain HTTP/1.1 (no protocol upgrade, no sticky-session or proxy headaches), it is trivial to generate from Python, and it degrades gracefully when the phone screen sleeps/locks and wakes.

CONCRETE STACK
- Backend: FastAPI + uvicorn (async; integrates cleanly with Playwright's async API and gives you a real event loop). Add `sse-starlette` (EventSourceResponse) — it handles keep-alive pings, client-disconnect detection, and clean generator teardown, which hand-rolled SSE gets wrong. If you stay on Flask instead, it must be Flask 3 + a threaded/gevent server and you lose the async fit with Playwright — not recommended.
- Fan-out: one `asyncio.Queue` per connected client, fed by a central event bus (an in-process pub/sub: a set of subscriber queues; publish() puts the event on each). The applicator/human_loop publish state transitions to the bus; the SSE endpoint drains that client's queue. Keep the last N events (or current state snapshot) in memory so a reconnecting phone catches up via Last-Event-ID.
- Transport frames: send JSON payloads as `event:` typed SSE messages (e.g. `event: state`, `event: wall`, `event: log`, `event: done`) with a monotonic `id:` on each. One event type is the "wall" event: {job_id, wall_type: captcha|2fa|consent|password, prompt, screenshot_url}. The phone renders it, user taps, phone POSTs to /jobs/{id}/resolve, server resolves an `asyncio.Event`/Future that the blocked applicator coroutine is awaiting, and the bot resumes.
- Live browser view: SSE carries small JSON + a URL/sequence number; it must NOT carry the actual screenshot bytes inline (base64 in an event stream bloats fast and stalls the pipe). Push periodic Playwright screenshots to a static path and send the phone just the new URL/version over SSE; the <img> swaps src. If you later want true video-grade "see the live browser", that is a separate channel (MJPEG endpoint or WebRTC/noVNC) — do not try to force it through SSE.

REPLACING THE CURRENT BLOCKING GATE
human_loop.review() today blocks on input(). In the server, convert that gate to: publish a `wall`/`review` event over SSE, then `await future` where the future is completed by the phone's POST. This is the single most important refactor — the CLI blocking call cannot coexist with an always-on server; make the human gate event-driven with an async Future keyed by job_id.

**Alternatives:** - WebSocket: genuinely bidirectional and lower per-message overhead, but you don't need a hot reverse channel (taps are rare), and you'd pay for it with manual reconnect/replay logic, ping/pong heartbeats, and the protocol-upgrade fragility that SSE avoids. Choose WebSocket ONLY if you later add a chat-style back-and-forth or need to stream phone input to the bot continuously (e.g. the user driving the browser from the phone in real time). For "watch state + occasionally tap done", it's heavier with no payoff.
- Polling (setInterval GET /state every 1-3s): simplest to build and robust against flaky mobile tabs, and a fine FALLBACK/debugging path. But it adds latency to wall notifications (you want the CAPTCHA prompt on the phone instantly, not up to 3s later), wastes requests when idle, and can't cheaply carry a fast log stream. Reasonable as the v0 to get moving, then upgrade the same JSON contract to SSE — keep GET /state anyway as the reconnect snapshot endpoint.
- Long-polling: strictly worse than SSE for this (same held-connection cost, more client complexity). Skip.
- Pushing screenshots inline over the stream: rejected — base64 frames bloat SSE and cause head-of-line stalling; use URL references.

**Risks:** See the risks field above — the load-bearing ones are: (1) mobile background-tab throttling can silently stall the stream, so every pending wall must be re-fetchable via GET /state on reconnect and the server must send keep-alive pings; (2) the current human_loop input() block is incompatible with an always-on server and must become an awaited Future resolved by a POST; (3) sync Playwright will freeze all SSE clients — must use async_api; (4) resolve endpoints must be idempotent against double-taps; (5) the event bus must be backed by the shared store so the second concurrent Claude applier's state also reaches the phone.

**Decisions for user:** 1. Confirm the web framework. I recommend migrating the server surface to async FastAPI because the human-gate-as-Future pattern and Playwright async API depend on it. If you want to keep the existing sync code mostly untouched, we can run Playwright in a worker thread and bridge to an async SSE layer, but that's more moving parts — decide now.
2. How rich must the "live browser" view be? If periodic screenshots (every 1-2s) over SSE+static-URL are good enough, SSE alone covers everything. If you want smooth real-time video of the browser, approve a second channel (noVNC or MJPEG) — more setup, and more CPU on the always-on box.
3. Where does event state live given a second Claude session also applies? Decide the shared store (SQLite is enough for single-user local; Redis if you want real pub/sub across processes). This determines whether the SSE bus is in-process or backed by the shared store. I'd pick SQLite + a polled/notified event table for simplicity unless you already have Redis.
4. Start as polling v0 then upgrade to SSE, or go straight to SSE? Going straight to SSE is my recommendation since the wall-notification latency matters for the phone-tap UX, but keep GET /state regardless as the reconnect/snapshot endpoint.

**Tools/libs:** FastAPI, uvicorn (or hypercorn), sse-starlette (EventSourceResponse), browser-native EventSource on the phone (no client JS library needed), asyncio.Queue + asyncio.Event/Future for the event bus and human-gate resolution. Avoid: socket.io/websockets (over-engineered here), SWR/long-poll loops. If you ever need the live-browser video channel: noVNC (point Chrome at an X server + x11vnc + websockify) or an MJPEG screenshot stream — kept entirely separate from the SSE state channel.


## mobile-ux

**Recommendation:** OVERALL STACK: Do NOT build a React Native / PWA / SPA. The whole point is "glance at phone, tap the wall, tap done." Build a server-rendered dashboard with HTMX + a tiny bit of Alpine.js, served by FastAPI (add `fastapi`, `uvicorn`, `jinja2`, `htmx` via CDN to requirements). Reasons: (1) the brain, browser, applicator already live in Python — FastAPI shares that process and the same SQLite/JSON store, no second language, no API client layer; (2) HTMX gives you live-updating partials (poll every 2-3s, or SSE) with zero build step and ~14KB; (3) it renders fine in mobile Safari/Chrome over LAN. Pin the theme to a mobile viewport: `<meta name=viewport width=device-width, initial-scale=1>`, 16px+ base font (iOS zooms inputs under 16px), 44px tap targets, bottom-anchored primary buttons (thumb reach). Dark mode by default. Serve on `0.0.0.0:<port>` and give the user the LAN URL (e.g. http://192.168.x.x:8000) via a QR code printed in the CLI so phone onboarding is one scan.

LIVE BROWSER VIEW — the hard decision: the user wants to "SEE a live browser." Three options, pick ONE: (a) Playwright headful page.screenshot() every 1-2s pushed as a <img> that HTMX swaps — simplest, works everywhere, ~1fps, read-only. RECOMMENDED for v1. (b) Playwright-over-CDP streamed via noVNC/websockify so the phone can actually TAP into the real browser for CAPTCHA/2FA. This is the "do the human bits from the phone" dream but is heavy (VNC server, scaling, latency) and in Docker the bot-detection penalty still applies. (c) Hybrid: screenshot stream for watching + a "take over" button that reveals a noVNC iframe only while a wall is active. Recommend starting with (a) + a fallback where the human does the wall on the DESKTOP machine running the browser and only TICKS DONE from the phone. Be honest with the user: a phone tapping a remote headful browser through VNC is laggy and still gets CAPTCHA-flagged; the reliable flow is "watch on phone, act where the browser runs, confirm on phone."

SCREEN-BY-SCREEN (5 screens, bottom tab bar: Jobs / Needs You / Add / Activity):

1. JOB LIST (home). Vertical card stack, one job per card: company logo/initial, role title, platform badge (Greenhouse/Lever/LinkedIn...), and a single STATUS BADGE with a color+icon vocabulary: queued (grey), applying (blue, pulsing dot), NEEDS YOU (amber, bell), applied (green check), failed (red), skipped (slate). Sort NEEDS-YOU to the top, then applying, then queued. A sticky header counter: "2 need you - 3 applying - 11 applied". Pull-to-refresh is unnecessary (HTMX polls); show a subtle "updated 2s ago". Tapping a card opens the job detail / step view.

2. NEEDS-YOU QUEUE. This is the money screen — the user lives here. Full-width cards, each states the WALL TYPE in plain words with an icon: "CAPTCHA on Workday", "Enter the 6-digit code from SMS", "Tick the consent box", "Review answers before submit". Each card shows: the live screenshot thumbnail (tap to enlarge), a one-line instruction, and a big bottom primary button whose label is the action, not generic: "I solved it - continue", "Code entered - continue", "Approve & submit". For OTP/2FA where gmail_otp already read the code, show the code big with a copy button. Badge the tab bar with the count (red dot). When empty: "Nothing needs you. The bot is working." Critical UX: the tick must be IDEMPOTENT and show an immediate optimistic "resuming..." state so an impatient user doesn't double-tap and double-submit — tie it to a server-side nonce per wall.

3. ADD-JOB-URL. Dead simple: a single big paste field ("Paste a job link"), a Add button, and optional: a share-sheet target (iOS/Android "Share to" -> your dashboard via a /add?url= endpoint, so the user shares a LinkedIn/Greenhouse posting straight from the browser app). After paste, async-resolve the platform + role title and show a confirmation chip. Support pasting multiple URLs (newline-split). Show a dedupe warning inline if the URL/role+company already exists in the shared store ("Already queued by the other session") — this is where the double-apply coordination surfaces to the user.

4. REVIEW/EDIT ANSWERS (before submit). The most important and most-overlooked screen. When the brain has filled a form, DON'T auto-submit — surface a review card list: each field as a label + the brain's answer in an editable text box, grouped Resume-match (green, high confidence) vs Needs-check (amber, low confidence or free-text screening questions like "Why do you want to work here?" / "Years with Kafka?" / salary expectation). Put low-confidence and free-text answers FIRST and pre-expanded; collapse the obvious ones (name, email). Each answer shows a tiny provenance tag ("from resume: 1.3 yrs backend") so the user trusts it. Inline edit saves back to the applicator via HTMX PATCH. Bottom: "Looks good - submit" (primary) and "Skip this job". Honesty guardrail in UI: if the brain had to guess a number it never invents — flag it amber with "I don't have this — please fill" rather than fabricating.

5. ACTIVITY / STEP LOG. Per-job timeline of what the bot did ("opened page -> found 8 fields -> filled -> hit CAPTCHA -> waiting on you -> you confirmed -> submitted") so the user can audit and debug. Also the global feed. Keep it append-only text with timestamps; this doubles as the trust surface and the coordination view (show which session — this one vs the other live Claude — owns each job).

STATE MODEL the UI needs from the backend: every application row exposes {status, wall: {type, prompt, screenshot_url, nonce} | null, pending_review: [fields] | null, owner_session}. The dashboard is a thin render of that. human_loop.py currently gates on the CLI — refactor it to write wall/review state to the shared store and block on a DB flag that the web tick flips, so BOTH the CLI gate and the phone tick resolve the same wait.

NOTIFICATIONS: the user won't stare at the phone. Use the Web Notifications API via a service worker for "Job needs you" pushes when the tab is backgrounded — but iOS only allows web push for installed PWAs (Add to Home Screen, iOS 16.4+). So: ship a minimal PWA manifest + service worker purely for the "Add to Home Screen + notifications" benefit, while keeping the pages server-rendered. If web push proves flaky on the user's phone, fall back to a loud in-tab sound + title-flash and (decision for user) an optional ntfy.sh/Pushover/Telegram-bot ping.

**Alternatives:** Rejected React/Next.js SPA or React Native app: adds a JS build, a second runtime, and an API layer the project doesn't need for a single-user LAN tool — HTMX gives live updates with none of that. Rejected Streamlit/Gradio: fast to prototype but their mobile layouts are cramped, tap targets poor, and you can't get the thumb-reachable bottom buttons / badge-driven queue UX the user actually wants; also awkward to embed a screenshot stream + custom tick flow. Rejected a pure CLI-only flow (what exists): doesn't meet the phone requirement at all. Rejected native push via Firebase: overkill infra for one user; a Telegram bot or ntfy.sh gives reliable phone pings in minutes.

**Risks:** 1) The "live browser the phone taps into" is the riskiest promise: noVNC/VNC over LAN is laggy, awkward on a small screen, and in Docker the browser is MORE bot-flagged, so even a human-tapped CAPTCHA may re-challenge. Honest framing: phone WATCHES, human acts where the browser runs, phone CONFIRMS. 2) Double-submit on the tick — without a per-wall nonce + optimistic-disabled button, an impatient tap-twice submits twice or resumes a stale wall; this also collides with the other live Claude session, so the tick must be idempotent and owner-scoped. 3) iOS kills web push unless the page is installed as a PWA and is <16px inputs cause auto-zoom — both are easy to get wrong and silently degrade the experience. 4) Screenshot streaming at 1-2fps over WiFi is fine for one browser but will lag if several jobs run headful in parallel; cap concurrent headful sessions. 5) LAN-only + no auth means anyone on the WiFi can submit job applications as the user and see resume data — add at least a shared PIN/token on the dashboard. 6) The review-before-submit screen is where honesty lives: if the UI lets the brain silently fill a guessed number, the user breaks their own "never invent experience" rule — low-confidence fields must be visually forced open, not buried.

**Decisions for user:** A) Live-browser interaction model: (1) screenshot-watch + confirm-from-phone, act-on-desktop [recommended, simplest, reliable], (2) full noVNC takeover from phone [matches the dream, laggy + still CAPTCHA-prone in Docker], or (3) hybrid takeover-on-demand. B) Push notifications: install-as-PWA web push (iOS limits) vs an external pinger (Telegram/ntfy/Pushover) — pick based on which phone and how reliable it must be. C) Dashboard auth: open on LAN vs a shared PIN/token — recommend a PIN since the page can submit real applications and exposes resume data. D) Auto-login/auto-signup toggle lives here as a per-site UI switch — the user must decide whether the dashboard stores and auto-fills passwords (flag: storing site passwords in the shared store is a real security tradeoff; prefer OS keychain or an encrypted secrets file, never plaintext YAML).

**Tools/libs:** FastAPI + Uvicorn (serve on LAN 0.0.0.0); Jinja2 server-rendered templates; HTMX (CDN, ~14KB) for live partial updates + polling/SSE; Alpine.js (CDN) for small client state (collapse/expand, optimistic tick); Pico.css or Tailwind CDN for mobile-first styling with 44px targets + dark mode; Playwright page.screenshot() for the live view; optional noVNC + websockify only if phone-side interactive takeover is required; PWA manifest + service worker for Add-to-Home-Screen and Web Push (iOS 16.4+ installed-only); qrcode (Python) to print the LAN URL as a scannable QR in the CLI; optional ntfy.sh / Pushover / Telegram bot for reliable mobile push if web push is unreliable.


## notifications

**Recommendation:** Use ntfy as the primary push channel, with the notification's tap-action deep-linking to the per-job page on the local dashboard. Telegram bot as the documented fallback. Skip web push and email for the "needs-you-now" trigger.

WHY ntfy wins for THIS system:
- Dead-simple integration: the bot pushes by one HTTP POST, no SDK, no auth dance. From Python just `httpx.post("https://ntfy.sh/<secret-topic>", data=..., headers=...)`. No API key, no client library — fits the existing stack.
- Tap-to-resume is native: ntfy's `Click` header makes tapping the notification open ANY URL. Point it at the live job page, e.g. `Click: http://192.168.1.50:8000/job/123`. The user taps the push, lands on the exact job that is waiting, does the CAPTCHA/login, ticks "done". That one feature is the whole product loop, and ntfy gives it for free.
- Action buttons: ntfy supports up to 3 buttons via the `Actions` header — e.g. a `view` button ("Open job") and an `http` button ("Mark done") that POSTs straight back to your dashboard's done endpoint, so the user can clear the gate without even opening the page. This maps 1:1 onto "collect the tick, then apply".
- Reliable background delivery on Android: the app uses FCM (Play Store build) or UnifiedPush (F-Droid), so pushes arrive with the screen off and the app backgrounded. Priority levels (1-5) + tags/emoji let you make CAPTCHA/2FA alerts max-priority with sound while routine "applied OK" pings stay quiet.
- Delivery path vs link target are independent: the push itself travels over the internet (FCM), so it arrives even if phone data is on; the URL it opens is a LAN address that only resolves on the same WiFi — which is exactly the stated usage (phone on same WiFi). No tunnel/HTTPS needed for the dashboard.

CONCRETE INTEGRATION (a ~15-line notify.py helper):
- One function `notify(job_id, reason, priority)` that POSTs to the topic with headers: `Title: "Job needs you: CAPTCHA"`, `Priority: urgent`, `Tags: warning`, `Click: http://<LAN_IP>:<PORT>/job/<id>`, and `Actions: view, Open, http://.../job/<id>; http, Done, http://.../job/<id>/done, method=POST`.
- Install the "ntfy" app on the phone, subscribe to the one secret topic. That is the entire phone-side setup — no account.

ROLLOUT: ship ntfy as the default and leave a Telegram adapter stub behind the same `notify()` interface so the channel is swappable via config.

**Alternatives:** - Web push (VAPID + service worker + Push API): rejected. Requires a secure context — service workers only run on HTTPS or `http://localhost`, NOT on a bare `http://<LAN-IP>` origin, which is exactly how the phone reaches the dashboard. You'd need a TLS cert / tunnel just to register the worker. iOS additionally requires the site be installed as a PWA to the home screen before it can receive web push. Far more moving parts than ntfy for a worse result.
- Email (SMTP/Gmail API): rejected for the urgent trigger. Delivery latency is unpredictable (seconds to minutes), phones batch/silence mail, and there is no reliable instant "wake me now" semantic. Fine only as an optional end-of-day digest of what got applied.
- Telegram bot: solid #2 and genuinely simple, but loses to ntfy on the one feature that matters most here — reliable one-tap deep-link from the notification into a `http://LAN-IP` job page. Kept as a config-swappable fallback behind the same interface.
- Apprise (multi-channel abstraction): reasonable if you want many channels behind one call, but adds a dependency for a one-channel need; revisit only if you end up wanting ntfy + Telegram + email simultaneously.

**Risks:** See the risks field above (duplicated here because schema requires it): main ones are public-topic readability (use a long random topic, no secrets in body, consider self-host + auth), LAN-link breaks if the host IP changes (pin a DHCP reservation) or the phone leaves WiFi (push still arrives, link won't load), notification storms (dedup per job-state transition, reserve urgent priority for real walls), and the iOS push leg always routing through ntfy.sh even when self-hosted (moot on Android).

**Decisions for user:** 1) Public ntfy.sh (zero setup, obscure topic, no secrets in body) vs. self-hosted ntfy container in your docker-compose (more private, slightly more to run). Recommend: start public ntfy.sh, switch to self-hosted later if you want — the `notify()` call only changes its base URL.
2) Primary channel confirmation: ntfy as default, Telegram as optional fallback — OK to not build web push/email at all for the urgent trigger? (Recommend yes; keep email only for a daily non-urgent "applied today" digest if desired.)
3) Whether to enable the "Done" action button that POSTs back to the dashboard (lets you clear a gate from the lock screen) — this means the dashboard exposes a tick endpoint callable from the ntfy action; fine on LAN but note it is unauthenticated unless you add a token.

**Tools/libs:** - ntfy.sh (public server, zero-setup) OR self-hosted `binwiederhier/ntfy` Docker image in the same docker-compose for privacy. Phone client: "ntfy" app from Google Play (FCM) or F-Droid (UnifiedPush).
- Python side: plain `httpx`/`requests` POST — no dedicated library needed. (Optional: `apprise` if you later want one abstraction over ntfy + Telegram + email, but it is overkill for one channel.)
- Fallback: a Telegram bot via BotFather (store bot token + your chat_id); send with a `sendMessage` POST. Good for text alerts but weaker on deep-linking to a `http://LAN-IP` page (Telegram URL buttons dislike non-HTTPS/local links), so the user would have to copy/open manually.


## review-gate-async — async web review/approve gate (state + endpoints) replacing the CLI input() flow

**Recommendation:** Model every human pause as a persisted "gate" record and turn review() into a blocking rendezvous on that record. The worker never talks HTTP; it writes a gate row, then waits on the DB; the phone reads/edits/approves the row over REST; the worker wakes and resumes. One unified gate abstraction covers all three current input() calls: type='review' (edit/confirm proposed answers — this dimension), type='wall' (CAPTCHA/2FA/sign-in "tick done"), type='final_submit' (the "type submit" gate).

ARCHITECTURE. Keep the applicator exactly as-is (sync Playwright + `claude -p` subprocess are blocking; do NOT rewrite to asyncio). Run it as a worker PROCESS. Run FastAPI+Uvicorn as a separate web process. The bus between them is the SQLite file you already need for cross-session coordination ("another Claude session is also applying"), in WAL mode. This also means the web app crashing never kills a half-filled browser, and vice-versa.

STATE MACHINE (runs table): QUEUED → RUNNING → (AWAITING_REVIEW | AWAITING_WALL | AWAITING_SUBMIT) → RUNNING → … → SUBMITTED | CANCELLED | FAILED. A run carries a worker lease/heartbeat (updated_at) so the web layer can show "live" vs "stalled", and so orphaned gates (worker died) can be expired.

GATES TABLE: id(uuid), run_id, type, step(int), status('open'|'resolved'|'expired'|'cancelled'), payload_json, resolution_json, version(bumped on every edit, used as etag), created_at, resolved_at, deadline(nullable), resolved_by(device/session id). payload_json for a review gate is the list of answers, each item = {field_id, label, kind, options, proposed_value, value, confidence, flag(REVIEW|LOW|ok), needs_human, edited, confirmed, reasoning} — a direct serialization of FieldAnswer + the per-field human state the CLI tracked in memory.

THE RENDEZVOUS (replaces human_loop.review). In applicator.apply, swap `result = human_loop.review(answers)` for:
  gate_id = gatestore.open(run_id, 'review', step, serialize(answers))
  resolution = gatestore.wait(gate_id)           # blocks
  if resolution.decision == 'cancel': ... ; if 'approve': result.answers = deserialize(resolution.answers)
gatestore.wait() polls `SELECT status,resolution_json,version FROM gates WHERE id=?` every ~750ms until status!='open'. This is a human-latency gate, so polling is correct and dead-simple — no NOTIFY/condition-vars/async needed. Same pattern replaces the two other input() calls (wall gate: worker opens type='wall' and waits; final submit: type='final_submit').

ENDPOINTS (FastAPI, Pydantic models, auto-OpenAPI):
  GET  /api/runs                         → active runs for the phone home screen
  GET  /api/runs/{id}                    → run detail + current open gate (if any)
  GET  /api/gates/open                   → the single "what needs me now" feed
  GET  /api/gates/{gid}                  → full review payload (answers to edit)
  PATCH /api/gates/{gid}/fields/{fid}    → autosave one edited value server-side (bumps version); sets edited=true, needs_human=false — mirrors CLI _edit
  POST /api/gates/{gid}/confirm          → confirm a field or {all:true} as-is — mirrors CLI _confirm
  POST /api/gates/{gid}/approve          → body {base_version, device_id}; CAS resolve
  POST /api/gates/{gid}/cancel           → run→CANCELLED
  POST /api/gates/{gid}/wall-done        → resolve a type='wall' gate (the "tick")
  GET  /api/runs/{id}/screenshot.png     → latest frame (worker writes latest.png each step)
  GET  /api/stream  (SSE, sse-starlette) → push: gate_opened, run_status, step_log, screenshot_updated

CRITICAL SERVER-SIDE RULES (these move OUT of the CLI into the approve endpoint):
- Autosave: every PATCH/confirm persists into payload_json immediately, so a phone WiFi drop never loses edits. Approve just flips status — it does not carry the answer body.
- Blocking-field check: reject approve with 422 listing field_ids where needs_human && !edited && !confirmed (the exact rule in human_loop's 'a' branch today).
- Idempotency / two-session race: resolve with compare-and-swap — `UPDATE gates SET status='resolved',resolution_json=?,version=version+1 WHERE id=? AND status='open' AND version=:base_version` under BEGIN IMMEDIATE; rowcount 0 → 409 (someone else approved, or stale edits — client re-fetches). This is what keeps this Claude session and the other one from double-approving.
- Resume re-validation: when the worker wakes, it re-extracts fields and confirms the resolved field_ids still match before filling; if the page advanced/changed, discard the resolution, re-open a fresh gate.

LIVE BROWSER VIEW: recommend periodic screenshots first — worker does page.screenshot to latest.png every ~1s and on each step; phone polls the PNG or refreshes on the screenshot_updated SSE event. It's reliable and trivial. A true live stream (CDP Page.startScreencast over WS, or noVNC against the Docker X display) is a later upgrade, not v1.

**Alternatives:** - Full asyncio rewrite (async Playwright, gate as asyncio.Event): rejected — the `claude -p` subprocess and existing sync Playwright code + 61 tests make this a large, risky rewrite for no gate-latency benefit (humans are the bottleneck).
- Postgres + LISTEN/NOTIFY for instant wakeups: rejected as overkill for a single-user LAN app; SQLite polling at ~750ms is imperceptible and adds no infra.
- WebSockets for everything: rejected — SSE + fetch is simpler, survives phone sleep/reconnect better, and the action channel doesn't need bidirectional sockets.
- Keep applicator in the web process as a background thread: workable (GIL is fine for I/O) and fewer moving parts, but a web crash kills the browser and it muddies the cross-session store story. Separate process is cleaner; this is the main judgment call.
- A task queue (Celery/RQ/Redis): unnecessary weight; the "queue" is one SQLite table of runs.

**Risks:** 1) Crash mid-form is unrecoverable at the BROWSER level: the gate row survives a worker restart, but Playwright DOM/session/auth state does not — a half-filled form cannot resume. Mitigate: lease+heartbeat on runs; on worker restart, mark open gates of dead runs 'expired' and the run FAILED (restart the application from the form). Set this expectation explicitly; it is the honest limit of the design.
2) Double-approve across the two concurrent Claude sessions — handled only by the CAS UPDATE + version etag above; if you skip that you WILL get races/stale approvals.
3) Lost phone edits on flaky LAN WiFi — handled only by server-side autosave (each PATCH persists); a "hold in client until approve" model loses work on disconnect.
4) Stale gate: page changed between propose and approve → re-validate field_ids on resume or you fill the wrong fields.
5) Never block an HTTP request on human latency — the worker waits on the DB, the phone's approve is a fast POST. Keep it that way, or Uvicorn workers will hang.
6) SQLite multi-writer (two sessions + dashboard): fine at this volume with WAL, but keep transactions short and use BEGIN IMMEDIATE for the CAS; long read txns can block writers.
7) SSE buffering behind any reverse proxy — disable response buffering or the phone sees stale feeds.
8) SECURITY (user must act): the dashboard can now trigger auto-login with a stored password and final submit, so it is a remote-control surface. Even on same-WiFi, require a bearer token / per-device pairing code and bind Uvicorn to the LAN interface only — do not leave it open on 0.0.0.0 with no auth.

**Decisions for user:** 1) Worker as a SEPARATE PROCESS (recommended, robust, matches the shared-store coordination you already need) vs an in-process background thread (fewer parts, but web crash kills the browser). 2) Live view fidelity: periodic screenshots v1 (recommended) vs CDP screencast/noVNC true-live (more infra, later). 3) Confirm server-side autosave of edits (recommended) vs client-holds-until-approve. 4) Dashboard auth model: bearer token / pairing code is strongly recommended now that the gate can auto-login and submit — decide token vs none, and bind to LAN IP not 0.0.0.0. 5) Do gates ever auto-expire (deadline) or wait forever since the system is always-on? Recommend wait-forever + manual cancel, with a staleness badge.

**Tools/libs:** FastAPI + Uvicorn (async web, SSE-friendly, free OpenAPI/validation). sse-starlette for one-way push (phone-friendly, auto-reconnects; use plain fetch() for the action POSTs — do not need WebSockets). Pydantic v2 for the gate/field schemas. stdlib sqlite3 in WAL mode as the worker↔web bus and cross-session coordination store (you need a shared store anyway; reuse it — add aiosqlite only if the web side blocks noticeably). Jinja2 or a tiny Alpine.js/htmx page for the phone UI (UI itself is a separate dimension). Worker stays on sync Playwright + the `claude -p` subprocess unchanged. In Docker: run web + worker as two processes under one supervisor (supervisord or two compose services sharing a volume with the SQLite file + screenshots dir).


## secret-storage

**Recommendation:** RECOMMENDATION: Store site passwords, but only behind an encrypted-at-rest vault file whose master key is NEVER in the container at rest — the human unlocks it once per boot from the phone dashboard. Concretely:

1. Vault format: a single JSON/SQLite blob encrypted with libsodium secretbox or `cryptography` Fernet (both already-available, audited Python libs). File lives on a bind-mounted host volume (e.g. /home/vipxl3/job-automation/data/vault.age), NEVER baked into an image layer and NEVER in git.
2. Key derivation: derive the encryption key from a master passphrase via Argon2id (`argon2-cffi`), params ~64MB/3 iterations. The passphrase is typed ONCE into the dashboard after each container (re)start, held only in process RAM, and never written to disk/env/logs. This fits the project's existing "human taps the wall" model perfectly — unlocking the vault is just another phone tap.
3. Per-site entries: {site, username, password, created_at}. Generate a UNIQUE strong password per site (don't reuse Vipul's real passwords) so a leak's blast radius is one job board, not his whole identity.
4. Keep this vault separate from the Gmail credential — Gmail OTP already uses an OAuth token (gmail_otp.py), so the Gmail account password should NOT be stored at all.
5. Wire it as a new module src/secret_store.py mirroring profile_store.py: `unlock(passphrase)`, `get(site)`, `put(site, user, pw)`. The auto-login adapter code pulls plaintext only at the moment of filling the login form.

Recommended libs: `argon2-cffi` (KDF), `cryptography` Fernet OR PyNaCl secretbox (cipher), `age`/`pyrage` as an alternative if you prefer the standard `age` file format and want to decrypt from CLI too. Add `pre-commit` + `detect-secrets` (or `gitleaks`) and a .gitignore/.dockerignore entry for data/ to prevent accidental commits/image-bakes.

WHETHER TO STORE AT ALL: Yes for site passwords IF you accept passphrase-on-boot friction; this is legitimate personal use and unique-per-site passwords cap the risk. The honest alternative that stores nothing: let the persistent headful Chrome profile (already in use) remember passwords in Chrome's own password manager and just trigger autofill — zero custom crypto. But on Linux Chrome encrypts the "Login Data" DB with a hardcoded key ("peanuts") unless gnome-keyring/kwallet is present, so inside a container that's effectively plaintext — fine for convenience, bad as a security boundary.

**Alternatives:** - Env vars / .env file: rejected — leaks via docker inspect, /proc, logs, child processes; trivial accidental git/image commit.
- Docker Secrets: rejected for this setup — only encrypted at rest under Swarm; in Compose/`docker run` it's a plaintext bind mount.
- OS keyring (python `keyring` + libsecret): rejected inside the container — no secret-service daemon; falls back to weak/deprecated backend or errors.
- HashiCorp Vault: rejected — operationally huge for one user; still has a root unseal token to store, moving the problem rather than solving it.
- Chrome built-in password manager (persistent profile): viable zero-crypto fallback and worth mentioning, but weak Linux encryption ("peanuts") means it's convenience, not a security boundary.

**Risks:** See risks field above — key points: plaintext is unavoidable at fill time; Docker secrets need Swarm to be encrypted; keyring doesn't work in-container; storing passwords is a genuine security downgrade from the password-free default and raises bot-detection surface.

**Decisions for user:** 1. Store passwords at all, or keep the current "human types the password on the phone each time"? Storing adds a credential-theft liability and more bot-detection surface in exchange for less friction. (Recommended: store, but only with the encrypted vault + boot-time passphrase.)
2. If storing: accept typing a master passphrase into the dashboard after every container restart (recommended), OR store the master key on disk for zero-friction unlock (removes the main security benefit — not recommended)?
3. Use unique generated passwords per job site (recommended, caps blast radius) vs reusing existing passwords (convenient, dangerous)?
4. Accept the custom encrypted vault (more code, real boundary) vs lean on the existing Chrome profile's built-in password manager (near-zero code, weak/"peanuts" encryption on Linux)?

**Tools/libs:** argon2-cffi (Argon2id KDF); cryptography.Fernet OR PyNaCl secretbox for symmetric encryption; pyrage/age as alternative file format; detect-secrets or gitleaks + pre-commit for commit scanning. AVOID: python `keyring` (no D-Bus/secret-service daemon inside Docker — fails or falls back to the deprecated weak `keyrings.alt` encrypted backend); HashiCorp Vault (massive operational overhead, still needs an unseal token stored somewhere — wrong scale for a one-user bot); plain .env/env vars for passwords (leak via `docker inspect`, /proc/<pid>/environ, child processes, logs, and easy accidental commits).


## gmail-integration

**Recommendation:** KEEP gmail.readonly as the single scope and use it for BOTH jobs: read OTP codes AND extract verification-link URLs. Do NOT add gmail.modify/gmail.send — readonly is the least privilege that can read message bodies, and it structurally guarantees the bot can never send/delete/label mail. The existing `gmail_otp.py` (poll `messages.list` with a Gmail query, gate on `internalDate` vs `since_epoch`, walk MIME parts) is the right shape; extend it, do not replace it.

HOW TO OPEN A VERIFICATION LINK — the core decision: DO NOT fetch the link with `requests`/httpx. Extract the URL from the email, hand it to the EXISTING Playwright persistent Chrome context (`browser.py`), and `page.goto(url)` in that same profile. Reasons that make this non-negotiable: (1) Many verify links are session-bound — the signup set cookies in the Chrome profile, and the verify endpoint checks them; a bare fetch from a different client/IP with no cookies either fails or marks the account suspicious. (2) Links are frequently wrapped in click-trackers (SendGrid `sendgrid.net`, Mailgun `mailgun.org`, `click.*`) that 302-redirect and sometimes run JS — a real browser follows these; a naive GET may not, and unwrapping them by hand is fragile. (3) Verify tokens are usually single-use; a GET consumes the token, so if you fetch-to-validate then also open in-browser, the second open shows "already used." Opening exactly once, in the browser, is both more correct and fires any client-side JS. (4) The verify page itself may sit behind Cloudflare — same bot-detection reality as the rest of the project, so it belongs in the same headful profile that already gets past some checks.

EXTRACTION: parse the `text/html` part, pull all `<a href>`, and select the link by (a) sender on a per-platform allowlist, (b) href registrable-domain on an allowlist for that platform (unwrap one layer of known trackers first), and (c) anchor text / URL containing verify|confirm|activate. If more than one candidate or none match the allowlist, DO NOT auto-open — surface it to the phone dashboard for a human tap.

SAFETY GATES (anti-phishing / anti-misfire): every auto-open requires ALL of: expected sender (allowlist), message `internalDate` within ~10 min AFTER the bot triggered the action (correlation by time, already partly done via `since_epoch`), domain allowlist match, and a claim in the shared store keyed by Gmail `message.id` so the OTHER live Claude session never opens the same single-use link (double-open = dead token). Keep OTP extraction keyword-anchored (already done) so order numbers aren't mistaken for codes.

CONFIG CHANGE YOU MUST MAKE for "always-on": set the Google Cloud OAuth app publishing status to "In production" (not "Testing"). This is the single most important operational fix — see risks.

**Alternatives:** - Gmail push via Pub/Sub `watch()` instead of polling: lower latency, but needs a public HTTPS webhook endpoint — overkill and worse for a LAN-only Dockerized box; polling is correct here. - IMAP via app password: simpler auth, no OAuth consent screen, no 7-day expiry — but requires 2-Step Verification + an app password, gives broader mailbox access than readonly, and is being deprecated/restricted by Google for many setups; OAuth readonly is the cleaner least-privilege choice. - fetch/httpx to open the link (rejected): breaks session-bound and Cloudflare-gated verify pages, mishandles click-trackers, and risks consuming single-use tokens out of context. - gmail.metadata scope (rejected): cannot read message bodies, so it can read neither OTP codes nor link URLs.

**Risks:** See risks field above — the dominant one is the 7-day testing-mode refresh-token expiry breaking an always-on system, fixed by publishing the app to production.

**Decisions for user:** A) Publishing status: switch the OAuth app to "In production" to get a non-expiring refresh token (recommended), accepting the one-time unverified-app warning — vs staying in Testing and re-authenticating every 7 days. B) Auto-open verification links vs assist-only: do you want the bot to auto-navigate the verify link when sender+domain+time all match, or always just push the link to the phone dashboard for you to tap? Recommend auto-open ONLY for a small allowlist of trusted ATS senders (greenhouse, lever, workday) and human-tap for everything else. C) Confirm the hard rule that only you@example.com is ever authorized (enforce by checking the token's email against config at startup and refusing otherwise).

**Tools/libs:** google-api-python-client + google-auth-oauthlib (already in use) for Gmail REST. OAuth client type: Desktop app, token cached in token.json (already done). Gmail query operators for polling: `newer_than:1h from:no-reply@greenhouse.io subject:"verify"`. Standard-library `email`/`html.parser` or BeautifulSoup to extract `<a href>` from the HTML MIME part (current code only concatenates decoded text — add real anchor extraction). Playwright `page.goto()` on the existing persistent context for the actual click. No new restricted scope, no server-side Gmail storage.


## account-creation

**Recommendation:** Scope reality first: most "accounts" in Vipul's funnel are NOT needed. Greenhouse (src/adapters/greenhouse.py already notes "no login required") and Lever are single-page, accountless applies — do NOT build account creation there. Accounts only matter for Workday tenants, Oracle Recruiting/Taleo, iCIMS, SmartRecruiters, and the job boards (LinkedIn/Naukri/Indeed) that already have manual sign-in. So account-creation is really a Workday-and-a-few-ATS problem, not a universal one.

AUTOMATE (deterministically, no LLM in the loop): the mechanical signup form fill. A Workday "Create Account" tab is just email + password + confirm-password + a "I have read privacy policy" checkbox. This is pure form-filling the existing stack already does — reuse form_filler.py, don't route it through brain.py (the LLM must never see or type the password; keep browser.type_secret as the only path, same pattern as workday.login()). Build a dedicated `create_account(browser, secrets)` method on BaseAdapter (currently only login() exists; the "Create Account" tab in workday.py line 44 is noted but NOT wired) and a shared helper that: clicks Create Account tab, types email via type_secret, generates OR reads a per-tenant password, ticks consent, clicks submit.

HAND TO HUMAN (the walls) — three categories, surface each as a distinct dashboard tick:
1. CAPTCHA / Cloudflare Turnstile / reCAPTCHA on the signup submit. Already-observed reality: Workday + datacenter IP = block. Do NOT attempt solving. Detect the challenge (iframe[src*=recaptcha], [data-automation-id] turnstile, Cloudflare interstitial) and pause → "Solve the check on your phone, tick done."
2. Email-verification LINK (not code). This is the biggest current GAP: gmail_otp.py only extracts 4-8 DIGIT codes (_CODE_RE). Workday/Oracle/iCIMS account activation is usually a "Verify your email" LINK, not a digit code. You must EITHER extend gmail_otp.py to extract the verification URL (regex for https://…workday/myworkday/<tenant>…verify/activate links, scoped to sender domain + recent timestamp + subject contains "verify"/"activate"/"confirm") and auto-open it in the persistent browser, OR — safer given anti-bot — show the link on the dashboard for the human to tap. Recommend: auto-extract the link, but let the human tap it from the phone (one tick) so the activation click comes from a human gesture.
3. 2FA / phone/SMS verification (some iCIMS, LinkedIn) — always human.

CROSS-SESSION DEDUP: Before creating any account, check the shared store (the coordination store mentioned for the parallel Claude session) keyed by (ats, tenant_host). Workday is per-tenant (workday.py already keys creds WORKDAY_<COMPANY>_*): one account per tenant host, reused across all jobs at that employer. Record account state (none|creating|pending_verify|active) so you never create a second account or race the other session. This also solves "don't double-apply": the account record is the natural lock.

CONCRETE per-ATS verdict:
- Workday: scriptable signup form; blocked by reCAPTCHA (frequent) + email-verify link. ~50-70% auto, rest human. Per-tenant account, highest value to automate.
- Oracle Recruiting Cloud / Taleo: scriptable form; email-verify link; occasional CAPTCHA. Similar to Workday.
- iCIMS: scriptable but aggressive bot detection + sometimes phone verify → lean human.
- SmartRecruiters / Ashby: often social/SSO or accountless → mostly skip account creation.
- Greenhouse / Lever: NO account — do not build this at all.
- LinkedIn/Naukri/Indeed: these already have login() adapters; account creation on these is heavily CAPTCHA/phone-gated → human-only, one-time manual setup, then store credentials.

Default stance: auto-fill the signup form, auto-generate+store the password, then STOP at the first wall and collect the tick. Never try to beat a CAPTCHA or click an activation link headlessly from a datacenter IP.

**Alternatives:** - CAPTCHA-solving services (2Captcha etc.): rejected — ToS violation, ongoing cost, and solved accounts still get flagged from a datacenter IP; doesn't fix the root problem.
- Disposable/alias emails (e.g. +tags or temp-mail) to bulk-create: rejected — hard rule requires the real personal Gmail; many ATS block disposable domains; and Gmail +tag still routes to the same inbox so gains nothing while looking suspicious.
- A universal auto-signup engine for every site: rejected — most of the funnel (Greenhouse/Lever) needs no account, and the job boards are CAPTCHA/phone-walled; a universal engine is wasted effort vs a focused Workday/Oracle path.
- Full headless autonomous activation (bot clicks the email link + beats the CAPTCHA): rejected — directly contradicts the already-observed anti-bot reality; this is exactly what the "human taps the wall from phone" design exists to avoid.
- Residential proxies to dodge detection: out of scope for a personal single-user tool, adds cost/complexity, and still leaves email-verify + CAPTCHA; the human-in-the-loop tick is simpler and legitimate.

**Risks:** See risks field above (schema duplicate — consolidated there).

**Decisions for user:** 1. Auto-create accounts at all, or only auto-fill the form and have the human click the final "Create account" + solve the wall? (Recommend: auto-fill + human clears walls.) 
2. Password storage: accept plaintext .env for speed, or require encrypted store (keyring/age) before enabling auto-signup? Security tradeoff is real — recommend encrypted if you turn this on.
3. Email verification: auto-open the extracted link from the bot, or surface the link on the phone dashboard for the human to tap? (Recommend human-tap for IP/gesture legitimacy.)
4. Which ATS are even worth it: confirm you only want Workday + Oracle account automation, and that Greenhouse/Lever (accountless) and LinkedIn/Naukri/Indeed (one-time manual signup) are explicitly out of scope for auto account-creation.
5. Auto account-creation only on-demand (a target job needs it) vs pre-creating at known employers? Recommend on-demand only.

**Tools/libs:** Reuse what exists — no new heavy deps:
- form_filler.py + browser.type_secret for the signup form (keep passwords out of brain.py/LLM entirely).
- Extend gmail_otp.py: add a verification-LINK extractor alongside the existing _CODE_RE (digit-code) path. Use Python stdlib re + urllib to pull the activation URL; scope by sender domain, subject keyword (verify|activate|confirm|complete), and a recent internalDate so you don't open a stale link. The Gmail API scope is gmail.readonly — fine for reading links, no new scope needed.
- Password generation: Python secrets module (secrets.token_urlsafe) for per-tenant passwords.
- Credential storage: start with the existing .env pattern (WORKDAY_<COMPANY>_EMAIL/PASSWORD, already in workday.py). For many auto-created accounts, graduate to an encrypted local store — recommend the `keyring` lib (OS keychain) or an age/sops-encrypted file, NOT plaintext .env, since the bot will accumulate dozens of passwords.
- Shared coordination/dedup store: whatever the two Claude sessions already share (a SQLite file is ideal — atomic, supports a UNIQUE(ats,tenant) constraint as the anti-double-account lock).
- Challenge detection: Playwright locators for iframe[src*='recaptcha'], Cloudflare Turnstile widgets, Oracle/Workday verification-code inputs (workday.py already detects input[data-automation-id='verificationCode']).
Explicitly do NOT use: CAPTCHA-solving services (2Captcha/Anti-Captcha) — against ToS, costs money, and still flags the account; temporary/disposable email services — Vipul must use his real you@example.com per the hard rule, and disposable domains get signups rejected anyway.


## forgot-password-flow

**Recommendation:** RECOMMEND AGAINST fully-autonomous forgot-password → set-known-password → login. Instead ship a narrow "semi-automated reset" that reuses machinery you already have, and treat the risky parts as human-tapped walls (same pattern as CAPTCHA/2FA).

WHY NOT FULL AUTO: A password reset is, to a fraud/risk engine, indistinguishable from an account takeover attempt — unrecognized device + datacenter/Docker IP + automated timing + repeated resets is the exact signature these systems lock on. Running it headless-in-Docker (your observed worst case) makes it worse. The downside is asymmetric: a failed form-fill costs a retry, a tripped reset flow can soft-lock or permanently restrict a real account tied to the user's real identity and email.

THE SAFE DESIGN (build this):
1. Classify the wall. Add a `PasswordState` to the shared coordination store per (site, account): NONE / HAS_ACCOUNT / NEEDS_RESET / RESET_PENDING / READY. The adapter detects "wrong password" / "account exists, sign in" and sets NEEDS_RESET instead of guessing.
2. Bot does ONLY the benign half autonomously: click "Forgot password", submit the email. That request is low-signal and legitimate.
3. Reuse `gmail_otp.py` to fetch the reset artifact. It already extracts links; extend `extract_code`-style logic with a reset-link classifier (match reset/password/secure-link host paths, pick the newest matching mail, and record its message-id so you never replay a stale link). This is the one genuinely good automation here — it removes the tedious copy-paste without touching account security heuristics.
4. Bot OPENS the reset link and fills a new password, but DOES NOT auto-submit. Route the set-new-password step through the existing `human_loop` review gate / phone dashboard: the user sees the live browser, taps "done/submit". "Collect the tick, then apply" applies cleanly to resets too.
5. Password generation + storage: generate a UNIQUE strong password per site with Python `secrets.token_urlsafe`, store it in a real secret store, and have the code (never the brain/CLI — keep `brain.py`'s "AI never sees secrets" invariant) type it via the existing `browser.type_secret`.

PER-ATS REALITY (allowlist, don't blanket-enable):
- Greenhouse / Lever: forgot-password is MOSTLY IRRELEVANT — their apply forms are one-off, accountless submissions. Don't build reset flows for these; you'd be solving a problem that isn't there. Only Greenhouse's optional candidate login (rare) needs it.
- Workday: every company tenant (`<co>.myworkdayjobs.com`) is a SEPARATE account, so you accumulate dozens. Reset is email-link based and works, but sits behind the Cloudflare wall you already confirmed on JLL. Semi-auto (human taps the wall + submit) only.
- Oracle (Taleo / Recruiting Cloud): account-based; legacy Taleo often gates reset behind SECURITY QUESTIONS, which are not automatable from the resume — route fully to human.
- Naukri: reset sometimes via SMS OTP (not in your Gmail reader's reach) → human. Email-link resets can be semi-auto.
- Indeed: heavy Cloudflare + account security; treat reset as human-only.
- EXCLUDE HARD (no reset automation, not even semi): LinkedIn, Amazon, PayPal, and any site where a reset forces phone/app 2FA or device-verification challenges. LinkedIn in particular responds to automated reset attempts with challenge loops and lasting restriction. Your own adapters (linkedin.py, indeed.py) should refuse the reset path and emit a "do this manually on your phone" wall.

**Alternatives:** (a) Full no-human reset automation — rejected: lockout/restriction risk on real accounts is asymmetric and, for LinkedIn/Indeed, likely to get the account flagged; not worth it for a personal job search. (b) Skip resets entirely, always route to the human from the phone — viable and safest, but wastes the one genuinely helpful automation (auto-fetching the reset link via the Gmail reader you already have), so the semi-auto middle path is better. (c) Store one known password in `.env` as today — rejected for multi-account scale and credential-reuse blast radius; acceptable only for the single existing manual-login site. (d) Security-question / SMS-OTP resets (Taleo, Naukri SMS) — not automatable from resume/Gmail; always human.

**Risks:** 1. ACCOUNT LOCKOUT / PERMANENT RESTRICTION: repeated or automated resets trip takeover heuristics. Mitigate with a hard per-account rate cap (e.g. max 1 reset / 24h), exponential backoff, and NEVER retry a reset automatically — surface to human after one failure.
2. CONCURRENCY = SELF-SABOTAGE: the second Claude session triggering a reset INVALIDATES the first session's reset link and compounds the lockout signal. You must serialize resets through the shared store with a lock on (site, account) and the RESET_PENDING state — this is the single most important safeguard given two live sessions.
3. STALE-LINK REPLAY: reset links are single-use and expire fast. Record the triggering request time + email message-id; only open a link newer than the request; mark it consumed. Otherwise you'll open an expired link, mistake it for failure, and re-trigger (→ lockout).
4. CREDENTIAL-STUFFING BLAST RADIUS: a single "known password" reused across all ATS accounts means one ATS breach (they get breached often) compromises every account AND is tied to the user's real email/identity. This is why I insist on unique per-site generated passwords in a vault, not one shared known password.
5. SESSION INVALIDATION: setting a new password typically kills existing sessions — it can log out the persistent headful Chrome profile that currently gets you past some bot checks, forcing a fresh (more suspicious) login. Re-login right after reset, within the same trusted profile, and confirm cookies persist.
6. SECRET EXPOSURE TO THE AI: keep the "brain never sees secrets" invariant — generation, storage, and typing must all stay in code paths, never in the `claude -p` prompt or logs.
7. DOCKER/DATACENTER IP amplifies every one of the above; resets are more detection-sensitive than form-fills, so the "run headful on a residential-ish setup" tradeoff matters even more here than for applying.

**Decisions for user:** 1. One shared known password vs unique-per-site vault (STRONGLY recommend the latter — decide the vault: `pass`, Bitwarden, or OS keyring). 2. Which sites may use even the semi-auto reset path — recommend allowlist {Workday, Oracle, Naukri(email-only)} and hard-exclude {LinkedIn, Indeed, Amazon, PayPal}; confirm. 3. Degree of automation at the final set-password step: human taps submit from the phone (recommended, matches "collect the tick, then apply") vs code auto-submits after review (faster, higher lockout exposure). 4. Auto account-CREATION (adjacent ask): same security tradeoff — recommend generating unique vault passwords and gating email-verification through the Gmail reader + phone tick, never bulk-creating accounts unattended.

**Tools/libs:** Secret storage (pick one, in order of preference): (1) `pass` (GPG-backed) or Bitwarden `bw` CLI — unique password per site, a vault the user already controls; (2) Python `keyring` lib backed by the OS Secret Service / libsecret; (3) worst acceptable: an `age`-encrypted secrets file decrypted at runtime with a passphrase the user enters once per boot. Do NOT keep plaintext passwords in `.env` long-term for this — it's fine for your single current LinkedIn/Naukri login but does not scale to auto-created accounts across dozens of Workday tenants. Password generation: `secrets.token_urlsafe(16)` or a passphrase generator; satisfy ATS complexity rules. Reset-link fetching: extend existing `gmail_otp.py` (same `gmail.readonly` scope — no new permissions needed) with a link classifier + message-id dedupe. Flow driving: existing Playwright `browser.py` + `type_secret`. Gate: existing `human_loop.py` / phone dashboard tick.


## engine-integration

**Recommendation:** Refactor the engine into a per-job SYNCHRONOUS WORKER PROCESS driven by a thin injected IO seam — do NOT try to make it async or run the browser headless. Concretely:

1) THE ONE CHANGE THAT MATTERS: introduce a single injected "Gate" object (a `typing.Protocol` in a new `src/gate.py`) that replaces every `input()` and `print()` in the engine. The engine never touches stdin/stdout again; it calls `gate.*`. Two implementations:
   - `CliGate`: wraps today's behavior (input()/print()/human_loop.review) so the 61 tests and `run.py` keep working unchanged.
   - `ServiceGate`: writes a structured "pause" row + live events to the shared store and BLOCKS by polling until the dashboard records a resolution.
   Thread the gate through `Applicator.__init__` and `Browser.__init__` by dependency injection. This is a ~1-day refactor, not a rewrite.

2) ENUMERATE THE WALLS AS TYPED PAUSE REASONS. The blocking points are already explicit in the code; turn each `input()` into a `gate.pause(reason, payload) -> Resolution`:
   - PRE_LOGIN (applicator.py:58), FORM_REACHED (applicator.py:66), REVIEW (human_loop.review → gate.review(answers, threshold)), BOT_CHECK (browser.wait_past_bot_check print/poll loop), OTP_MANUAL (browser.submit_otp:144 fallback), SUBMIT_CONFIRM (applicator.py:133).
   Make `human_loop.review()` a thin function the `CliGate` calls, and give `ServiceGate.review()` a JSON serialization of the FieldAnswer table (id/label/value/confidence/needs_human/kind) so the phone renders an editable review card and ticks "approve". The existing approval invariant (needs_human && !edited_by_human blocks submit) is reusable verbatim — keep it in both gates.

3) RUN THE WORKER AS A SUBPROCESS, NOT A THREAD IN THE WEB SERVER. The engine uses `sync_playwright()` (browser.py:27). Sync Playwright refuses to run inside a thread that has a running asyncio event loop — which a FastAPI/ASGI dashboard has. So the orchestrator must spawn `python -m src.worker <job_id>` as its own OS process. Communicate via a shared store (SQLite via WAL, or Redis) holding: job queue, live state (current step, last screenshot path, detected fields), pause rows (reason + payload + token), and resolutions. The worker loop: claim job → Browser session → Applicator(ServiceGate) → on wall, write pause row + block-poll resolution → resume → write `_save_record` to the DB (not just applications/*.json).

4) WHAT STAYS UNTOUCHED (this is most of the engine): `brain.py` is already a pure `fields -> answers` function with no user I/O — leave it. Its `claude -p` CLI subprocess backend works fine inside a worker subprocess as long as the worker's env has the logged-in `~/.claude` config (mount it in Docker, don't bake an API key). `form_filler.py`, all `adapters/*` (none call input()), `profile_store.py`, `config.py`, `gmail_otp.py` are untouched. Only `applicator.py`, `human_loop.py`, and two methods of `browser.py` (submit_otp fallback, wait_past_bot_check) change.

5) LIVE BROWSER + WALL-SOLVING FROM THE PHONE = TWO DIFFERENT CHANNELS. Answer-review is a dashboard JSON card (ServiceGate.review). But CAPTCHA/2FA/consent require physically touching the REAL headful Chrome, and screenshots-only can't be clicked. Run the worker's Chrome under Xvfb + x11vnc + noVNC and expose that to the phone for the wall taps; the engine's role is only to emit a "wall is up, here is the VNC view" event and poll a "done" tick. Keep headful + the persistent profile exactly as-is (browser.py:37-48) — that is the anti-bot strategy and must not regress to headless.

**Alternatives:** - Async rewrite of the engine to `playwright.async_api` so it lives inside the FastAPI loop: rejected — large rewrite of browser.py + all adapters, and the single-browser-per-job reality gives no throughput win. The subprocess model is simpler and isolates crashes.
- In-process thread running sync Playwright with its own event loop: technically possible but fragile (loop/thread affinity bugs, one crash kills the dashboard). Rejected in favor of process isolation.
- A full message broker (Celery/RQ/Kafka): overkill for 1–2 concurrent headful browsers on one box. SQLite polling is enough; revisit only at multi-box scale.
- Leaving the engine as a CLI the dashboard shells out to and screen-scrapes: brittle (parsing prompts from stdout), and can't deliver structured live state or the editable review card. The Gate seam gives the same "it still runs as a CLI" property cleanly.

**Risks:** See the risks field above.

**Decisions for user:** 1) WALL INTERACTION MODEL: noVNC live-control of the real Chrome (phone can actually tap CAPTCHA/2FA/consent) vs screenshot-only view (phone can see but not solve). Strongly recommend noVNC — screenshot-only cannot complete the human-tap loop. This is the single biggest decision and it shapes the Docker image (needs Xvfb/x11vnc/noVNC).
2) CONCURRENCY: how many simultaneous applications? Headful Chrome is heavy and the Max subscription `claude` CLI has usage limits shared with your other live session. Recommend 1 (maybe 2) worker processes.
3) AUTO-LOGIN SCOPE: enable stored-password auto-login and auto account-creation/forgot-password, or keep the human doing passwords? If enabled, where do passwords live — OS keyring/encrypted store (recommended) vs plaintext `.env` (current)? Make it opt-in per site, not global.
4) SHARED STORE: SQLite (simplest, single box — recommended to start) vs Redis (only if you later want multi-box or real pub/sub). The same store is where you coordinate with the other Claude session to avoid double-applying (UNIQUE on normalized URL).
5) PAUSE TIMEOUT POLICY: how long a worker waits on a human tick before it parks/releases the job and frees the Chrome instance.

**Tools/libs:** - `typing.Protocol` + dataclasses for the Gate seam (stdlib, no new dep).
- Worker as `subprocess`/`multiprocessing` process spawned by the orchestrator; one process per concurrent application.
- Shared store: SQLite (WAL mode) via stdlib `sqlite3` for a single-box setup; graduate to Redis only if you need multi-box or pub/sub. The DB also serves the "don't double-apply / coordinate with the other Claude session" need via a UNIQUE constraint on normalized job URL that the worker claims before applying.
- Live view/control for walls: Xvfb + x11vnc + noVNC/websockify (lets the phone CLICK the real page). Playwright `page.screenshot()` streamed as events is the fallback low-fidelity view only.
- Progress events: structured JSON rows the dashboard tails (SQLite polling or Server-Sent Events from the dashboard side). No message-broker needed at this scale.
- Keep `rich` for CliGate only.
- Reuse existing `Brain` CLI backend; in Docker mount `~/.claude` (subscription login) read-write.


## adapter-strategy

**Recommendation:** KEEP THE ARCHITECTURE YOU HAVE, HARDEN IT. The current design is already correct for this problem and better than most hand-built scrapers: `form_filler.py` does generic JS-based field extraction (label resolution via `label[for]` -> wrapping label -> aria -> fieldset legend -> placeholder -> name), and adapters only override the 4 things that genuinely differ per-ATS: `login`, `open_form`, `advance` (multi-step Next), and `submit`. `get_fields`/`fill` stay generic. Do NOT grow per-field selector maps per site — that is the maintenance trap. Double down on generic extraction; treat adapters as thin "navigation + submit button" shims.

CONCRETE STRATEGY, in priority order:

1. GENERIC-FIRST, ALWAYS. A new site should run through `GenericAdapter` first with zero code. Only write an adapter when generic demonstrably fails on that ATS family (login wall, multi-step wizard, or a submit button generic can't find). You have ~8 adapters for 8 ATS *families* (Workday/Greenhouse/Lever/etc.), not per-company — that is the right granularity. Resist per-company adapters; Workday already does the right thing by keying creds per tenant (`WORKDAY_<COMPANY>_*`) while sharing ONE adapter.

2. MAKE SELECTORS RESILIENT BY SEMANTIC ANCHOR, NOT CSS PATH. Workday/Greenhouse/Lever expose stable semantic hooks: Workday `data-automation-id`, Greenhouse `#submit_app`/`#apply_button`, Lever `.application-form`. Your adapters already lean on these — good. Rule to codify: prefer, in order, (a) `data-automation-id`/`data-qa`/`data-testid` attributes, (b) `role=` + accessible-name via Playwright `get_by_role`, (c) visible-text `:has-text(...)`, and ONLY as last resort (d) structural CSS/nth-child. Ban brittle class names like `.css-1x2y3z` (emotion/styled-components hashes — they change every deploy). Your `_click_first` taking a selector *list* is the right primitive; always give it 2-3 fallbacks per action ordered by that hierarchy (you already do this in Workday's submit).

3. DRIFT DETECTION = PRE-FLIGHT INVARIANT CHECKS + STRUCTURED OUTCOMES, not exceptions-as-signal. Add to `BaseAdapter` a `health_check(browser) -> AdapterHealth` called right after `open_form`, asserting the adapter's load-bearing anchors exist (e.g. Greenhouse: "application form fields present"; Workday: "wizard footer Next/Submit button present"). If an anchor is missing -> the adapter is drifted/broken -> fall back to human immediately rather than silently filling the wrong form or clicking the wrong button. Record every run's outcome to the shared store (see dimension coordination) as a structured enum: `applied | fell_back_human | adapter_broken | blocked_captcha`. `adapter_broken` is your drift signal; three in a row for one ATS -> flag that adapter for re-tuning.

4. GRACEFUL FALLBACK IS A FIRST-CLASS PATH, NOT AN EXCEPTION HANDLER. Every adapter method should be able to say "I can't do this, hand to human" cleanly. Right now failures surface as exceptions (`RuntimeError("submit button not found")`) and the Workday login swallows errors with a print. Replace both with an explicit fallback signal the applicator catches and routes to the phone dashboard: "Adapter couldn't find the submit button — here's the live browser, click it yourself and tick done." Given the project's whole premise ("collect the tick, then apply"), adapter breakage should degrade to EXACTLY the same human-tap UX you already built for CAPTCHAs — it's free resilience. The submit button not being found is NOT a crash; it's a wall, same as a CAPTCHA.

5. NEVER LET A BROKEN ADAPTER SUBMIT. Your `submit()`-only invariant (comments in greenhouse/workday: "an application is only ever sent inside submit()") is excellent and must be preserved as adapters drift. A drifted `advance()` that mis-identifies the final step is the dangerous failure: it could click "Submit" thinking it's "Next". Mitigation: `advance()` must POSITIVELY identify a Next button AND confirm no Submit button is present before clicking (Workday already checks for Submit first and returns False — make that pattern mandatory in base and in a test). The human approval gate before `submit()` is your backstop; keep it un-bypassable.

6. GOLDEN HTML FIXTURE TESTS AS THE DRIFT TRIPWIRE. You have `tests/fixtures` and 61 passing tests. For each adapter, snapshot a real captured HTML page of that ATS's form into fixtures and assert `extract_fields` + the adapter's anchor selectors resolve against it. When a site redesigns, you re-capture the fixture, the test diff shows you exactly what moved, you fix selectors once. This is the cheapest possible drift-maintenance loop and runs offline (no live site / no bot-detection). Add a tiny `scripts/capture_fixture.py` that saves `page.content()` from a live headful session into `tests/fixtures/<ats>_<date>.html`.

7. USE THE BRAIN (Claude CLI) FOR RECOVERY, NOT ROUTINE. When generic extraction returns suspiciously few fields or `health_check` fails, optionally pass the page's outerHTML/accessibility tree to the brain ("find the submit button selector / list the form fields") as a self-healing fallback before giving up to the human. This is how you avoid writing per-site code for the long tail. Budget-gate it (CLI subscription calls aren't free latency-wise) and cache the brain's selector suggestion keyed by ATS so you don't re-ask every run. Don't make it the primary path — deterministic selectors are faster and auditable.

**Alternatives:** - Per-company/per-field selector maps (YAML of "this field -> this CSS on this company's page"): rejected — O(n) maintenance in the number of employers, exactly the drift treadmill the generic engine exists to avoid.
- Full-LLM "look at the page and fill it" every run (no deterministic adapters at all): rejected as the PRIMARY path — slow, nondeterministic, hard to audit, risky near the submit button, and burns subscription throughput. Kept only as a recovery fallback (rec #7).
- Visual/AI test tools (Testim, Mabl, Applitools) for self-healing selectors: rejected — cost, cloud dependency, and they don't understand the apply/submit invariant that protects you from mis-submit.
- Selenium instead of Playwright: rejected — Playwright's accessible-name locators and persistent-context headful profile (which you already use to beat some bot checks) are strictly better here.
- Centralizing all submit buttons into one generic `submit()` with a big selector list: rejected — the per-ATS submit button is the single most dangerous action; keeping it in a named adapter with ATS-specific anchors + the "no submit during advance" invariant is safer than one mega-list that might match the wrong button on an unknown site.

**Risks:** - SILENT MIS-SUBMIT is the catastrophic risk: a drifted `advance()` clicks "Submit" thinking it's "Next", sending a half-filled application. Mitigation in rec #5 (advance must confirm NO submit button present; human gate before submit). This is the one failure that's worse than not applying.
- data-automation-id / data-testid are stable TODAY but not contractually guaranteed; a major Workday/Greenhouse redesign breaks all tenants at once. Golden fixtures catch it but only after you re-capture — you'll have a window of blind breakage. Accept it; the human-fallback path means breakage = "do it manually from phone," not data loss.
- Generic extraction fails on heavy custom-widget ATS (React dropdowns that aren't `<select>`, typeahead location fields, drag-drop resume uploads). Workday's location/skills fields are the classic case. These will quietly produce wrong/empty answers. Mitigation: `health_check` field-count sanity check + human review gate already shows the user what was filled before submit.
- Brain-as-fallback adds latency and nondeterminism; if over-used it becomes the slow default and burns subscription throughput. Gate it hard and cache its answers.
- Bot detection (the project's stated hard reality) means you often can't even REACH the form to run an adapter, let alone maintain it. Adapter strategy can't fix Cloudflare — don't over-invest in adapters for sites you can't load (Amazon/PayPal/LinkedIn). Prioritize adapter polish on sites that actually open in your headful persistent-profile Chrome (Greenhouse, Lever, many company Workdays) and accept that others are human-driven end-to-end.
- Fixture rot: captured HTML goes stale; a passing fixture test gives false confidence the live site still matches. Re-capture quarterly or on first `adapter_broken` signal, not on a fixed schedule.

**Decisions for user:** 1. Self-healing brain fallback: do you want the Claude-CLI brain invoked automatically when an adapter can't find a selector (slower, nondeterministic, uses subscription throughput), or should adapter breakage always go straight to the human-tap path (faster, fully auditable, more taps for you)? My default: human-tap first, brain fallback only behind an opt-in flag.
2. Drift tripwire strictness: should a failed `health_check` HARD-STOP that application and hand to human, or attempt generic extraction anyway and let you approve/reject at the review gate? I recommend hard-stop to human for `adapter_broken`, generic-attempt for merely "few fields found."
3. How many ATS families to actively maintain. Honest take: focus on Greenhouse + Lever + Workday (reachable, high-volume) and let LinkedIn/Indeed/Naukri/Amazon be mostly human-driven since bot-detection blocks autonomy anyway. Confirm you're OK deprioritizing adapter polish on the walled sites.
4. Coordination format with the other live Claude session: the `adapter_broken`/outcome log doubles as the shared don't-double-apply store — confirm both sessions write outcomes to one shared store (SQLite/JSON) keyed by job URL.

**Tools/libs:** - Playwright's `get_by_role`/`get_by_label`/`get_by_text` (accessible-name locators) — more drift-resistant than CSS; migrate `_click_first` fallback chains toward these.
- Keep the in-page `_EXTRACT_JS` approach (you already have it) — it's the right generic engine; don't replace with an off-the-shelf form library (none handle the ATS long tail).
- pytest + captured-HTML golden fixtures (already have `tests/fixtures`) for offline drift detection. Add `scripts/capture_fixture.py` using `page.content()`.
- The `claude` CLI brain as a selector/field self-healing fallback (you already have `src/brain.py` auto backend) — reuse it, don't add an API dependency.
- Playwright Trace Viewer (`context.tracing.start(screenshots, snapshots)`) on any `adapter_broken` outcome — gives you the exact DOM state at failure to re-tune without reproducing live.
- A small `AdapterHealth`/outcome enum dataclass in `src/models.py` alongside existing `FormField`/`FieldAnswer`.
- Do NOT adopt: Selenium, visual-AI selector tools (Testim/Mabl — overkill, cost), or per-field YAML selector maps per company (maintenance death).


## field-fill-reliability

**Recommendation:** Your current engine (`src/form_filler.py`) is a solid baseline for plain HTML (Greenhouse/Lever/most career pages) but will fail on exactly the hard ATS the user named. Three structural gaps, each with a concrete fix:

1) IFRAMES — `_EXTRACT_JS` runs `document.querySelectorAll('input,textarea,select')` on the top document only. Greenhouse's embedded form, Lever's hosted apply, and many "careers" pages render the form inside an iframe, so you currently extract ZERO fields there. Fix: iterate `browser.page.frames` (Playwright crosses same- and cross-origin frames the DOM cannot), run the extractor in each frame via `frame.evaluate`, and build the Locator with `page.frame_locator(frame_selector).locator(field.selector)`. Tag each field with its frame so fill targets the right one. Do this before anything else — it's the highest-leverage change and unblocks whole platforms.

2) CUSTOM WIDGETS — Workday/React ATS do NOT use native `<select>` or `<input type=date>`. They render ARIA comboboxes, `[role=button][aria-haspopup=listbox]`, react-select typeaheads, and segmented date spinners. Your extractor skips them (no `<select>`/`<input>` match), and `loc.select_option()` throws on them. Fix the extractor to ALSO collect: `[role=combobox]`, `[role=listbox]`, `[aria-haspopup=listbox]`, `[contenteditable=true]`, and Workday's `[data-automation-id]` controls; emit a new kind like `combobox`/`typeahead`/`multiselect`/`date-spinner`. Then add fill strategies per kind:
   - typeahead/combobox: `loc.click()` to open → `loc.press_sequentially(value, delay=40)` (NOT `.fill()`; `.fill()` sets value without the keystroke events the widget listens for) → wait for `[role=option]`/Workday `[data-automation-id='promptOption']` → click the option whose text matches (reuse your existing exact-then-substring matcher from `_fill_radio`). Fallback: `ArrowDown`×N + `Enter`.
   - Workday multiselect: same, but loop options and re-open the prompt between picks.
   - Workday dates: fill the three segment inputs separately — `[data-automation-id='dateSectionMonth-input']`, `dateSectionDay-input`, `dateSectionYear-input` — not one field.

3) FILL-THEN-VERIFY — React controlled inputs silently revert a value if the change wasn't dispatched the way React expects, and re-renders detach nodes mid-fill. Wrap every `_fill_one` in a verify-and-retry loop: after filling, re-read the control (`expect(loc).to_have_value(...)` for inputs; for comboboxes read the rendered selected-option text) and retry up to 3× before recording a note. As the escape hatch for stubborn controlled inputs, use the native-setter injection in-page: `Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(el,v); el.dispatchEvent(new Event('input',{bubbles:true})); el.dispatchEvent(new Event('change',{bubbles:true}))` — but try `press_sequentially` first (more human-like, better for the bot-detection reality in the project context).

Supporting changes:
- Stale `data-jaf-id`: React can strip your injected attribute between extract and fill. Re-extract (or re-assert the tag exists) immediately before filling each step rather than caching, and always re-locate by selector (you already do — keep it; never cache `element_handle()` across a re-render, which your `_fill_radio` currently does).
- Multi-step readiness: before extracting each Workday/wizard step, wait for the loading overlay to clear (`[data-automation-id='activityRingLoader']`, or `page.wait_for_load_state('networkidle')`) so you don't extract a half-rendered step. Your per-step tag-clearing logic is already correct for this.
- Give the brain the widget `kind` and `options` (you pass options already) so for a typeahead it returns option *text* that exists in the list, improving match rate.
- Persist a per-tenant/per-URL selector-override map (small JSON/YAML keyed by host) so hand-tuned Workday selectors survive across runs instead of re-discovering each time.

**Alternatives:** - Full vision/coordinate-driven filling (computer-use, screenshot → click) for every field: rejected as the default — slow, costly on the Claude Max CLI subscription, and flaky on dynamic layouts. Keep it as a last-resort fallback only.
- Selenium + undetected-chromedriver: rejected — doesn't improve fill accuracy over Playwright, duplicates the stack, and the project's blocker is bot-detection + IP, which a driver swap won't fix.
- Accessibility-tree snapshot (Playwright `page.accessibility.snapshot()` / ARIA-only extraction) instead of DOM querying: considered as a complement for labeling custom widgets, but it loses the `data-jaf-id` anchoring and precise selectors you need to fill; better to enrich the DOM extractor with ARIA roles than to switch to the a11y tree wholesale.
- LLM-generates-the-selector per field: rejected — unreliable and expensive per field; deterministic widget-kind classification + a per-tenant override map is cheaper and more stable.

**Risks:** - Native value-setter injection and instant `.fill()` look robotic and can trip the Cloudflare/Workday bot heuristics the project already hit; prefer `press_sequentially` with human-like delay even though it's slower. This is a real tension, not a free win.
- Workday DOM varies per tenant — even with `data-automation-id` conventions, option text and segment layouts differ. No single adapter will cover all tenants; budget for per-tenant tuning and lean on the human-tap gate when a field won't resolve.
- Verify-retry loops can mask a wrong answer as "filled" if the widget accepts arbitrary text (free typeaheads). Treat "typed but no matching option selected" as a FAILURE that pauses for the human, not a success.
- Honesty rule interaction: a typeahead that free-accepts text could let the bot enter an unlisted/invented value (e.g. a skill or location not offered). Constrain typeahead answers to the extracted `options` and skip/escalate when none match — never free-type into a constrained field.
- Cross-origin iframes: Playwright reaches them, but file-upload and some focus operations can behave differently inside frames; test `set_input_files` per-frame.
- Caching `element_handle()` across React re-renders (present in `_fill_radio`) causes stale-node errors under load; re-locate by selector each access.

**Decisions for user:** 1) Keystroke emulation (press_sequentially, slower, stealthier) vs native-setter injection (fast, more bot-like) as the primary combobox fill path — recommend keystroke-first, injection as fallback; confirm you accept the speed cost. 2) Whether to add the vision/screenshot fallback for DOM-unreachable widgets now (extra brain calls on the subscription) or defer until a real site needs it — recommend defer. 3) Whether to invest in a persisted per-tenant Workday selector-override store now vs hand-tuning inline — recommend building the small override map early since Workday is explicitly in scope. 4) Policy for constrained typeaheads with no matching option: hard-stop for human tap (recommended, keeps the honesty rule) vs auto-skip the field.

**Tools/libs:** Playwright (already in use) is sufficient — lean on the parts you aren't using yet: `page.frames` / `page.frame_locator()` for iframes; `locator.press_sequentially(text, delay=...)` (the non-deprecated replacement for `type`) for typeaheads; `locator.get_by_role('option', name=...)` for ARIA listboxes; `expect(locator).to_have_value()` / `to_contain_text()` for auto-retrying verification; `locator.scroll_into_view_if_needed()` before actions. Workday hooks: the `data-automation-id` attribute family (`promptOption`, `pageFooterNextButton`, `dateSection*-input`, `multiSelectContainer`, `activityRingLoader`). For the rare DOM-unreachable widget, reserve a vision fallback via the existing `claude` CLI brain with a screenshot + coordinate click through Playwright `mouse.click(x,y)` — do NOT make this the default path. No new heavy dependency (no Selenium, no undetected-chromedriver) is warranted; it would fragment the stack and not improve fill accuracy.


## legal-ethics

**Recommendation:** Frame the whole system around one defensible legal theory: this is a single real person (Vipul) applying to his own job search, with a human in the loop at every meaningful gate. That framing survives scrutiny; "autonomous bot army mass-applying" does not. Concrete rules to bake in:

1) KNOW THE ACTUAL LIABILITY. Automating logged-in job sites is almost entirely a CIVIL contract (Terms of Service) matter, not a crime. The realistic worst case is account suspension/ban, not prosecution. US CFAA (criminal) case law (hiQ v. LinkedIn 9th Cir.; Van Buren v. US, SCOTUS 2021) protects access to PUBLIC pages and warns against turning ToS breaches into crimes — but two things flip CFAA risk ON: (a) getting past a username/password or CAPTCHA wall, and (b) continuing to access a site AFTER it has explicitly blocked/revoked your authorization (cease-and-desist, hard ban). So the legal exposure is proportional to how much credential/authentication machinery the bot drives itself.

2) TIER THE AUTOMATION BY LEGAL RISK, and make the tier configurable per-action with the human-tap loop you already designed:
   - LOW RISK (do it, automate freely): searching/reading public job listings, pre-filling form fields and screening answers from the resume, navigating, queueing. Pure form-fill assistance on a page the human reaches is barely distinguishable from a browser autofill extension or password manager.
   - MEDIUM RISK (automate, but keep human on final submit — your default): completing applications on sites whose ToS forbid automating the apply flow. Indeed's ToS explicitly prohibits using automation/scripts/bots to automate the "Indeed Apply" process outside its official vendors; LinkedIn prohibits bots/scrapers/automation tools and can restrict accounts. Automating these breaches contract and risks a BAN of Vipul's real account — the thing he needs for his job search. Keep the human clicking the actual "Submit" so the final authorizing act is a human's.
   - HIGH RISK (make it OFF by default, opt-in with an explicit warning, human-in-loop mandatory): auto-login with a stored password, automated ACCOUNT CREATION, and automated FORGOT-PASSWORD. These touch authentication/credential systems directly — the exact fact pattern (breaching password walls) that Bloomberg Law notes has burned scraping defendants hardest, and the zone where CFAA stops being theoretical. Automated account creation also independently violates most sites' "no automated/fake account" and anti-circumvention clauses, and automated password-reset flows can be read by a site's fraud/security system as an account-takeover pattern even when it's your own account — risking a security lock on the real account. Recommendation: the bot may auto-FILL a login form, but a human presses submit; account creation and forgot-password should pause-for-human at the credential/submit step rather than run end-to-end.

3) HARD-STOP RULES TO ENCODE (non-negotiable, they're what keeps it defensible):
   - Honesty is the strongest asset you already have: the brain must never invent experience, metrics, dates, or eligibility (work authorization, salary, notice period). Fabricating answers on an application is misrepresentation that can void an offer or support a fraud claim — far worse than any ToS issue. Keep the existing "answer from profile, never invent" constraint and make "don't know / needs human" a first-class output.
   - STOP AND DO NOT PROCEED once a site has hard-blocked or banned the account — do not rotate IPs/fingerprints to get back in. That's the line between "civil ToS breach" and "accessing after authorization is revoked" (CFAA). Detect ban/block states and surface them to the human instead of evading.
   - Respect CAPTCHA/2FA/consent as human-only (you already do). Do NOT integrate CAPTCHA-solving services — that's the single biggest escalation from "aggressive autofill" to "circumvention."
   - Personal email + official career sites only (already a rule) — keep it; it reinforces the "real individual, legitimate use" story and avoids the work-account/employer-policy problem.
   - Rate-limit to human-plausible volume. Low, human-paced application rates keep you in "power user" territory; thousands/day is what triggers lawsuits and detection.

4) DEFENSIBILITY / PAPER TRAIL. Log every action with timestamp, the human tap/approval, and the data source for each answer, in the shared store. If a site ever asks, the record shows a named individual applying to his own jobs with human oversight — not a scraping operation. This log is also your double-apply dedup mechanism.

**Alternatives:** - "Full autonomy everywhere" — rejected: both technically blocked (Cloudflare/CAPTCHA, already observed) and legally the weakest posture (circumvention + post-ban evasion is where civil risk becomes CFAA risk). The human-tap design is the legally-defensible choice, not just the practical one.
- "Pure scraper, no login automation at all" — safest legally (hiQ/public-data protection) but doesn't meet the goal of actually submitting applications. The tiered human-in-loop model captures most of the value while keeping the human as the authorizing actor at every wall.
- Using official partner APIs/ATS integrations (Greenhouse/Lever/Indeed Apply vendor program) instead of browser automation — cleanest legally but not available to an individual applicant; noted only so Vipul knows the "approved" path exists and that his browser approach is the pragmatic substitute, which is why keeping volume human-plausible and the human on submit matters.

**Risks:** - Account ban is the realistic, likely harm — and it bans the REAL account Vipul needs, which is self-defeating. This is why human-on-submit for login-walled sites isn't just caution, it's self-interest.
- Automated account creation + automated forgot-password are the two features most likely to (a) breach "no automated account / no circumvention" ToS clauses outright and (b) trip fraud/security locks on Vipul's own accounts, and (c) carry the most CFAA color because they drive authentication systems. They're the weakest part of the "it's just autofill" defense.
- CFAA exposure is low for public browsing/autofill but rises sharply if the bot (1) solves/bypasses CAPTCHA, (2) rotates identity to defeat a block, or (3) keeps accessing after an explicit ban. A 2025 commentary line also floats vicarious liability for whoever "directs/controls" an agent to violate CFAA — unsettled, but it means "the AI did it" is not a shield; Vipul is the directing party.
- Honesty failures (hallucinated experience, wrong work-authorization/eligibility answers) are a bigger practical risk than ToS: they can void offers and are genuine misrepresentation. The brain's "never invent" rule is load-bearing.
- This is US-centric analysis; Vipul is in Bengaluru applying partly to Indian platforms (Naukri). India's IT Act and site contracts differ, but the shape is the same: contract/ToS breach, not criminal, as long as no password-wall circumvention or post-ban evasion. Not legal advice — if he's worried about a specific platform he should read that platform's ToS.

**Decisions for user:** 1) Auto-login with stored password: ON or OFF? Recommend "auto-FILL credentials, human presses submit" as the middle ground — gets convenience without the bot being the thing that breaches the auth wall. Pure auto-login is acceptable for a personal account but accept the ban-risk tradeoff knowingly.
2) Automated account creation: recommend OFF by default / human completes the final create step. Decide if the convenience is worth the "automated account" ToS breach + fraud-flag risk on a brand-new account.
3) Automated forgot-password: recommend human-in-loop at the reset step (bot can navigate there, human confirms). This is the highest-risk feature; decide if it's worth automating at all vs. just having the bot open the reset page and hand off.
4) Per-site posture: is Vipul OK with the realistic chance that a given platform bans the account he's applying from? If a platform is high-value (e.g. LinkedIn), bias that platform toward more human steps, not fewer.

**Tools/libs:** No new libraries needed for this dimension — it's policy, not code. Encode it as: (a) a per-action risk tier flag in config (low/medium/high -> auto / human-submit / human-credential-step); (b) a ban/block detector in the browser layer that forces a hard stop (no retry/evasion); (c) an audit log table in the shared store (action, timestamp, human_approval_bool, answer_sources). Deliberately DO NOT add: CAPTCHA-solving APIs (2Captcha/Anti-Captcha), residential-proxy/IP-rotation services, or browser-fingerprint-spoofing beyond the persistent real Chrome profile you already use — each one converts a civil ToS story into an anti-circumvention/CFAA story. Have Vipul skim the actual ToS of his top 3-4 target platforms (Indeed, LinkedIn, Workday-hosted, Naukri) once; ConductAtlas.com indexes the relevant clauses if he wants a shortcut.


## home-network-security

**Recommendation:** THREAT MODEL FIRST (be honest about what you're actually defending against). This is a single-user service on a home LAN behind a consumer NAT router. The realistic adversaries, in order: (1) YOU accidentally exposing it to the public internet — a port-forward, a UPnP auto-mapping, `docker run -p` binding 0.0.0.0, or ngrok/Cloudflare-tunnel you set up "just to test from outside"; (2) another device/person on the same WiFi (guest, roommate, a compromised IoT gadget) reaching the dashboard and seeing a logged-in browser + "Apply" buttons wired to Vipul's real accounts; (3) the box itself being stolen/imaged, exposing plaintext passwords, Gmail token.json, and session cookies at rest. NOT in the realistic model: nation-state MITM on your own LAN, or sophisticated remote attackers (NAT already blocks inbound). So the whole job is: never leak to the internet, add a real auth wall for LAN peers, and stop storing cleartext secrets. In that order.

CONCRETE STACK I RECOMMEND:

1) BINDING — bind the app to the LAN, not 0.0.0.0, and never port-forward. Run uvicorn/FastAPI with `--host 0.0.0.0` ONLY inside the container, and publish with an explicit host-IP bind in compose: `ports: ["192.168.x.y:8443:8443"]` (not `"8443:8443"`, which binds all interfaces including any future VPN/public NIC). Add `network_mode` left as default bridge. Disable UPnP on the router (this is the single highest-value action — it stops the app or any container from auto-opening a WAN port). Do NOT use ngrok/cloudflared/localtunnel for "phone access"; you're on the same WiFi, you don't need them, and they punch a public hole. If Vipul ever wants off-WiFi access, the correct answer is Tailscale (see decisions).

2) AUTH — put a single-user password wall in front of EVERYTHING, including the live-browser view and any WebSocket. Do not hand-roll. Use FastAPI with a signed session cookie (`itsdangerous`/Starlette `SessionMiddleware` with a random 32-byte secret) and one bcrypt/argon2 password hash (via `passlib[argon2]` or `argon2-cffi`) stored in the secret store, not in code. HTTP Basic Auth is acceptable as a minimal fallback but only OVER HTTPS (Basic sends base64 cleartext). Critically: gate the WebSocket/live-view endpoint too — people forget WS upgrades bypass the HTML login. Add a CSRF token or SameSite=Strict + Origin-header check on the state-changing "tick done / apply" POSTs, because a malicious page on another LAN device could otherwise CSRF your localhost dashboard. Rate-limit login (slowapi) to kill brute force.

3) HTTPS — yes, use TLS even on LAN, because (a) you're sending a password and a session cookie, and (b) the live-browser view leaks everything on screen. Two good options: EASIEST is Caddy as a reverse proxy in front of uvicorn with `tls internal` — Caddy runs its own local CA and auto-issues/renews certs, no manual openssl. You then install Caddy's root CA on the phone once (one tap in iOS/Android profile settings) and get a green lock with zero warnings. Alternative: `mkcert` to generate a locally-trusted cert for the box's LAN IP + a `.local` name. Plain self-signed works but every phone visit throws a scary warning and users click-through-trained themselves into ignoring MITM warnings — avoid. Bind the LAN IP into the cert SAN; browsers reject bare-IP certs without it.

4) CONTAINER SECURITY — run the app as a non-root UID (`USER 1000` in Dockerfile; the Playwright base images support this), add `read_only: true` rootfs with explicit `tmpfs` for /tmp and the Chrome profile dir, `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`, and a tight `--memory`/`--pids-limit`. Do NOT mount the Docker socket into the container. Keep the Playwright/Chromium container on its own user-defined bridge network; only the reverse proxy is published to the host. Note the project's own observation: Docker makes bot-detection WORSE, so you may end up running the browser on the host and only the dashboard/API in a container — in that split, the browser process is the thing holding the logged-in cookies, so apply the at-rest protections (below) to the host's `.auth/` dir regardless.

5) SECRETS AT REST — this is the current weakest point and the easiest real compromise. Right now `.env` holds LinkedIn/Naukri/Indeed passwords in cleartext, `.gitignore`'d but world-readable on disk, and there's Gmail `token.json` + logged-in cookies in `.auth/`. Fixes, cheapest-first: (a) immediately `chmod 600 .env token.json credentials.json` and `chmod 700 .auth/`, and verify the box's disk is encrypted (Fedora LUKS full-disk; if not, that's the biggest at-rest gap). (b) For the new "stored password for auto-login" feature the user asked for: do NOT keep adding cleartext to `.env`. Encrypt the credential blob with `age`/`sops` using a key that only exists in the OS keyring, OR use the Linux Secret Service via the `keyring` Python lib (GNOME Keyring/KWallet) so passwords are encrypted at rest and only decrypted in-process. Minimum bar if that's too much: a single master-password-derived key (argon2 → Fernet, `cryptography` lib) that Vipul types once at dashboard login to unlock the vault in memory — nothing site-password sits on disk in cleartext. (c) The config.py comment "secrets are never written to disk / never sent to Claude" is already a good invariant — keep it: never pass raw passwords into the `claude` CLI prompt or logs; scrub screenshots/logs of credential fields before they hit the dashboard.

6) LOGGING/ARTIFACTS — the dashboard shows screenshots and a live browser. Screenshots in `screenshots/` and `applications/*.json` can capture typed passwords, OTP codes, and full PII. Treat that dir as secret (0700), auto-expire it, and redact password/OTP fields before rendering to the phone.

**Alternatives:** Plain self-signed cert (rejected: warning fatigue; use a local CA instead). HTTP-only on LAN "because it's just my WiFi" (rejected: you're sending a password + a live screen view; any WiFi peer or rogue IoT device sniffs it). ngrok/Cloudflare Tunnel for phone access (rejected: punches a public hole into a service wired to your real accounts; Tailscale is the private equivalent). No auth, relying on "only my devices are on WiFi" (rejected: guest devices, IoT, and CSRF from a browser tab all defeat this). Keeping passwords in `.env` cleartext (rejected for the new stored-password feature: single at-rest compromise = account takeover; the current invariant of never-to-disk should be preserved, not abandoned). Docker secrets / swarm secrets (viable but heavier than needed for single-node; keyring or sops+age is simpler and encrypts at rest too).

**Risks:** See risks field above — primary ones: confused-deputy dashboard needing CSRF+WS auth, stored-password downgrade, cert-warning fatigue, accidental internet exposure via UPnP/port-forward/tunnel, long-lived Gmail token, and host-run browser escaping container hardening.

**Decisions for user:** (1) LAN-only, or also reachable off-WiFi? If LAN-only (recommended), do nothing but bind to the LAN IP and never port-forward. If you want phone access from outside the house, use Tailscale (private WireGuard mesh, no public port, MagicDNS + its own auth) — NOT a port-forward or ngrok. (2) Auto-login / auto-account-creation / forgot-password: opt in per-site or not at all? Recommend default OFF, and when ON, store creds only in the encrypted vault (keyring/sops), never `.env`. (3) Vault unlock model: type a master password at dashboard login each session (most secure, slightly annoying) vs. OS-keyring auto-unlock (convenient, tied to the logged-in desktop session). (4) Is the Fedora host's disk LUSK/LUKS-encrypted? If not, encrypting it is the highest-value at-rest fix and should happen before storing any passwords. (5) Single shared password for the dashboard is fine for one user; confirm you don't need multi-user — if you do, the model changes.

**Tools/libs:** Caddy (reverse proxy, `tls internal` local CA) OR mkcert for certs; FastAPI + uvicorn behind it; Starlette SessionMiddleware + itsdangerous for signed cookies; passlib[argon2]/argon2-cffi for the single password hash; slowapi for login rate-limiting; python `keyring` (Secret Service) or sops+age or cryptography/Fernet for the encrypted credential vault; Tailscale (only if off-LAN access is wanted); Docker Compose with host-IP port binding, non-root USER, cap_drop ALL, no-new-privileges, read_only rootfs. LUKS full-disk encryption on the Fedora host.


## observability

**Recommendation:** Make a single `application_id` the spine of everything, then capture a structured event stream + rich artifacts per application. Concrete plan, grounded in the current code:

1) ONE id per application, ONE run directory. Today `applicator._save_record` and the screenshot block each call `int(time.time())` independently (src/applicator.py), so the record filename and the screenshot filename do NOT match — there is no reliable way to tie a screenshot to its record. Fix: generate `app_id` once at the top of `Applicator.apply()` (a ULID or `YYYYMMDD-HHMMSS-<platform>-<rand4>`), and write every artifact under `runs/<app_id>/`:
   runs/<app_id>/record.json, events.jsonl, dom/<step>.html, shots/<NN>-<phase>.png, trace.zip, console.log, network.jsonl, error.txt. This single change makes the dashboard's "see what happened on this application" view trivial — one folder = one story.

2) Structured event log (events.jsonl), not print(). The code is full of `print(...)`; `logs/` is empty. Replace prints with a thin logger that appends one JSON object per line to `runs/<app_id>/events.jsonl` AND to a global `runs/events.jsonl`. Each event: `{ts, app_id, step, phase, level, event, ...fields}` where phase ∈ {start, login, open_form, extract_fields, brain_answer, human_gate, fill, advance, screenshot, submit, save, pause_wall, error, done}. This JSONL stream is exactly what the phone dashboard tails for the live "steps" view — append-only, one line = one UI row. Keep human-readable console output too (rich), but the dashboard reads JSONL, never stdout.

3) Playwright tracing — turn it ON always, one line of setup, highest debug value for cost. In Browser.start(), after context creation: `self.context.tracing.start(screenshots=True, snapshots=True, sources=True)`, and on close/stop write `self.context.tracing.stop(path=runs/<app_id>/trace.zip)`. `playwright show-trace runs/<id>/trace.zip` gives a full DOM+network+screenshot timeline — the best possible answer to "why did this one fail." This is a desktop post-mortem tool (see risks), not a phone view.

4) Screenshot every step, full-page, not just once at the end. Today only one end-of-run screenshot is taken. Call `page.screenshot(full_page=True)` on each step boundary and on every pause/failure into shots/<NN>-<phase>.png. For the phone view also emit a small JPEG thumbnail. The latest shot is what the dashboard shows beside the live steps.

5) Capture console + network via page listeners so bot-walls are visible as data. In Browser.start() attach `page.on('console', ...)`, `page.on('requestfailed', ...)`, `page.on('response', ...)` into in-memory ring buffers; flush to console.log / network.jsonl on any pause or failure. This is how "Cloudflare blocked us" becomes concrete: you see the 403/429 to the Turnstile/challenge endpoint instead of guessing. Extend browser.wait_past_bot_check() to log a `pause_wall{kind: bot_check}` event with the current title/URL and a screenshot, so every wall the human taps on the phone is a timestamped, screenshotted audit entry.

6) A closed outcome/reason taxonomy — this IS the failure-debugging view. Every application ends with exactly one `outcome` and (if not submitted) one `reason`: outcome ∈ {submitted, dry_run, cancelled, blocked, error}; reason ∈ {BOT_WALL, CAPTCHA, AUTH_REQUIRED, TWO_FA, NO_FIELDS, SELECTOR_MISS, SUBMIT_FAILED, TIMEOUT, GMAIL_OTP_FAIL, HUMAN_CANCELLED, BRAIN_ERROR}. Classify at the existing branch points in applicator.py (the "No application-form fields were found" branch → NO_FIELDS; cancel → HUMAN_CANCELLED; wait_past_bot_check timeout → BOT_WALL; adapter.submit exception → SUBMIT_FAILED). The dashboard renders this as a one-glance reason badge per application; without a closed set you get free-text noise you can't filter or chart.

7) A queryable index so the dashboard lists all applications without scanning folders. Write every finished application as one row into SQLite `runs/observability.db` (tables: applications, events) in WAL mode, in addition to the per-run files. SQLite WAL cleanly handles the two concurrent Claude sessions reading/writing, and doubles as the de-dup coordination surface the project needs (a UNIQUE index on normalized job URL answers "already applied?"). The dashboard then does `SELECT ... ORDER BY ts DESC`.

8) Enrich record.json (keep the existing per-field provenance — field_id/label/value/confidence/needs_human/edited_by_human is good). Add: app_id, started_at/ended_at/duration_s, outcome, reason, platform, job_url, git-style event count, and an `approvals` list (which human tick, from which device/phone session, at what time, cleared which wall). That last part is the audit trail for "collect the tick, then apply" — prove a human approved before an irreversible submit.

Minimal module to add: src/observe.py exposing `start_run(app_id, meta) -> Run`, `run.event(phase, **fields)`, `run.shot(page, phase)`, `run.snapshot_dom(page, step)`, `run.capture_debug(page, exc)`, `run.finish(outcome, reason)`. Thread one `run` object through Applicator and Browser. ~150 lines, no new infra.

**Alternatives:** - OpenTelemetry + a local collector/Jaeger: rejected — single-user, local-only, no trace backend to justify it; it adds a daemon and a learning curve for zero benefit over JSONL + SQLite.
- Logging only (no screenshots/trace): rejected — for browser automation behind Cloudflare, text logs alone rarely tell you WHY a page failed; the visual trace is where the answer actually is. Screenshots+trace are the load-bearing artifacts here.
- Full HAR capture via record_har_path instead of response listeners: viable and complete, but heavier on disk and captures everything including secret-bearing requests; the targeted response/requestfailed listeners give you the diagnostic signal (status codes, challenge endpoints) with less PII surface. Offer HAR as an opt-in "deep capture" flag for a hard-to-debug site.
- Postgres/Mongo for the index: rejected — overkill for one user on one box; SQLite WAL is simpler, file-based, and already handles the two concurrent sessions.
- Keeping the timestamp-filename scheme and correlating by nearest-time: rejected — it's the current bug; a shared app_id is strictly better and simpler.
- True live video (noVNC over Chrome's remote-debug port, or WebRTC screen capture): the "real" version of the phone live view, but a separate substantial build with its own failure modes; screenshot-polling is the right first cut and belongs to the UI dimension, not logging.

**Risks:** - PII everywhere in these artifacts. Full-page screenshots of filled forms, record.json answers, and DOM snapshots contain Vipul's name, email, phone, and every screening answer in plaintext on disk. The dashboard serving these over LAN WiFi means anyone who finds the port sees it all. This is the single biggest risk of adding observability — you are materializing the resume to disk and to the network.
- Secret leakage into logs. Passwords/OTP are isolated today (type_secret/submit_otp never return to the AI), but a naive "log the page DOM / log all network POST bodies" will capture the typed password field value and OTP in network.jsonl. You MUST redact: never log request POST bodies for login/OTP endpoints, scrub values of input[type=password], and keep a denylist of env values (.env) that get masked in every log line.
- Disk growth. trace.zip (often several MB) + full-page PNG per step + DOM per step, across dozens of applications, grows fast and silently. Without rotation you fill the disk. Need a retention policy (keep last N runs or N days; always keep failed runs longer than succeeded ones).
- Trace viewer is not phone-friendly. trace.zip and HAR are laptop post-mortem tools. Don't try to render them in the phone dashboard; the phone gets events.jsonl + latest screenshot + reason badge only. Set that expectation or you'll over-build the mobile UI.
- Console/network listeners only cover the Playwright-driven context. When the human manually solves a wall IN that same persistent window it's still captured (good), but if they open a different Chrome tab/window it is invisible to the logs.
- Screenshot-polling "live view" is not real video — 1-2 fps, and capturing while the human is actively typing on the page can race. Fine for observability, not a smooth mirror.
- Writing events synchronously on the hot path (every field fill) can add latency / slow the already-slow headful flow; buffer and flush, and never let a logging failure crash an application attempt (wrap all observe calls so they can't raise).

**Decisions for user:** 1) Retention: how long to keep run artifacts and how much disk to budget? Recommend keep last 50 runs or 14 days, keep failed runs 2x longer. User picks the numbers.
2) PII-at-rest: plaintext run dirs, or encrypt artifacts at rest / auto-purge after submit? At minimum confirm runs/ and screenshots/ are in .gitignore (verify — screenshots/ and applications/ currently are not clearly ignored) so no resume data is ever committed.
3) Dashboard exposure + auth: bind to 127.0.0.1 and reach the phone via an SSH/tailscale tunnel (safer), or bind to the LAN IP for same-WiFi convenience? If LAN, it needs at least a shared token — screenshots contain full PII. This is a real security choice, not cosmetic.
4) Redaction aggressiveness: is it acceptable to log the brain's full field answers (they contain PII) in events.jsonl, or should answer values be masked in the shared/global log and kept only in the per-run record.json? 
5) "Live browser on the phone": accept screenshot-polling (cheap, ships now) or invest in true live streaming (noVNC/WebRTC — a separate, heavier workstream)? This decides scope of the whole observability/UI boundary.
6) SQLite index doubles as the de-dup coordination store shared with the other live Claude session — confirm both sessions point at the same runs/observability.db path (WAL mode) so "don't double-apply" and the audit index are the same source of truth.

**Tools/libs:** - Playwright built-in tracing: context.tracing.start/stop → trace.zip, viewed with `playwright show-trace` (already a dependency; zero new deps, highest ROI).
- Playwright page.screenshot(full_page=True) and page.on('console'|'requestfailed'|'response') event listeners for console/network capture. Optionally context.new_context(record_har_path=...) for a full HAR, but the per-response listener is lighter and enough.
- structlog (or stdlib logging + a tiny JSON formatter) for events.jsonl. structlog is the clean choice; do NOT reach for OpenTelemetry — there is no backend to ship spans to, it is local-only single-user, OTel is pure overhead here.
- stdlib sqlite3 in WAL mode (`PRAGMA journal_mode=WAL`) for runs/observability.db — no server, handles the two concurrent sessions, also the de-dup store.
- rich (already a dep) for the human-facing CLI tables; keep it for stdout only, dashboard reads JSONL/SQLite.
- ulid-py or python-ulid for sortable ids (or just a timestamp+random string, no dep).
- For the phone "live browser" view: screenshot polling (1-2 fps JPEG to the dashboard) is the pragmatic, observability-grade option. True live video (noVNC over the Chrome debug port, or WebRTC) is a separate hard build — do not bolt it onto the logging layer.


## docker-compose-design

**Recommendation:** Do NOT over-decompose. Run 4 services (optionally 5), and deliberately KEEP the browser + worker + noVNC in ONE container, because three things must be co-located on the same display and filesystem: the Playwright persistent Chrome context, the X display that noVNC streams, and the `claude` CLI subprocess that reads ~/.claude. Splitting these across the network buys nothing and adds fragile CDP/X hops.

SERVICES (compose):
1. `worker` (build from existing /home/vipxl3/job-automation) — the real engine. Inside it, supervisord runs: Xvfb on :99, a lightweight WM (fluxbox), x11vnc bound to that display, websockify/noVNC on 6080, and the Python applicator loop launching headful Chromium via Playwright under DISPLAY=:99. This is the one container that must mount ~/.claude (CLI subscription auth), the persistent Chrome profile, and .env. Exposes noVNC :6080 internally only.
2. `dashboard` (new, FastAPI + uvicorn) — phone-facing REST + an SSE (or WebSocket) stream of live steps, plus serves the static PWA. Talks to the DB and to the worker only through the shared DB/queue, never by importing worker code. Internal :8000.
3. `db` (postgres:16-alpine) — the shared coordination store. Use Postgres, not SQLite-on-a-bind-mount: you have TWO writers (this worker + the other live Claude session) and a separate dashboard reader/writer; SQLite file-locking across containers on a bind/NFS mount is exactly where you get corruption and "database is locked". Postgres LISTEN/NOTIFY also gives you the resume signal for free, so you can skip Redis.
4. `proxy` (caddy:2-alpine) — single LAN entry point. Reverse-proxies / → dashboard:8000 and /live/ (websocket upgrade) → worker:6080. One URL/port for the phone, and Caddy terminates TLS so you get a secure context.

OPTIONAL 5th: `scheduler` — do NOT add one yet. Put job-search polling in an APScheduler thread inside the worker; promote to its own service only if you later want it to survive worker restarts independently.

HOW THEY COMMUNICATE (the human-in-the-loop path):
- Replace the current CLI human_loop (input()) with a DB-backed gate. When the worker hits a wall, it INSERTs a row into a `pending_actions` table (step description, screenshot path, kind=captcha|2fa|consent|submit, status=waiting) and BLOCKS on `LISTEN resume_<id>` (or a 1-2s poll).
- Dashboard shows that row + the live noVNC pane; the phone user does the human bit in the live browser and taps "Done" → POST /actions/{id}/resume → dashboard UPDATEs the row and NOTIFYs → worker wakes and applies. "Collect the tick, then apply" falls straight out of this.
- Live step feed: worker writes step events to an `events` table; dashboard tails them and pushes to the phone over SSE. SSE beats WebSocket here — one-way, trivial to reconnect, no extra lib.
- De-dup with the other Claude session: a `claimed_jobs` table with a UNIQUE constraint on (platform, job_id) and an INSERT ... ON CONFLICT DO NOTHING claim before any apply. That is the "shared store" coordination the task asks for.

NETWORKING FOR THE PHONE (same WiFi):
- One user-defined bridge network (e.g. `jobnet`); services reach each other by service name. Publish ONLY the proxy port to the host: `ports: ["0.0.0.0:8443:8443"]`. Everything else (db 5432, dashboard 8000, noVNC 6080) stays on the internal network, unpublished.
- Phone connects to https://<host-LAN-IP>:8443. Find the IP with `ip -4 addr` / `hostname -I`. Recommend a DHCP reservation so it stops moving.
- TLS: generate a cert for the LAN IP with mkcert and install mkcert's root CA on the phone once. You want HTTPS because noVNC's clipboard and any future WebAuthn/passkey need a secure context, and iOS Safari is hostile to mixed content. Plain http on the LAN also works if you skip clipboard/passkey — call that out as the low-effort fallback.
- noVNC embeds in the dashboard as an <iframe src="/live/vnc.html">; Caddy must pass the websocket upgrade on that path (Caddy does this automatically with reverse_proxy).

**Alternatives:** - Redis for the queue/pubsub: rejected — Postgres LISTEN/NOTIFY covers resume signals and you already need Postgres, so Redis is a service with no payoff at this scale.
- Separate `browser` service exposing CDP, with `worker` connecting over the network: rejected for the all-in-Docker case — it splits the persistent profile, the X display, and the claude CLI across containers for zero benefit and more breakage. (CDP-over-network only makes sense in Option B, to reach a HOST browser.)
- Dedicated `scheduler` container: deferred — APScheduler inside the worker is enough until you need independent restart semantics.
- Traefik/nginx instead of Caddy: fine, but Caddy's automatic websocket passthrough and one-line local TLS make it the least-effort single entry point.
- `network_mode: host` for everything to simplify LAN access: rejected as default — it exposes Postgres/noVNC directly on the LAN; only use host networking on the worker in Option B to reach a host-side Chrome.

**Risks:** 1. BIGGEST: containerizing headful Chrome makes bot detection WORSE (already observed on JLL Workday) — virtual display, no GPU, Linux UA, datacenter-ish fingerprint. A fully Dockerized browser may hit Cloudflare/Turnstile walls on nearly every site, turning "mostly autonomous" into "human taps constantly." The compose topology can't fix this; it's inherent to running Chrome in a container.
2. CLI brain auth in a container is fragile: the `claude` CLI stores credentials under ~/.claude and refreshes OAuth tokens. You must bind-mount ~/.claude read-write AND match the UID (run the container as your host uid:gid) or it will re-prompt login every start. Node version mismatches in the image also break the CLI. This is the single most likely thing to silently fail.
3. Persistent Chrome profile is single-writer: only ONE Chromium may open .auth/chrome-profile at a time. If the other live Claude session or a second worker touches the same profile dir you get a locked/corrupt profile. Must be a bind mount (not a named volume you can't inspect) and access must be serialized.
4. SQLite across containers = corruption/locked-db under your two-writer setup; that's why Postgres is specified. Don't regress to SQLite to save a service.
5. noVNC over the LAN is fine bandwidth-wise, but x11vnc with no auth is an open remote-desktop to anyone on the WiFi; put it behind the Caddy proxy + a dashboard login/token, never publish 6080 to the host.
6. Secrets: .env (site passwords) and ~/.claude end up inside the worker container — anyone with container/host access gets them. Keep the worker's published surface to the proxy only, and never bake .env into the image (mount it).
7. Phone secure context: without mkcert-installed CA, Safari/Chrome on the phone will nag or block the self-signed cert and may refuse the noVNC websocket.

**Decisions for user:** THE decision: containerize the browser, or keep Chrome on the host? Option A (fully Dockerized browser, as specified above): clean, portable, one-command bring-up, phone sees noVNC — but MORE bot-detection walls and you rebuild your working anti-bot profile from scratch. Option B (hybrid): containerize dashboard + db + the Python orchestrator, but run the real headful Chrome on the HOST where it already beats some challenges, and have the worker drive it over CDP (connect_over_cdp to host.docker.internal:9222); for the live view you then use the host's real screen or a host-side x11vnc instead of in-container noVNC. Option B preserves the already-working profile and is less detectable but is NOT 'pure Docker' and the live-view story is messier on a headless server. My opinion: start with Option B if this host has a real desktop session (keeps what already works), move to Option A only if you need true always-on headless-server deployment and accept more human taps. Second decision: HTTPS+mkcert (needed for clipboard/passkey, ~10 min phone setup) vs plain http on LAN (zero setup, loses secure-context features) — pick http for a quick first cut, mkcert before relying on it daily. Third: auto-login with stored passwords means your site passwords live in .env inside the container and get typed by code — acceptable for a personal single-user box on your own LAN, but it widens the blast radius if the host is compromised; keep final-submit and CAPTCHA human as a safety brake.

**Tools/libs:** compose services: your existing image for `worker`; postgres:16-alpine; caddy:2-alpine. Inside worker: Xvfb, fluxbox (or openbox), x11vnc, novnc + websockify, supervisord to run them + the python loop, nodejs + `@anthropic-ai/claude-code` (the `claude` CLI) installed globally. Dashboard: FastAPI + uvicorn + sse-starlette, asyncpg or psycopg3. Coordination: Postgres LISTEN/NOTIFY (no Redis needed). TLS: mkcert. Resume signal/queue: Postgres, not Redis/RabbitMQ. Consider the ready-made `selenium/standalone-chrome` noVNC layout as a REFERENCE for the Xvfb+x11vnc+noVNC wiring, but you still launch Chrome via Playwright yourself so you keep the persistent profile.

