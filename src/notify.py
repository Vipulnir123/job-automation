"""Best-effort phone push notifications via ntfy (https://ntfy.sh).

When a running application job needs the human -- a CAPTCHA/login wall, or
answers to review -- the worker buzzes the user's phone by POSTing to an ntfy
topic they subscribe to in the ntfy mobile app.

PII SAFETY RULE (project standing rule):
    ntfy.sh is an EXTERNAL service. A notification must contain NO personal
    data: no name, no email, no company, no job title, and none of the
    application answers. The caller supplies the title/message/click, so this
    module only transmits what it is handed -- but it never invents personal
    content, its defaults/examples are deliberately generic (e.g. "A job needs
    you"), and it NEVER logs the message body. The click URL is expected to be
    a caller-supplied LAN address (e.g. a local dashboard) and is passed
    through untouched.

    For full privacy, self-host ntfy and point JOBBOT_NTFY_SERVER at it: the
    server operator can see the topic, the message body, and the click URL of
    every notification, so a public server (ntfy.sh) sees them too.
"""
from __future__ import annotations

import os
from typing import Callable


def _default_http_post(timeout: float) -> Callable[[str, bytes, dict], None]:
    """Build the real network sender, importing httpx lazily.

    httpx is imported inside the returned closure so that this module imports
    cleanly even when httpx is not installed (e.g. in minimal test envs that
    inject their own ``http_post``).
    """

    def _post(url: str, data: bytes, headers: dict) -> None:
        import httpx  # lazy import: keep module importable without httpx

        httpx.post(url, content=data, headers=headers, timeout=timeout)

    return _post


class Notifier:
    """Sends best-effort push notifications to an ntfy topic.

    The notification body comes entirely from the caller. This class never
    adds personal data and never logs the message body (see the module
    docstring's PII rule).
    """

    def __init__(
        self,
        topic: str | None = None,
        *,
        server: str = "https://ntfy.sh",
        enabled: bool | None = None,
        http_post: Callable[[str, bytes, dict], None] | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.topic = topic
        self.server = server
        self.timeout = timeout
        self.enabled = bool(topic) if enabled is None else enabled
        self._http_post = http_post if http_post is not None else _default_http_post(timeout)

    def notify(
        self,
        title: str,
        message: str,
        *,
        click: str | None = None,
        actions: str | None = None,
        tags: str | None = None,
        priority: str | None = None,
    ) -> bool:
        """POST a notification. Returns True on success, False otherwise.

        Best-effort: if the notifier is disabled this is a no-op returning
        False, and ANY failure during the send is swallowed and returns False.
        This method never raises -- a down notifier must not break the worker.
        The message body is never logged.
        """
        if not self.enabled:
            return False

        url = f"{self.server.rstrip('/')}/{self.topic}"
        headers: dict[str, str] = {}
        if title is not None:
            headers["Title"] = title
        if click is not None:
            headers["Click"] = click
        if actions is not None:
            headers["Actions"] = actions
        if tags is not None:
            headers["Tags"] = tags
        if priority is not None:
            headers["Priority"] = priority

        try:
            self._http_post(url, message.encode(), headers)
            return True
        except Exception:
            # Best-effort: never raise, never log the body.
            return False


def from_env() -> Notifier:
    """Build a Notifier from environment variables.

    Reads:
      - JOBBOT_NTFY_TOPIC  -- the ntfy topic; if unset, a disabled Notifier.
      - JOBBOT_NTFY_SERVER -- base server URL (default https://ntfy.sh).
    """
    topic = os.environ.get("JOBBOT_NTFY_TOPIC")
    server = os.environ.get("JOBBOT_NTFY_SERVER", "https://ntfy.sh")
    return Notifier(topic, server=server)
