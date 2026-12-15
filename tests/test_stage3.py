"""Stage-3 integration regressions: single-use email claim + the wall auto-open /
degrade-to-human flow in the applicator."""
from __future__ import annotations

from types import SimpleNamespace

from src.applicator import Applicator
from src.jobstore import JobStore


# --------------------------------------------------------------------------
# jobstore.claim_email — atomic single-use across callers
# --------------------------------------------------------------------------
def test_claim_email_is_single_use(tmp_path):
    store = JobStore(str(tmp_path / "j.db"))
    assert store.claim_email("msg-1:aaa", owner="w1") is True
    assert store.claim_email("msg-1:aaa", owner="w2") is False   # peer loses
    assert store.claim_email("msg-1:bbb", owner="w2") is True    # different key ok
    assert store.claim_email("", owner="w1") is False            # empty key never claims
    store.close()


# --------------------------------------------------------------------------
# applicator._clear_walls — email-verify assist
# --------------------------------------------------------------------------
def _ns(reason, prompt="do the thing"):
    return SimpleNamespace(reason=reason, prompt=prompt)


class FakeBrowser:
    def __init__(self, goto_raises=False):
        self.page = object()        # truthy -> detection runs
        self.goto_calls = []
        self._raise = goto_raises

    def goto(self, url):
        self.goto_calls.append(url)
        if self._raise:
            raise RuntimeError("nav blocked")

    def screenshot(self, path):
        pass


class FakeGate:
    def __init__(self):
        self.walls = []

    def wall(self, reason, prompt, screenshot=None):
        self.walls.append((reason, prompt))
        return True


class FakeAssist:
    def __init__(self, link=None, code=None):
        self._link = link
        self._code = code

    def fetch_claimable_link(self, *, since_epoch):
        return self._link

    def fetch_code(self, *, since_epoch):
        return self._code


def _applicator():
    app = Applicator.__new__(Applicator)          # skip Brain/Profile construction
    app.settings = SimpleNamespace(output={"screenshots": False})
    return app


def test_verify_wall_auto_opens_link_then_clears(monkeypatch):
    # email_verify -> open the claimed link -> re-probe clears, no human needed.
    seq = iter([_ns("email_verify"), _ns("clear")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    browser = FakeBrowser()
    gate = FakeGate()
    assist = FakeAssist(link="https://mail.example.com/verify/abc")

    ok = _applicator()._clear_walls(browser, gate, email_assist=assist, since_epoch=0.0)

    assert ok is True
    assert browser.goto_calls == ["https://mail.example.com/verify/abc"]
    assert gate.walls == []   # the human was never bothered


def test_verify_wall_open_failure_surfaces_link_to_human(monkeypatch):
    # The link opens-fail -> it is handed to the human in the wall prompt.
    seq = iter([_ns("email_verify"), _ns("clear")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    browser = FakeBrowser(goto_raises=True)
    gate = FakeGate()
    assist = FakeAssist(link="https://mail.example.com/verify/xyz")

    ok = _applicator()._clear_walls(browser, gate, email_assist=assist, since_epoch=0.0)

    assert ok is True
    assert len(gate.walls) == 1
    reason, prompt = gate.walls[0]
    assert reason == "email_verify"
    assert "https://mail.example.com/verify/xyz" in prompt  # human can open it


def test_2fa_wall_shows_code_from_email(monkeypatch):
    seq = iter([_ns("2fa", "enter the code"), _ns("clear")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    gate = FakeGate()
    assist = FakeAssist(code="314159")

    ok = _applicator()._clear_walls(FakeBrowser(), gate, email_assist=assist, since_epoch=0.0)

    assert ok is True
    assert len(gate.walls) == 1
    assert "314159" in gate.walls[0][1]   # code surfaced on the wall card


def test_no_assist_is_plain_human_wall(monkeypatch):
    seq = iter([_ns("email_verify"), _ns("clear")])
    monkeypatch.setattr("src.wall_detector.classify", lambda probe: next(seq))
    browser = FakeBrowser()
    gate = FakeGate()

    ok = _applicator()._clear_walls(browser, gate, email_assist=None, since_epoch=0.0)

    assert ok is True
    assert browser.goto_calls == []       # nothing auto-opened
    assert len(gate.walls) == 1           # handed straight to the human
