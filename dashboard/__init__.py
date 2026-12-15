"""Mobile-first FastAPI dashboard over the SQLite JobStore.

The phone-facing control panel (Stage: phone UI). The user opens this on their
phone over the same WiFi to watch the job queue, add a job URL, and resolve the
"needs you" gates the automation parks on (review proposed answers, or clear a
wall and tap Done).

Server-rendered Jinja2, mobile-first, no React, no external CDN. The app factory
(`create_app`) never binds a socket; only `dashboard/__main__.py` binds, LAN-IP
only. Stage 6 will add TLS + auth in front of this.
"""
from .app import create_app

__all__ = ["create_app"]
