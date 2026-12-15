"""Generic form engine: detect answerable fields, then fill approved answers.

Works on standard HTML application forms (Greenhouse, Lever, most company ATS
pages). Platform-specific adapters can override extraction/filling where a site
is unusual (see src/adapters/).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Optional

from .models import FieldAnswer, FormField

ROOT = Path(__file__).resolve().parent.parent

# Secret-input predicate — the SINGLE source of truth for "this control holds a
# password / OTP / other secret and must never be extracted, screenshotted, or
# saved". Deliberately conservative: it matches whole-word pwd/otp/cvv/ssn/secret/
# totp (so 'pincode' and 'passport' are NOT secrets) but any 'password'/'passwd'
# substring, plus the password/OTP autocomplete tokens and type=password.
#
# `_SECRET_PREDICATE_JS` defines `isSecretInput(el)` in the page; it is reused
# verbatim by src/browser.py's redacting screenshot so the DOM-blank predicate and
# the extraction-skip predicate can never drift apart.
_SECRET_NAME_RE = re.compile(
    r"password|passwd|\bpwd\b|\botp\b|\bcvv\b|\bssn\b|\bsecret\b|\btotp\b", re.I
)

_SECRET_PREDICATE_JS = r"""
  const isSecretInput = (el) => {
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (type === 'password') return true;
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
    if (['current-password', 'new-password', 'one-time-code'].includes(ac)) return true;
    const hay = ((el.getAttribute('name') || '') + ' ' + (el.getAttribute('id') || ''));
    return /password|passwd|\bpwd\b|\botp\b|\bcvv\b|\bssn\b|\bsecret\b|\btotp\b/i.test(hay);
  };
"""


def looks_secret(text: str) -> bool:
    """True if a field label / name / kind looks like a password/OTP/secret.

    The Python mirror of the JS name/id test in `_SECRET_PREDICATE_JS`, used for
    defense-in-depth redaction on saved records. Whole-word matching keeps
    'pincode' and 'passport' non-secret.
    """
    return bool(_SECRET_NAME_RE.search(text or ""))

# Runs in the page. Tags each answerable control with a stable data-jaf-id and
# returns its metadata (label, kind, options, required). Label resolution tries,
# in order: <label for>, wrapping <label>, aria-label/aria-labelledby, the
# question text of a fieldset, placeholder, then the name attribute.
_EXTRACT_JS = r"""
() => {""" + _SECRET_PREDICATE_JS + r"""
  const out = [];
  let i = 0;
  const seenRadioGroups = new Set();

  // Clear any stale tags from a previous step/extraction so the ids and the
  // "how many fields are on this step" counts reflect the CURRENT DOM only.
  // (Some multi-step forms, e.g. Naukri, leave old data-jaf-id attributes behind.)
  document.querySelectorAll('[data-jaf-id]').forEach((el) => {
    el.removeAttribute('data-jaf-id');
  });

  const labelFor = (el) => {
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l && l.innerText.trim()) return l.innerText.trim();
    }
    const wrap = el.closest('label');
    if (wrap && wrap.innerText.trim()) return wrap.innerText.trim();
    const al = el.getAttribute('aria-label');
    if (al) return al.trim();
    const alb = el.getAttribute('aria-labelledby');
    if (alb) {
      const r = document.getElementById(alb);
      if (r && r.innerText.trim()) return r.innerText.trim();
    }
    const fs = el.closest('fieldset');
    if (fs) {
      const lg = fs.querySelector('legend');
      if (lg && lg.innerText.trim()) return lg.innerText.trim();
    }
    // Nearest preceding label-ish text within the field's container.
    const grp = el.closest('div,section,li,fieldset') || el.parentElement;
    if (grp) {
      const lbl = grp.querySelector('label,legend,.label,.question');
      if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
    }
    return el.getAttribute('placeholder') || el.getAttribute('name') || '';
  };

  const visible = (el) => {
    const s = window.getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  // Scope extraction to the actual application form so we don't scrape the host
  // page's search bars, job-alert widgets, nav and footer inputs (the "it parsed
  // the search box / f24 f28" bug). Prefer a known ATS form container, else the
  // <form> that holds a Submit/Apply control, else the form with the most labelled
  // questions; fall back to the whole document only when there is no form at all,
  // so single-input pages still work.
  const findScope = () => {
    const known = document.querySelector(
      '#application_form, form#application-form, .application--form, #grnhse_app');
    if (known) return known;
    const submit = document.querySelector(
      "button[type=submit], input[type=submit], button[id*='submit' i]");
    const sform = submit && submit.closest('form');
    if (sform) return sform;
    const forms = Array.from(document.querySelectorAll('form'));
    const score = (f) => f.querySelectorAll('label, fieldset, legend').length;
    forms.sort((a, b) => score(b) - score(a));
    if (forms.length && score(forms[0]) > 0) return forms[0];
    return document;
  };
  const scope = findScope();

  // Deny-list for search / filter / job-alert / subscribe widgets. Many are
  // type=text (e.g. "Search for job title") so the type filter below misses them;
  // match their placeholder / name / id / aria-label text instead.
  const NOISE_RE = /(^|[^a-z])(search|keyword|find a job|filter|sort by|alert|how often|subscribe|notify me|newsletter|mailing list)([^a-z]|$)/i;
  const noiseText = (el) =>
    (el.getAttribute('placeholder') || '') + ' ' +
    (el.getAttribute('name') || '') + ' ' +
    (el.getAttribute('id') || '') + ' ' +
    (el.getAttribute('aria-label') || '');

  scope.querySelectorAll('input, textarea, select').forEach((el) => {
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'reset', 'image', 'search'].includes(type)) return;
    if (el.disabled || el.readOnly) return;
    // File inputs are often visually hidden behind a styled "Attach" button
    // (Greenhouse's resume upload); Playwright can still set them, so keep them.
    // Everything else that's invisible is skipped.
    if (type !== 'file' && !visible(el)) return;
    // Skip search / alert / subscribe widgets and anything inside site chrome.
    // Check the resolved label too — a marketing opt-in's "Subscribe to …" text
    // lives in its <label>, not its name/placeholder.
    if (NOISE_RE.test(noiseText(el) + ' ' + (labelFor(el) || ''))) return;
    if (el.closest('nav, header, footer, [role=search], [role=navigation], form[role=search], [aria-label*="search" i]')) return;

    // COMPOSITE-WIDGET TWIN: react-select (Greenhouse's job-boards UI and many
    // other ATS) renders each dropdown as a role=combobox input that carries the
    // question label PLUS a second, label-less value/placeholder input inside the
    // same widget shell. That twin would surface as an opaque "f24" with no
    // question text next to the real, labelled dropdown. Drop any label-less
    // control that lives inside a react-select widget and is not the combobox
    // itself — the labelled combobox (and every genuine field) is unaffected.
    if (!labelFor(el)
        && el.getAttribute('role') !== 'combobox'
        && el.closest('[class*="select-shell"], [class*="select__"], [class*="react-select"]')) {
      return;
    }

    // SECRET HYGIENE: never surface a password / OTP / secret control as an
    // answerable field. The AI must never see or type a secret — only
    // browser.type_secret (deterministic code) does. Skip it entirely so it
    // reaches no prompt, no saved record, and no log.
    if (isSecretInput(el)) return;

    // Group radios by name — one FormField per group.
    if (type === 'radio') {
      const name = el.getAttribute('name') || '';
      if (name && seenRadioGroups.has(name)) return;
      if (name) seenRadioGroups.add(name);
      const group = name
        ? Array.from(scope.querySelectorAll(`input[type=radio][name="${CSS.escape(name)}"]`))
        : [el];
      const id = 'f' + (i++);
      el.setAttribute('data-jaf-id', id);
      const options = group.map((r) => {
        const l = labelFor(r);
        return l || r.value;
      });
      out.push({
        // Pass the fieldset (when present) to labelFor so the wrapping-label /
        // label[for] branches are skipped and the group's <legend> question text
        // is used, instead of the first option's label (e.g. "Yes"). A <fieldset>
        // has no closest('label') and no label[for], so labelFor falls through to
        // the legend branch. Per-option `options` above still uses labelFor(r).
        id, kind: 'radio', label: labelFor(el.closest('fieldset') || el),
        groupName: name, options, required: group.some((r) => r.required),
      });
      return;
    }

    const id = 'f' + (i++);
    el.setAttribute('data-jaf-id', id);

    let kind = type;
    let options = [];
    if (el.tagName.toLowerCase() === 'select') {
      kind = 'select';
      options = Array.from(el.options)
        .map((o) => o.label || o.value)
        .filter((t) => t && t.trim() && !/^select\b/i.test(t));
    } else if (el.tagName.toLowerCase() === 'textarea') {
      kind = 'textarea';
    } else if (type === 'checkbox') {
      kind = 'checkbox';
    } else if (type === 'file') {
      kind = 'file';
    } else if (['email', 'tel', 'date'].includes(type)) {
      kind = type;
    } else {
      kind = 'text';
    }

    out.push({
      id, kind, label: labelFor(el), options,
      required: !!el.required,
      current: (el.value || '').slice(0, 200),
      placeholder: el.getAttribute('placeholder') || '',
    });
  });
  return out;
}
"""


def extract_fields(page: Any) -> list[FormField]:
    raw = page.evaluate(_EXTRACT_JS)
    fields: list[FormField] = []
    for r in raw:
        fields.append(
            FormField(
                field_id=r["id"],
                label=(r.get("label") or "").strip(),
                kind=r["kind"],
                selector=f'[data-jaf-id="{r["id"]}"]',
                required=bool(r.get("required", False)),
                options=[o.strip() for o in r.get("options", []) if o and o.strip()],
                current_value=r.get("current", ""),
                placeholder=r.get("placeholder", ""),
            )
        )
    return fields


def apply_answers(
    page: Any,
    fields: list[FormField],
    answers: list[FieldAnswer],
    *,
    documents: dict[str, str] | None = None,
) -> list[str]:
    """Fill the approved answers into the page. Returns a list of notes/warnings."""
    notes: list[str] = []
    docs = documents or {}
    by_id = {f.field_id: f for f in fields}
    ans_by_id = {a.field_id: a for a in answers}

    # File/upload fields are handled OUTSIDE the LLM: the brain never sees
    # document paths. Match each file field to a document by its label.
    for field in fields:
        if field.kind == "file":
            try:
                _fill_file(page, field, docs, notes)
            except Exception as exc:
                notes.append(f"[{field.field_id}] could not attach file "
                             f"({field.label!r}): {exc}")

    for fid, ans in ans_by_id.items():
        field = by_id.get(fid)
        if field is None:
            continue
        if field.kind == "file":
            continue  # already handled above, outside the LLM
        if ans.value is None or ans.value == "":
            continue  # leave blank fields untouched

        try:
            _fill_one(page, field, ans, docs, notes)
        except Exception as exc:
            notes.append(f"[{fid}] could not fill ({field.label!r}): {exc}")
    return notes


def _fill_one(page, field: FormField, ans: FieldAnswer, documents, notes) -> None:
    loc = page.locator(field.selector).first

    if field.kind in ("text", "email", "tel", "date", "textarea"):
        loc.fill(ans.value)

    elif field.kind == "select":
        try:
            loc.select_option(label=ans.value)
        except Exception:
            loc.select_option(value=ans.value)

    elif field.kind == "checkbox":
        val = ans.value.strip().lower()
        affirmative = val in (
            "yes", "true", "1", "on", "checked", "agree", "accept",
            "i agree", "i accept",
        )
        negative = val in ("no", "false", "0", "off", "unchecked")
        if affirmative:
            loc.check()
        elif negative:
            loc.uncheck()
        # Any other value (e.g. free text) leaves the checkbox UNCHANGED so a
        # consent box is never silently unchecked by a non-affirmative answer.

    elif field.kind == "radio":
        _fill_radio(page, field, ans, notes)

    elif field.kind == "file":
        # File fields are handled outside the LLM (see _fill_file / apply_answers);
        # if we reach here the caller passed an explicit document key or path.
        path = documents.get(ans.value) or ans.value
        try:
            loc.set_input_files(path)
        except Exception as exc:
            notes.append(f"[{field.field_id}] file upload failed: {exc}")


def _norm(s: str) -> str:
    return (s or "").strip().casefold()


def _fill_radio(page, field: FormField, ans: FieldAnswer, notes) -> None:
    # Resolve the group name. Fall back to the data-jaf-id selector if the name
    # has odd characters that make a `name="..."` CSS selector unreliable.
    name = page.evaluate(
        '(sel) => document.querySelector(sel)?.getAttribute("name")',
        field.selector,
    )

    def _safe_name_selector(nm: str) -> str | None:
        # A quote or backslash in the name would break a quoted attribute
        # selector; signal the caller to use the JS-filter fallback instead.
        if nm is None or any(c in nm for c in '"\\'):
            return None
        return f'input[type=radio][name="{nm}"]'

    sel = _safe_name_selector(name) if name else None
    if sel is not None:
        radios = page.locator(sel)
    else:
        # Fallback: enumerate all radios sharing this group's name via JS, keyed
        # by their current DOM order so nth() lines up with the labels below.
        radios = page.locator("input[type=radio]")

    count = radios.count()

    def _label_of(handle) -> str:
        return page.evaluate(
            """(el) => {
                const w = el.closest('label');
                if (w) return w.innerText.trim();
                if (el.id) {
                  const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                  if (l) return l.innerText.trim();
                }
                return el.value;
            }""",
            handle,
        )

    # Collect (index, label) for radios in this group.
    group_name = name or ""
    entries: list[tuple[int, str]] = []
    for idx in range(count):
        r = radios.nth(idx)
        handle = r.element_handle()
        if sel is None and group_name:
            # In the fallback path we iterate ALL radios, so filter by name.
            this_name = page.evaluate('(el) => el.getAttribute("name")', handle)
            if this_name != group_name:
                continue
        entries.append((idx, _label_of(handle)))

    want = _norm(ans.value)
    # 1) Exact normalized equality wins (so "No" never matches "Not applicable").
    for idx, lbl in entries:
        if _norm(lbl) == want:
            radios.nth(idx).check()
            return
    # 2) Fall back to substring containment.
    for idx, lbl in entries:
        if lbl and want in _norm(lbl):
            radios.nth(idx).check()
            return
    notes.append(f"[{field.field_id}] no radio matched {ans.value!r}")


def _fill_file(page, field: FormField, documents: dict[str, str], notes) -> None:
    """Attach a document to a file field by matching its label — outside the LLM.

    File paths are resolved against the project ROOT and NEVER sent to the brain.
    """
    label = (field.label or "").lower()
    doc_key = None
    if "cover" in label:
        doc_key = "cover_letter_pdf"
    elif "resume" in label or "cv" in label:
        doc_key = "resume_pdf"
    if doc_key is None:
        # Default an unlabeled/ambiguous file field to the resume if we have one.
        doc_key = "resume_pdf" if documents.get("resume_pdf") else None
    if doc_key is None:
        notes.append(f"[{field.field_id}] file field {field.label!r}: no matching document")
        return

    raw = (documents.get(doc_key) or "").strip()
    if not raw:
        notes.append(f"[{field.field_id}] file field {field.label!r}: no path set for {doc_key}")
        return

    path = Path(raw)
    if not path.is_absolute():
        path = ROOT / path
    if not path.exists():
        notes.append(f"[{field.field_id}] file {str(path)!r} not found — skipped")
        return

    try:
        page.locator(field.selector).first.set_input_files(str(path))
    except Exception as exc:
        notes.append(f"[{field.field_id}] file upload failed: {exc}")


# ============================================================================
# Required-consent auto-tick (Stage 4b, Phase 5 — locked decision #6)
# ----------------------------------------------------------------------------
# To FINISH a login/account-create flow a site often requires a single
# "I agree to the Terms / Privacy Policy" checkbox. The bot auto-ticks ONLY that
# required-agreement box and LOGS a line so the answers log shows it was ticked.
# It NEVER ticks optional / marketing opt-in boxes (newsletter, offers, updates)
# — even if the site marks one `required` — and it never touches a secret.
# ============================================================================

#: Phrases that mark a checkbox as a Terms / Privacy AGREEMENT we may auto-tick.
_CONSENT_LABEL_RE = re.compile(
    r"\bi agree\b|\bi accept\b|\bi have read\b|agree to|accept the|"
    r"\bterms\b|\bprivacy\b|\bconditions\b|\bt&c\b|\bt & c\b|"
    r"terms of service|terms of use|terms and conditions|user agreement|"
    r"privacy policy|privacy notice|data processing",
    re.I,
)

#: Phrases that mark a checkbox as an OPTIONAL / marketing opt-in — NEVER ticked,
#: even when the site (wrongly) flags it `required`.
_MARKETING_LABEL_RE = re.compile(
    r"newsletter|marketing|promotion|promotional|special offers?|\boffers?\b|"
    r"updates|subscribe|mailing list|\btips\b|news and|keep me posted|"
    r"email me|contact me|third[- ]part|partners|survey|product news",
    re.I,
)

# Enumerate the page's visible, enabled checkboxes, tagging each with a stable
# data-jaf-consent id and returning {id,label,required,checked}. Mirrors the
# label-resolution order of _EXTRACT_JS so a legend/aria-label question is read.
_CONSENT_EXTRACT_JS = r"""
() => {
  const out = [];
  let i = 0;
  const labelFor = (el) => {
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l && l.innerText.trim()) return l.innerText.trim();
    }
    const wrap = el.closest('label');
    if (wrap && wrap.innerText.trim()) return wrap.innerText.trim();
    const al = el.getAttribute('aria-label');
    if (al) return al.trim();
    const alb = el.getAttribute('aria-labelledby');
    if (alb) {
      const r = document.getElementById(alb);
      if (r && r.innerText.trim()) return r.innerText.trim();
    }
    const grp = el.closest('div,section,li,fieldset') || el.parentElement;
    if (grp) {
      const lbl = grp.querySelector('label,legend,.label,.question');
      if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
    }
    return el.getAttribute('aria-describedby') ? '' : (el.getAttribute('name') || '');
  };
  const visible = (el) => {
    const s = window.getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  document.querySelectorAll("input[type='checkbox']").forEach((el) => {
    if (el.disabled) return;
    if (!visible(el)) return;
    const id = 'c' + (i++);
    el.setAttribute('data-jaf-consent', id);
    out.push({
      id,
      label: labelFor(el),
      required: !!(el.required || el.getAttribute('aria-required') === 'true'),
      checked: !!el.checked,
    });
  });
  return out;
}
"""


def is_required_consent_label(label: str, *, required: bool) -> bool:
    """True iff a checkbox is a REQUIRED Terms/Privacy agreement we may auto-tick.

    PURE and unit-testable. A box qualifies only when it is actually ``required``
    AND its label reads as a terms/privacy agreement AND it is NOT a marketing /
    optional opt-in (the marketing exclusion wins even over a ``required`` flag, so
    a site that force-checks a newsletter box can never trick us into ticking it).
    """
    if not required:
        return False
    text = label or ""
    if _MARKETING_LABEL_RE.search(text):
        return False
    return bool(_CONSENT_LABEL_RE.search(text))


def _default_consent_log(line: str) -> None:
    """Best-effort append of a consent line to the standing answers log.

    Only used in production (the auth layer / tests always inject their own
    ``log``). Any failure is swallowed so a logging hiccup never breaks signup.
    """
    try:
        path = Path("~/Desktop/jobs/application-answers.md").expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line.rstrip("\n") + "\n")
    except Exception:  # noqa: BLE001
        pass


def tick_required_consent(
    page: Any, *, log: Optional[Callable[[str], None]] = None
) -> list[str]:
    """Auto-tick REQUIRED Terms/Privacy checkboxes to finish a signup, and LOG each.

    Returns the labels of the boxes it ticked. For each required agreement box
    (see :func:`is_required_consent_label`) that is not already checked, it calls
    ``page.locator(sel).first.check()`` and records a line via ``log`` (defaulting
    to the standing answers log). Optional / marketing boxes are left UNTOUCHED.

    Best-effort and non-raising: a broken page read ticks nothing and returns [].
    """
    emit = log if callable(log) else _default_consent_log
    try:
        boxes = page.evaluate(_CONSENT_EXTRACT_JS) or []
    except Exception:  # noqa: BLE001
        return []
    ticked: list[str] = []
    for box in boxes:
        label = (box.get("label") or "").strip()
        if not is_required_consent_label(label, required=bool(box.get("required"))):
            continue
        if box.get("checked"):
            # Already satisfied — nothing to tick, nothing to log.
            continue
        sel = f'[data-jaf-consent="{box.get("id")}"]'
        try:
            page.locator(sel).first.check()
        except Exception:  # noqa: BLE001 — a flaky box must not break the flow
            continue
        ticked.append(label)
        try:
            emit(f"[consent] auto-ticked required agreement to complete signup: {label!r}")
        except Exception:  # noqa: BLE001
            pass
    return ticked
