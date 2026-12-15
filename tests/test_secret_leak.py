"""Phase 0 ACCEPTANCE GATE — the sentinel secret-leak test.

A single sentinel password is injected and must NEVER appear in any sink:
  (a) extract_fields output (password/OTP inputs are skipped entirely);
  (b) a saved application record JSON (_save_record redaction);
  (c) the DOM value at screenshot-capture time (the redacting screenshot blanks it
      before the shot and restores it after).

Plus a regression test: extract_fields skips type=password but keeps a normal text
field and a field named 'pincode' (no over-matching).

The extraction/redaction tests drive a real Chromium page via Playwright (like
tests/test_form_filler.py); _save_record is exercised directly. Nothing starts a
real worker/dashboard and nothing touches .env / vault / jobs.db.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src import form_filler
from src.applicator import Applicator
from src.models import FieldAnswer

sync_playwright = pytest.importorskip(
    "playwright.sync_api", reason="playwright not installed"
).sync_playwright

SENTINEL = "S3NTINEL_pw_!xyz"


@pytest.fixture(scope="module")
def secret_page(fixture_url):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        pg = browser.new_page()
        pg.goto(fixture_url("secret_form.html"))
        yield pg
        browser.close()


@pytest.fixture
def fresh_secret_page(secret_page, fixture_url):
    secret_page.goto(fixture_url("secret_form.html"))
    return secret_page


# --------------------------------------------------------------------------
# (a) extract_fields never surfaces a secret, and the sentinel never leaks
# --------------------------------------------------------------------------
def test_extract_skips_secret_inputs_entirely(fresh_secret_page):
    fields = form_filler.extract_fields(fresh_secret_page)
    labels = {f.label.lower() for f in fields}
    names = {f.selector for f in fields}

    # The password / new-password / OTP inputs must NOT appear as fields at all.
    assert not any("password" in lbl for lbl in labels)
    assert not any("one-time code" in lbl for lbl in labels)

    # The non-secret fields survive.
    assert any("full name" in lbl for lbl in labels)
    assert any("pin code" in lbl for lbl in labels)

    # The sentinel never appears in ANY serialized field attribute.
    blob = json.dumps([f.__dict__ for f in fields])
    assert SENTINEL not in blob
    assert names  # sanity: we did extract something


def test_pincode_and_passport_are_not_secret():
    # Whole-word matching: 'pincode'/'passport' must NOT be flagged secret.
    assert form_filler.looks_secret("pincode") is False
    assert form_filler.looks_secret("Postal / PIN code") is False
    assert form_filler.looks_secret("Passport number") is False
    # But real secrets are flagged.
    for s in ("password", "Passwd", "pwd", "otp", "cvv", "ssn", "secret", "totp"):
        assert form_filler.looks_secret(s) is True, s


# --------------------------------------------------------------------------
# (b) _save_record never writes a secret value
# --------------------------------------------------------------------------
def test_save_record_redacts_secret_answers(tmp_path, monkeypatch):
    monkeypatch.setattr("src.applicator.ROOT", tmp_path)
    settings = SimpleNamespace(
        brain={"backend": "cli", "cli_model": "sonnet"},
        browser={},
        review={"confidence_threshold": 0.75, "always_ask_topics": []},
        output={"screenshots": False, "applications_dir": "apps"},
    )
    app = Applicator(settings, secrets={})
    adapter = SimpleNamespace(name="spy")

    answers = [
        # A secret that must never have reached here, but if it did, mask it.
        FieldAnswer("f0", SENTINEL, 1.0, False, label="Password"),
        FieldAnswer("f1", SENTINEL, 1.0, False, label="Field", kind="password"),
        # A normal answer survives untouched.
        FieldAnswer("f2", "Vipul", 0.9, False, label="Full name"),
    ]
    app._save_record(adapter, "https://example.com/job", answers, submitted=False)

    out = list((tmp_path / "apps").glob("spy-*.json"))
    assert len(out) == 1
    text = out[0].read_text()
    assert SENTINEL not in text
    rec = json.loads(text)
    by_id = {a["field_id"]: a for a in rec["answers"]}
    assert by_id["f0"]["value"] == "[redacted]"
    assert by_id["f1"]["value"] == "[redacted]"
    assert by_id["f2"]["value"] == "Vipul"   # non-secret preserved


# --------------------------------------------------------------------------
# (c) the redacting screenshot blanks the secret DOM value before capture
# --------------------------------------------------------------------------
def test_screenshot_redaction_blanks_secret_at_capture_time(fresh_secret_page):
    from src.browser import Browser

    b = Browser({})
    b.page = fresh_secret_page

    # Pre-condition: the secret value really is in the DOM.
    assert fresh_secret_page.eval_on_selector("#password", "e => e.value") == SENTINEL
    assert fresh_secret_page.eval_on_selector("#fullname", "e => { e.value='Vipul'; return e.value; }") == "Vipul"

    n = b._redact_secret_inputs()
    assert n >= 1
    # At capture time, every secret-ish input is blank (password/new-password/otp)…
    assert fresh_secret_page.eval_on_selector("#password", "e => e.value") == ""
    assert fresh_secret_page.eval_on_selector("#newpw", "e => e.value") == ""
    assert fresh_secret_page.eval_on_selector("#otp", "e => e.value") == ""
    # …while a non-secret field is untouched.
    assert fresh_secret_page.eval_on_selector("#fullname", "e => e.value") == "Vipul"

    # After the shot, the live form is restored (so the user's typed creds survive).
    b._restore_secret_inputs()
    assert fresh_secret_page.eval_on_selector("#password", "e => e.value") == SENTINEL
    assert fresh_secret_page.eval_on_selector("#fullname", "e => e.value") == "Vipul"


def test_screenshot_redaction_blanks_secret_inside_iframe(fresh_secret_page):
    """A text-revealed secret inside a CHILD IFRAME must be blanked too — the
    main-frame-only blanking missed it and the plaintext reached the screenshot
    sink (gate.wall -> phone/ntfy)."""
    from src.browser import Browser

    b = Browser({})
    b.page = fresh_secret_page

    iframe_pw = fresh_secret_page.frame_locator("#authframe").locator("#iframepw")

    # Pre-condition: the secret value really is live in the iframe's DOM.
    assert iframe_pw.input_value() == SENTINEL

    n = b._redact_secret_inputs()
    # The main-frame secrets AND the iframe secret are all counted/blanked.
    assert n >= 4
    assert iframe_pw.input_value() == ""              # iframe secret blanked
    assert fresh_secret_page.eval_on_selector("#password", "e => e.value") == ""

    # After the shot, the iframe's live value is restored too.
    b._restore_secret_inputs()
    assert iframe_pw.input_value() == SENTINEL
    assert fresh_secret_page.eval_on_selector("#password", "e => e.value") == SENTINEL


def test_redaction_fails_closed_and_undoes_partial_blank_on_frame_error():
    """If one frame's redaction raises, _redact_secret_inputs must re-raise (so no
    screenshot is taken) AND restore the frames it already blanked (so the live
    form is not left wiped)."""
    from src.browser import Browser

    restored: list[str] = []

    class _GoodFrame:
        def evaluate(self, js):
            if "__jafSecretRestore = []" in js:
                return 2            # blanked 2 secret inputs
            restored.append("good")  # restore path
            return None

    class _BadFrame:
        def evaluate(self, js):
            raise RuntimeError("frame detached")

    class _Page:
        frames = [_GoodFrame(), _BadFrame()]

    b = Browser({})
    b.page = _Page()
    with pytest.raises(RuntimeError):
        b._redact_secret_inputs()
    # The already-blanked good frame was restored before the re-raise.
    assert restored == ["good"]


def test_type_secret_error_never_echoes_the_value():
    from src.browser import Browser

    class _Boom:
        def fill(self, value):
            raise ValueError("fill blew up")

        def wait_for(self, state):
            pass

    class _Loc:
        first = _Boom()

    class _Page:
        def locator(self, selector):
            return _Loc()

    b = Browser({})
    b.page = _Page()
    with pytest.raises(RuntimeError) as ei:
        b.type_secret("#password", SENTINEL)
    assert SENTINEL not in str(ei.value)
    # the scrubbed message names the selector + error type, not the secret
    assert "#password" in str(ei.value)
