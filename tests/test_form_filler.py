"""Tests for src/form_filler.py — field extraction and answer application.

Uses the Playwright sync API against a local HTML fixture served over file://.
Chromium must be installed (`python -m playwright install chromium`).
"""
from __future__ import annotations

import pytest

from src import form_filler
from src.models import FieldAnswer

sync_playwright = pytest.importorskip(
    "playwright.sync_api", reason="playwright not installed"
).sync_playwright


@pytest.fixture(scope="module")
def page(fixture_url):
    """A Chromium page with the basic form loaded, shared across the module.

    Each test re-navigates to get a clean DOM, so order independence holds.
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        pg = browser.new_page()
        pg.goto(fixture_url("basic_form.html"))
        yield pg
        browser.close()


@pytest.fixture
def fresh_page(page, fixture_url):
    """Reload the fixture before each test that mutates the DOM."""
    page.goto(fixture_url("basic_form.html"))
    return page


def _by_id(fields):
    return {f.field_id: f for f in fields}


# --------------------------------------------------------------------------
# extract_fields
# --------------------------------------------------------------------------
def test_extracts_all_answerable_fields(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    # 7 answerable controls (the radio group counts once; submit button excluded).
    assert len(fields) == 7
    kinds = [f.kind for f in fields]
    assert kinds == ["text", "email", "textarea", "select", "radio", "checkbox", "tel"]
    # Every field gets a stable data-jaf-id selector.
    for f in fields:
        assert f.selector == f'[data-jaf-id="{f.field_id}"]'


def test_text_input_label_for(fresh_page):
    fields = _by_id(form_filler.extract_fields(fresh_page))
    f = fields["f0"]
    assert f.kind == "text"
    assert f.label == "Full name"
    assert f.required is True


def test_email_input(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    email = next(f for f in fields if f.kind == "email")
    assert email.label == "Email address"
    assert email.required is False


def test_textarea_wrapping_label(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    ta = next(f for f in fields if f.kind == "textarea")
    assert ta.label == "Cover letter"


def test_select_options_drop_placeholder(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    sel = next(f for f in fields if f.kind == "select")
    assert sel.label == "Years of experience"
    # Leading "Select..." placeholder must be filtered out.
    assert sel.options == ["0-2", "3-5", "6+"]
    assert "Select..." not in sel.options


def test_aria_label_only_input(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    tel = next(f for f in fields if f.kind == "tel")
    assert tel.label == "Phone number"


def test_checkbox_field(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    cb = next(f for f in fields if f.kind == "checkbox")
    assert cb.label == "Are you willing to relocate?"


def test_radio_group_options(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    radio = next(f for f in fields if f.kind == "radio")
    assert radio.options == ["Yes", "No"]


def test_radio_group_label_is_legend(fresh_page):
    """The radio group's label should be the fieldset <legend> question,
    NOT the text of the first radio option.

    See tests/FINDINGS.md — extract_fields currently returns the option label.
    """
    fields = form_filler.extract_fields(fresh_page)
    radio = next(f for f in fields if f.kind == "radio")
    assert "authorized to work" in radio.label.lower()


# --------------------------------------------------------------------------
# apply_answers
# --------------------------------------------------------------------------
def test_apply_text_email_textarea_tel(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    answers = [
        FieldAnswer("f0", "Alice Smith", 0.9, False),
        FieldAnswer("f1", "alice@example.com", 0.9, False),
        FieldAnswer("f2", "I would love this role.", 0.8, False),
        FieldAnswer("f6", "+1 555 0100", 0.9, False),
    ]
    notes = form_filler.apply_answers(fresh_page, fields, answers)
    assert notes == []
    assert fresh_page.eval_on_selector("#fullname", "e => e.value") == "Alice Smith"
    assert fresh_page.eval_on_selector("#email", "e => e.value") == "alice@example.com"
    assert (
        fresh_page.eval_on_selector("textarea[name=cover]", "e => e.value")
        == "I would love this role."
    )
    assert fresh_page.eval_on_selector("input[name=phone]", "e => e.value") == "+1 555 0100"


def test_apply_select_option(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    sel = next(f for f in fields if f.kind == "select")
    form_filler.apply_answers(fresh_page, fields, [FieldAnswer(sel.field_id, "3-5", 0.9, False)])
    assert fresh_page.eval_on_selector("#experience", "e => e.value") == "3-5"


def test_apply_checkbox_check(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    cb = next(f for f in fields if f.kind == "checkbox")
    form_filler.apply_answers(fresh_page, fields, [FieldAnswer(cb.field_id, "yes", 0.9, False)])
    assert fresh_page.eval_on_selector("#relocate", "e => e.checked") is True


def test_apply_checkbox_uncheck(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    cb = next(f for f in fields if f.kind == "checkbox")
    # Pre-check it, then ask to set it off.
    fresh_page.eval_on_selector("#relocate", "e => { e.checked = true; }")
    form_filler.apply_answers(fresh_page, fields, [FieldAnswer(cb.field_id, "no", 0.9, False)])
    assert fresh_page.eval_on_selector("#relocate", "e => e.checked") is False


def test_apply_radio_by_option_label(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    radio = next(f for f in fields if f.kind == "radio")
    form_filler.apply_answers(fresh_page, fields, [FieldAnswer(radio.field_id, "Yes", 0.9, False)])
    checked = fresh_page.eval_on_selector(
        "input[name=authorized]:checked", "e => e.value"
    )
    assert checked == "yes"


def test_apply_radio_prefers_exact_match_over_substring(page, fixture_url):
    """I5 (RED): radio matching must prefer EXACT normalized equality before any
    containment/substring fallback.

    Options are ["Yes", "Not applicable", "No"] with "Not applicable" placed
    before "No". Answering "No" must select the option labelled exactly "No",
    NOT "Not applicable" (which merely *contains* "no"). The current substring
    logic in src/form_filler._fill_one wrongly checks "Not applicable".
    See tests/FINDINGS.md.
    """
    page.goto(fixture_url("radio_exact.html"))
    fields = form_filler.extract_fields(page)
    radio = next(f for f in fields if f.kind == "radio")
    form_filler.apply_answers(page, fields, [FieldAnswer(radio.field_id, "No", 0.9, False)])

    checked = page.eval_on_selector("input[name=sponsor]:checked", "e => e.value")
    assert checked == "no"
    assert page.eval_on_selector("input[value=na]", "e => e.checked") is False


def test_apply_skips_blank_values(fresh_page):
    fields = form_filler.extract_fields(fresh_page)
    # Blank value should leave the field untouched (no exception, no note).
    notes = form_filler.apply_answers(fresh_page, fields, [FieldAnswer("f0", "", 0.0, True)])
    assert notes == []
    assert fresh_page.eval_on_selector("#fullname", "e => e.value") == ""


# -- scoping: ignore site chrome (search bars, nav, job-alerts, marketing) ------

def test_extraction_scopes_to_application_form(page, fixture_url):
    """A careers page with a job-search bar, nav, footer job-alert widget and a
    marketing (SMS) opt-in must yield ONLY the real application questions."""
    page.goto(fixture_url("noisy_form.html"))
    fields = form_filler.extract_fields(page)
    labels = [f.label for f in fields]
    # exactly the three real application questions
    assert set(labels) == {"Full name", "Email address", "Any non-compete restrictions?"}
    blob = " ".join(labels).lower()
    # none of the noise leaked in
    assert "search" not in blob and "location" not in blob
    assert "alert" not in blob and "how often" not in blob
    assert "subscribe" not in blob and "sms" not in blob
    assert all(f.kind != "checkbox" for f in fields)  # SMS marketing box dropped


def test_react_select_label_less_twin_is_dropped(page, fixture_url):
    """Greenhouse's react-select dropdowns emit a role=combobox input (which
    carries the question label) plus a label-less value twin inside the widget
    shell. Only the two labelled questions must be extracted -- never the twins
    (which used to surface as opaque "f24"/"f28" with no question text)."""
    page.goto(fixture_url("react_select_form.html"))
    fields = form_filler.extract_fields(page)
    labels = [(f.label or "").strip() for f in fields]
    assert set(labels) == {
        "Are you legally authorized to work in the country where this role is located?",
        "What is the source of your right to work where this role is listed?",
    }
    # no label-less field leaked through (the dropped twins)
    assert "" not in labels
    assert len(fields) == 2
