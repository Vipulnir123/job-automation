#!/usr/bin/env bash
# Stage 2: bring up the live-browser stack so the phone can SEE and TAP the
# browser the worker drives.
#
#   Xvfb :99            — a virtual display (headful Chrome, but no monitor needed)
#   google-chrome       — on :99, with remote-debugging on 9222 (worker attaches here)
#   x11vnc              — exposes display :99 over VNC (localhost, password-protected)
#   websockify + noVNC  — serves the VNC as a web page on :6080 for the phone
#
# The engine attaches to Chrome over CDP (attach_cdp: true), the dashboard embeds
# http://<lan>:6080/vnc.html, and you tap CAPTCHAs/logins from your phone.
#
# REQUIRES (Fedora):  sudo dnf install -y xorg-x11-server-Xvfb x11vnc novnc python3-websockify
#          plus Google Chrome (google-chrome-stable) or chromium.
# And Cloudflare WARP / any VPN must be OFF.
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$PWD"
DISPLAY_NUM=":99"
# MOBILE view by default: the bot's Chrome renders a portrait phone layout so the
# noVNC pane is comfortable to operate from a phone (forms stack vertically, tap
# targets are large). Override for a desktop layout:  MOBILE=0 ./start_stack.sh
MOBILE="${MOBILE:-1}"
if [ "$MOBILE" = "1" ]; then
  # Portrait phone canvas. Xvfb is a bit taller than the window so Chrome's
  # toolbar + a full viewport both fit. Tune with WIN_W/WIN_H/GEOMETRY env vars.
  WIN_W="${WIN_W:-430}"; WIN_H="${WIN_H:-932}"
  GEOMETRY="${GEOMETRY:-430x932x24}"
  CHROME_UA="${CHROME_UA:-Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36}"
else
  WIN_W="${WIN_W:-1440}"; WIN_H="${WIN_H:-900}"
  GEOMETRY="${GEOMETRY:-1440x900x24}"
  CHROME_UA=""
fi
PROFILE_DIR="$ROOT/.auth/chrome-profile"
VNC_PASS_FILE="$ROOT/.auth/vncpass"
NOVNC_WEB="${NOVNC_WEB:-/usr/share/novnc}"
CDP_PORT=9222
NOVNC_PORT=6080
VNC_PORT=5900

need() { command -v "$1" >/dev/null 2>&1 || { echo "MISSING: $1 — install it (see header)"; MISSING=1; }; }
MISSING=0
need Xvfb; need x11vnc; need websockify
CHROME="$(command -v google-chrome-stable || command -v google-chrome || command -v chromium || true)"
[ -n "$CHROME" ] || { echo "MISSING: google-chrome-stable / chromium"; MISSING=1; }
[ -d "$NOVNC_WEB" ] || { echo "MISSING: noVNC web dir at $NOVNC_WEB (set NOVNC_WEB=...)"; MISSING=1; }
[ "$MISSING" = 0 ] || { echo "Install the missing pieces and re-run."; exit 1; }

mkdir -p "$PROFILE_DIR" "$ROOT/.auth"

# One-time VNC password so the live pane isn't open to the whole LAN.
if [ ! -f "$VNC_PASS_FILE" ]; then
  # `head -c 12` closes the pipe early, so `tr` reading the endless /dev/urandom
  # takes SIGPIPE (141); under `set -o pipefail -e` that would abort the script. The
  # `|| true` swallows the expected SIGPIPE — PW still holds tr's captured output.
  PW="$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom 2>/dev/null | head -c 12 || true)"
  x11vnc -storepasswd "$PW" "$VNC_PASS_FILE" >/dev/null 2>&1
  echo "→ Created a VNC password (enter it once in the noVNC page on your phone): $PW"
else
  echo "→ Using existing VNC password in .auth/vncpass (delete it to regenerate)."
fi

PIDS=()
cleanup() { echo; echo "→ Shutting down stack…"; for p in "${PIDS[@]:-}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT INT TERM

echo "→ Xvfb $DISPLAY_NUM ($GEOMETRY)…"
Xvfb "$DISPLAY_NUM" -screen 0 "$GEOMETRY" -nolisten tcp >/dev/null 2>&1 &
PIDS+=("$!"); export DISPLAY="$DISPLAY_NUM"; sleep 1

echo "→ Chrome (headful on $DISPLAY_NUM, CDP $CDP_PORT)…"
# On a Wayland login WAYLAND_DISPLAY is set in the environment. Chrome's Ozone
# backend then auto-picks Wayland and paints its window there — so CDP works and
# pages render, but the X11 window on :99 stays BLACK (nothing for x11vnc/noVNC to
# show). Strip the Wayland hints and force --ozone-platform=x11 so Chrome's real
# window lands on Xvfb :99 where x11vnc can mirror it to the phone.
# A mobile user-agent (when MOBILE=1) makes career sites serve their responsive
# phone layout; the narrow window matches so the page fills the noVNC pane.
env -u WAYLAND_DISPLAY XDG_SESSION_TYPE=x11 "$CHROME" \
  --user-data-dir="$PROFILE_DIR" \
  --remote-debugging-address=127.0.0.1 --remote-debugging-port="$CDP_PORT" \
  --no-first-run --no-default-browser-check \
  --disable-blink-features=AutomationControlled \
  --ozone-platform=x11 \
  ${CHROME_UA:+--user-agent="$CHROME_UA"} \
  --window-position=0,0 --window-size="$WIN_W,$WIN_H" "about:blank" >/dev/null 2>&1 &
PIDS+=("$!"); sleep 2

echo "→ x11vnc (localhost:$VNC_PORT, password-protected)…"
# On a Wayland login, x11vnc auto-detects WAYLAND_DISPLAY and refuses to run ("Wayland
# display server detected … Exiting") even though we point it at the pure-X11 Xvfb
# :99. Strip the Wayland hints so it treats :99 as the plain X display it is.
env -u WAYLAND_DISPLAY XDG_SESSION_TYPE=x11 \
  x11vnc -display "$DISPLAY_NUM" -rfbauth "$VNC_PASS_FILE" -localhost \
  -forever -shared -rfbport "$VNC_PORT" -quiet >/dev/null 2>&1 &
PIDS+=("$!"); sleep 1

LAN_IP="$(ip route get 1.1.1.1 2>/dev/null | awk '{print $7; exit}')"; LAN_IP="${LAN_IP:-127.0.0.1}"
echo "→ noVNC (websockify) on $LAN_IP:$NOVNC_PORT…"
# Bind the LAN IP ONLY (not 0.0.0.0) so the live browser isn't exposed on every
# interface (VPN/container/guest NIC), matching the dashboard's LAN-only bind.
websockify --web="$NOVNC_WEB" "$LAN_IP:$NOVNC_PORT" "localhost:$VNC_PORT" >/dev/null 2>&1 &
PIDS+=("$!"); sleep 1

echo
echo "✓ Live stack up."
echo "  Worker attaches via CDP on 127.0.0.1:$CDP_PORT  (set browser.attach_cdp: true)"
echo "  Phone live browser:  http://$LAN_IP:$NOVNC_PORT/vnc.html"
echo "  (Export JOBBOT_NOVNC_URL=http://$LAN_IP:$NOVNC_PORT/vnc.html before starting the dashboard.)"
echo "  NOTE: port $NOVNC_PORT is a SEPARATE door from the dashboard token — guarded ONLY by the"
echo "        VNC password above. Keep it on trusted home WiFi; never port-forward it."
echo "  Ctrl-C to stop everything."
wait
