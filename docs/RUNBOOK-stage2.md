# Runbook — Stage 2 (live browser on your phone + push)

Stage 2 adds three things on top of Stage 1:
- **Automatic wall detection** — the worker notices a CAPTCHA / login / 2FA / consent page and parks the job for you instead of failing.
- **Live browser pane (noVNC)** — you see and TAP the real shared Chrome from your phone to clear the wall.
- **Phone push (ntfy)** — your phone buzzes when a job needs you.

## 1. Install the live-stack packages (one-time, Fedora)
```bash
sudo dnf install -y xorg-x11-server-Xvfb x11vnc novnc python3-websockify
# plus Google Chrome if not already installed (google-chrome-stable)
```

## 2. Turn OFF Cloudflare WARP / VPN (as always)
```bash
curl -s https://www.cloudflare.com/cdn-cgi/trace | grep warp   # want warp=off
```

## 3. Start the live stack (Chrome under a virtual display + noVNC)
```bash
cd ~/job-automation
./scripts/start_stack.sh
```
It prints a **VNC password** (first run) and the **live-browser URL** `http://<lan>:6080/vnc.html`.
Leave it running. (Use this INSTEAD of `start_chrome.sh` — it does the same CDP Chrome plus the live view.)

## 4. (Optional) phone push via ntfy
1. Install the **ntfy** app on your phone, subscribe to a private/obscure topic, e.g. `jobbot-vipul-7h3k`.
2. Export it before starting the worker + dashboard:
```bash
export JOBBOT_NTFY_TOPIC=jobbot-vipul-7h3k        # pick something unguessable
# For full privacy you can self-host ntfy and also set JOBBOT_NTFY_SERVER.
```
Notifications are **PII-free** (just "a job needs you: login") and deep-link to the LAN dashboard.

## 5. Start the worker and dashboard
```bash
# set attach_cdp: true in config/settings.yaml, then:
export JOBBOT_NOVNC_URL="http://<lan>:6080/vnc.html"   # from step 3
export JOBBOT_DASHBOARD_URL="http://<lan>:8080"        # for push deep-links
JOBBOT_DB=./jobs.db .venv/bin/python -m src.worker_run          # dry-run first
JOBBOT_DB=./jobs.db JOBBOT_PORT=8080 .venv/bin/python -m dashboard
```
Open the printed `?token=…` link on your phone.

## 6. Clearing a wall from your phone
1. When a job hits a CAPTCHA/login, it moves to **Needs you** and (if ntfy is set) your phone buzzes.
2. Open the job → the **live browser pane** shows the real Chrome. Enter the VNC password once.
3. Solve the CAPTCHA / sign in right there on your phone, then tap **Done — I cleared it**.
4. The worker re-reads the page and continues filling; you approve answers as in Stage 1.

## Security notes (interim; Stage 6 hardens fully)
- The dashboard requires the token on every route (the `?token=` link).
- The noVNC port (6080) is protected by the **VNC password** from `start_stack.sh` — it is a *separate* door from the dashboard token. Keep it on trusted home WiFi; never port-forward it.
- Chrome's debug port (9222) and VNC (5900) listen on localhost only; only noVNC (6080) is on the LAN.
