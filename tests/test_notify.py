"""Tests for the ntfy push notifier (src/notify.py).

No network: every test injects an ``http_post`` recorder or a raising stub.
"""
from __future__ import annotations

import logging

import pytest

from src import notify
from src.notify import Notifier


class Recorder:
    """Records each (url, data, headers) passed to http_post."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, dict]] = []

    def __call__(self, url: str, data: bytes, headers: dict) -> None:
        self.calls.append((url, data, headers))


def test_enabled_notify_posts_right_url_headers_and_body():
    rec = Recorder()
    n = Notifier("mytopic", server="https://ntfy.sh", http_post=rec)

    result = n.notify(
        "A job needs you",
        "Open the dashboard to continue",
        click="http://192.168.1.50:8080/jobs/42",
    )

    assert result is True
    assert len(rec.calls) == 1
    url, data, headers = rec.calls[0]
    assert url == "https://ntfy.sh/mytopic"
    assert data == b"Open the dashboard to continue"
    assert headers["Title"] == "A job needs you"
    assert headers["Click"] == "http://192.168.1.50:8080/jobs/42"
    # Headers not supplied must be absent.
    assert "Actions" not in headers
    assert "Priority" not in headers
    assert "Tags" not in headers


def test_server_trailing_slash_stripped():
    rec = Recorder()
    n = Notifier("t", server="http://localhost:1234/", http_post=rec)
    assert n.notify("A job needs you", "ping") is True
    assert rec.calls[0][0] == "http://localhost:1234/t"


def test_disabled_notifier_without_topic_does_not_post():
    rec = Recorder()
    n = Notifier(None, http_post=rec)

    assert n.enabled is False
    result = n.notify("A job needs you", "should not send")

    assert result is False
    assert rec.calls == []


def test_from_env_without_topic_is_disabled(monkeypatch):
    monkeypatch.delenv("JOBBOT_NTFY_TOPIC", raising=False)
    monkeypatch.delenv("JOBBOT_NTFY_SERVER", raising=False)

    n = notify.from_env()

    assert n.enabled is False
    assert n.topic is None
    # A disabled notifier is a no-op.
    assert n.notify("A job needs you", "x") is False


def test_from_env_with_topic_and_server(monkeypatch):
    monkeypatch.setenv("JOBBOT_NTFY_TOPIC", "secret-topic")
    monkeypatch.setenv("JOBBOT_NTFY_SERVER", "https://ntfy.example.lan")

    rec = Recorder()
    n = notify.from_env()
    n._http_post = rec  # swap out the real sender, no network

    assert n.enabled is True
    assert n.notify("A job needs you", "ping") is True
    assert rec.calls[0][0] == "https://ntfy.example.lan/secret-topic"


def test_http_post_raising_returns_false_no_exception():
    def boom(url, data, headers):
        raise RuntimeError("network down")

    n = Notifier("t", http_post=boom)

    # Must not raise -- best-effort.
    result = n.notify("A job needs you", "the body")
    assert result is False


def test_notify_does_not_log_the_message_body(caplog):
    rec = Recorder()
    n = Notifier("t", http_post=rec)
    secret_body = "SENSITIVE-ANSWER-DO-NOT-LOG"

    with caplog.at_level(logging.DEBUG):
        n.notify("A job needs you", secret_body, click="http://10.0.0.5/x")

    assert secret_body not in caplog.text


def test_notify_failure_path_also_does_not_log_body(caplog):
    def boom(url, data, headers):
        raise RuntimeError("down")

    n = Notifier("t", http_post=boom)
    secret_body = "ANOTHER-SECRET-BODY"

    with caplog.at_level(logging.DEBUG):
        assert n.notify("A job needs you", secret_body) is False

    assert secret_body not in caplog.text
