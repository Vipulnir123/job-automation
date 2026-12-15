"""Run the phone dashboard with uvicorn.

    JOBBOT_DB=./jobs.db JOBBOT_PORT=8080 python -m dashboard

Binds the detected LAN IP (not 0.0.0.0) so the phone can reach it on the home WiFi
without also listening on every interface. A shared token is REQUIRED on every
route: it is read from JOBBOT_TOKEN or generated, and printed as a ready-to-open
URL. This is the ONLY place a socket is bound. Stage 6 adds TLS; this is the
interim auth so a random LAN host can't trigger a real submit.
"""
from __future__ import annotations

import os
import secrets
import socket

from .app import create_app


def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    """True if something is accepting TCP on host:port (used to detect noVNC)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _lan_ip() -> str:
    """Best-effort LAN IP for the "open this on your phone" hint."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # no packet sent; just picks the egress iface
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def main() -> None:
    import uvicorn

    db = os.environ.get("JOBBOT_DB", "./jobs.db")
    port = int(os.environ.get("JOBBOT_PORT", "8080"))
    lan = _lan_ip()
    host = os.environ.get("JOBBOT_HOST", lan)  # LAN IP only, not 0.0.0.0
    token = os.environ.get("JOBBOT_TOKEN") or secrets.token_urlsafe(12)
    # Live-browser pane (Stage 2): the noVNC URL. Only wire the <iframe> when a
    # noVNC server is ACTUALLY reachable, otherwise the pane shows a broken
    # "refused to connect" box on the phone. Explicit JOBBOT_NOVNC_URL wins; else
    # we probe the conventional port and fall back to None (screenshot-only) when
    # nothing is listening.
    explicit = os.environ.get("JOBBOT_NOVNC_URL")
    if explicit:
        novnc_url = explicit
    elif _port_open(lan, 6080) or _port_open("127.0.0.1", 6080):
        novnc_url = f"http://{lan}:6080/vnc.html"
    else:
        novnc_url = None

    print(f"Job dashboard -> DB {db}")
    print("Open this EXACT link on your phone (same WiFi) — it carries the access token:")
    print(f"    http://{lan}:{port}/?token={token}")
    print(f"Live browser (noVNC): {novnc_url or 'not running — walls show a screenshot instead'}")
    print("(Anyone without this token gets 401. Set JOBBOT_TOKEN to pin a stable one.)")
    uvicorn.run(create_app(db, token=token, novnc_url=novnc_url), host=host, port=port)


if __name__ == "__main__":
    main()
