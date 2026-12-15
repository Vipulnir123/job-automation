# Runbook — Stage 1 (phone dashboard MVP)

The Stage-1 system lets you paste a Greenhouse/Lever job URL on your phone, watch the
brain fill the form, review/approve the answers on your phone, and have the bot submit.
Three processes on this machine; your phone opens a LAN link.

## 0. One-time prerequisite — turn OFF Cloudflare WARP / any VPN
Job sites instant-block datacenter IPs. Check:
```bash
curl -s https://www.cloudflare.com/cdn-cgi/trace | grep warp   # want: warp=off
```
If it says `warp=on`, disable WARP. The engine also refuses to start in service mode
on a datacenter/VPN egress (the egress guard).

## 1. Start the shared Chrome (the bot drives it; your phone will view it in Stage 2)
```bash
cd ~/job-automation
./scripts/start_chrome.sh         # opens a real Chrome on DevTools port 9222
```
Leave this window open. (In Stage 2 this moves under Xvfb + noVNC so the phone can tap it.)

## 2. Turn on service mode
In `config/settings.yaml` set:
```yaml
browser:
  attach_cdp: true
```

## 3. Start the worker (claims jobs, fills forms, parks at the review gate)
```bash
cd ~/job-automation
# Dry-run (fills + parks at 'ready', does NOT send) — recommended first:
JOBBOT_DB=./jobs.db .venv/bin/python -m src.worker_run
# When you're ready to actually submit after approving on your phone:
JOBBOT_DB=./jobs.db .venv/bin/python -m src.worker_run --submit
```

## 4. Start the phone dashboard
```bash
cd ~/job-automation
JOBBOT_DB=./jobs.db JOBBOT_PORT=8080 .venv/bin/python -m dashboard
```
It prints a LAN URL like `http://192.168.1.12:8080`. Open that on your phone (same WiFi).

## 5. Use it from your phone
1. Paste a Greenhouse or Lever job URL in **Add job**.
2. The worker claims it, the brain proposes answers, and it appears under **Needs you**.
3. Tap the job → review the answer cards (low-confidence first) → edit if needed → **Approve & Submit**.
4. The bot submits in the shared Chrome and the job moves to **submitted**.

## Safety properties (built in)
- Nothing submits without your **Approve** tap.
- A crash mid-submit never auto-resubmits — the job goes to **needs you: verify** and you confirm.
- Two Claude sessions pointed at the same `jobs.db` can't double-apply (atomic claim + unique key).

## Not yet (later stages)
- Stage 2: live browser view on the phone (noVNC) to solve CAPTCHA/login; phone push (ntfy).
- Stage 3: Gmail OTP + verification-link opening. Stage 4: optional stored-password auto-login.
- Stage 5: automatic job discovery. Stage 6: TLS + auth + 24/7 supervision.
