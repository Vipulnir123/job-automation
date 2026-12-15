"""Stage 2 integration: wall detection hand-off, the on-wait push callback, the
noVNC pane, and safe screenshot serving."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src import fsm
from src.applicator import Applicator
from src.gate import ServiceGate
from src.jobstore import JobStore
from src.models import FieldAnswer
from src.wall_detector import WallResult

pytest.importorskip("fastapi.testclient")
from fastapi.testclient import TestClient  # noqa: E402
from dashboard.app import create_app  # noqa: E402


class FakeBrowser:
    def __init__(self):
        self.page = object()   # non-None so _clear_walls runs the detector
        self.shots = []

    def screenshot(self, path):
        self.shots.append(path)


class SpyGate:
    def __init__(self, wall_returns=True):
        self.walls = []
        self._wall_returns = wall_returns

    def wall(self, reason, prompt, screenshot=None):
        self.walls.append((reason, prompt, screenshot))
        return self._wall_returns


def _applicator(tmp_path):
    settings = SimpleNamespace(
        brain={"backend": "cli", "cli_model": "sonnet"}, browser={},
        review={"confidence_threshold": 0.75, "always_ask_topics": []},
        output={"screenshots": True, "screenshots_dir": str(tmp_path / "shots")},
    )
    return Applicator(settings, secrets={})


# -- wall detection hand-off ---------------------------------------------
def test_clear_walls_hands_each_wall_to_gate_until_clear(tmp_path, monkeypatch):
    seq = iter([WallResult("captcha", "solve it"), WallResult("clear", "")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    app = _applicator(tmp_path)
    browser, gate = FakeBrowser(), SpyGate(wall_returns=True)
    assert app._clear_walls(browser, gate) is True
    assert len(gate.walls) == 1
    assert gate.walls[0][0] == "captcha"
    assert gate.walls[0][2] is not None      # a screenshot path was passed
    assert browser.shots                      # and the screenshot was taken


def test_clear_walls_aborts_when_human_cancels(tmp_path, monkeypatch):
    monkeypatch.setattr("src.wall_detector.classify",
                        lambda probe: WallResult("login", "sign in"))
    app = _applicator(tmp_path)
    assert app._clear_walls(FakeBrowser(), SpyGate(wall_returns=False)) is False


def test_clear_walls_no_page_is_a_noop(tmp_path):
    app = _applicator(tmp_path)
    assert app._clear_walls(SimpleNamespace(), SpyGate()) is True  # no .page -> clear


def test_detector_error_does_not_block(tmp_path, monkeypatch):
    def boom(probe):
        raise RuntimeError("detector exploded")
    monkeypatch.setattr("src.wall_detector.classify", boom)
    app = _applicator(tmp_path)
    assert app._clear_walls(FakeBrowser(), SpyGate()) is True  # errors -> proceed


# -- on-wait push callback -----------------------------------------------
def test_servicegate_fires_on_wait_for_wall_and_review(tmp_path):
    store = JobStore(str(tmp_path / "j.db"))
    job = store.add_job("u", "k")
    store.claim_next("w")
    store.transition(job.id, fsm.OPEN, "w")
    fired = []

    def auto(_):
        j = store.get(job.id)
        if j.nonce:
            ev = fsm.RESUME if j.status == fsm.NEEDS_LOGIN else fsm.APPROVE
            store.resolve_gate(job.id, j.nonce, ev)

    g = ServiceGate(store, job.id, poll_s=0, sleep=auto,
                    on_wait=lambda jid, reason, prompt: fired.append((jid, reason)))
    g.wall("login", "sign in")                       # fires on_wait("login")
    g.review([FieldAnswer("f1", "x", 0.9, False)])   # fires on_wait("review")
    assert (job.id, "login") in fired and (job.id, "review") in fired
    store.close()


def test_on_wait_exception_is_swallowed(tmp_path):
    store = JobStore(str(tmp_path / "j.db"))
    job = store.add_job("u", "k")
    store.claim_next("w")
    store.transition(job.id, fsm.OPEN, "w")

    def auto(_):
        j = store.get(job.id)
        if j.nonce:
            store.resolve_gate(job.id, j.nonce, fsm.RESUME)

    def boom(*a):
        raise RuntimeError("push server down")

    g = ServiceGate(store, job.id, poll_s=0, sleep=auto, on_wait=boom)
    assert g.wall("login", "sign in") is True  # push failure must not break the gate
    store.close()


# -- dashboard: noVNC pane + screenshot route ----------------------------
def _seed_wall(path):
    store = JobStore(path)
    job = store.add_job("https://x.wd1.myworkdayjobs.com/j/1", "workday:x:1")
    store.claim_next("w")
    store.transition(job.id, fsm.OPEN, "w")
    store.transition(job.id, fsm.WALL_EVENT[fsm.NEEDS_LOGIN], "w",
                     fields={"nonce": "n", "wait_reason": "login",
                             "wait_prompt": "sign in"})
    store.close()
    return job.id


def test_novnc_iframe_rendered_on_wall(tmp_path):
    path = str(tmp_path / "j.db")
    jid = _seed_wall(path)
    client = TestClient(create_app(path, novnc_url="http://10.0.0.5:6080/vnc.html"))
    html = client.get(f"/jobs/{jid}").text
    assert "10.0.0.5:6080/vnc.html" in html and "<iframe" in html


def test_screenshot_route_rejects_traversal(tmp_path):
    path = str(tmp_path / "j.db")
    store = JobStore(path)
    job = store.add_job("u", "k")
    store.transition(job.id, fsm.SKIP, "w")  # just to have a row; status irrelevant
    # craft a malicious stored screenshot path
    store.db.execute("UPDATE jobs SET screenshot=? WHERE id=?",
                     ("../../../../etc/passwd", job.id))
    store.close()
    client = TestClient(create_app(path))
    r = client.get(f"/shot/{job.id}")
    assert r.status_code in (403, 404)       # never serves outside the project tree


def test_screenshot_route_404_when_absent(tmp_path):
    path = str(tmp_path / "j.db")
    store = JobStore(path)
    store.add_job("u", "k")
    store.close()
    client = TestClient(create_app(path))
    assert client.get("/shot/1").status_code == 404


# -- review fixes: wall-detector accuracy --------------------------------
from src.wall_detector import classify  # noqa: E402


class FakeProbe:
    def __init__(self, url="", title="", text="", selectors=()):
        self.url = url
        self._title = title
        self._text = text
        self._sel = set(selectors)

    def title(self):
        return self._title

    def text(self):
        return self._text

    def has(self, sel):
        return sel in self._sel


def test_account_not_triggered_by_registered_or_job_alerts():
    # "Registered Nurse" / "registration" / "Sign up for job alerts" on a normal
    # form must NOT be mistaken for an account-creation wall.
    p = FakeProbe(url="https://boards.greenhouse.io/acme/jobs/5",
                  title="Registered Nurse - Acme",
                  text="registered nurse. registration number required. "
                       "sign up for job alerts below.")
    assert classify(p).reason == "clear"


def test_account_fires_on_signup_url():
    assert classify(FakeProbe(url="https://acme.com/register")).reason == "account"


def test_account_fires_on_create_account_text_with_password():
    p = FakeProbe(url="https://acme.com/apply",
                  text="create an account to continue",
                  selectors={"input[type='password']"})
    assert classify(p).reason == "account"


def test_hcaptcha_and_arkose_detected():
    # A VISIBLE challenge is a wall; a merely-present (possibly invisible) widget
    # is not. These fakes expose only has(), so classify() falls back to presence.
    assert classify(FakeProbe(selectors={"iframe[src*='hcaptcha'][title*='checkbox' i]"})).reason == "captcha"
    assert classify(FakeProbe(selectors={".h-captcha:not([data-size='invisible'])"})).reason == "captcha"
    assert classify(FakeProbe(selectors={"iframe[src*='arkoselabs']"})).reason == "captcha"


# -- review fix: the phone push must carry no PII and no access token ------
def test_worker_push_is_pii_free_and_token_free():
    from src.worker import Worker

    class Rec:
        def __init__(self):
            self.calls = []

        def notify(self, title, message, *, click=None, actions=None,
                   tags=None, priority=None):
            self.calls.append((title, message, click))
            return True

    rec = Rec()
    w = Worker(store=SimpleNamespace(), settings=SimpleNamespace(browser={}),
               secrets={}, notifier=rec, dashboard_url="http://10.0.0.5:8080",
               email_assist=SimpleNamespace(), applicator=SimpleNamespace())
    w._on_wait(7, "login", "please sign in")
    assert rec.calls, "a push should have been attempted"
    title, message, click = rec.calls[0]
    assert click == "http://10.0.0.5:8080/jobs/7"
    assert "token" not in (click or "")                 # no access token leaked
    blob = f"{title} {message}".lower()
    for pii in ("vipul", "nirmalkar", "@", "gmail", "rapido"):
        assert pii not in blob                           # no personal data to ntfy
