#!/usr/bin/env bash
#
# Launch ONE real, headful Google Chrome for CDP attach mode.
#
# The Python engine does NOT launch Chrome itself in attach mode — it attaches to
# this process over CDP (chromium.connect_over_cdp) on port 9222. Running Chrome
# separately (a) removes the navigator.webdriver automation flag, (b) lets Chrome
# outlive worker crashes, and (c) is the SAME Chrome a human later views/controls
# from their phone.
#
# IMPORTANT: Cloudflare WARP / any VPN must be OFF. A datacenter/VPN egress IP gets
# job sites to instant-block us (the engine also hard-checks this on attach).
set -euo pipefail

PROFILE_DIR="$PWD/.auth/chrome-profile"
PORT=9222

mkdir -p "$PROFILE_DIR"

CHROME_BIN=""
for cand in google-chrome-stable google-chrome chromium; do
    if command -v "$cand" >/dev/null 2>&1; then
        CHROME_BIN="$cand"
        break
    fi
done

if [ -z "$CHROME_BIN" ]; then
    echo "ERROR: could not find google-chrome-stable, google-chrome, or chromium on PATH." >&2
    exit 1
fi

echo "Launching $CHROME_BIN with remote debugging on 127.0.0.1:$PORT"
echo "Profile: $PROFILE_DIR"
echo "The engine will ATTACH over CDP on port $PORT (it will not launch Chrome itself)."
echo ">>> Make sure Cloudflare WARP / any VPN is OFF, or job sites will block you. <<<"

exec "$CHROME_BIN" \
    --user-data-dir="$PROFILE_DIR" \
    --remote-debugging-port="$PORT" \
    --remote-debugging-address=127.0.0.1 \
    --no-first-run \
    --no-default-browser-check \
    --disable-blink-features=AutomationControlled
