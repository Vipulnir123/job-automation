# Test findings (red tests = suspected src bugs)

These tests assert the CORRECT behavior and currently FAIL ("red"). They are not
test bugs — they document real defects for the implementer to fix in `src/`.

---

## 1. Radio group label is the first option's label, not the fieldset legend

- **Test:** `tests/test_form_filler.py::test_radio_group_label_is_legend`
- **Expected:** For a radio group inside `<fieldset><legend>Are you authorized
  to work in this country?</legend> ...`, the resulting `FormField.label` should
  be the legend/question text (`"Are you authorized to work..."`).
- **Actual:** `FormField.label == "Yes"` — the text of the first radio option.
  The group therefore has no usable question text, so the Brain is asked a field
  labelled "Yes" instead of the real question.
- **Suspected source:** `src/form_filler.py:79`

  ```js
  label: labelFor(el.closest('fieldset') ? el : el) ,
  ```

  The ternary is a no-op — both branches pass `el` (the radio input). `labelFor`
  (`src/form_filler.py:23-49`) checks the *wrapping* `<label>` (lines 28-29) and
  the radio's own `label[for]` BEFORE it ever reaches the `fieldset`/`legend`
  branch (lines 37-41). So for the common pattern
  `<label><input type="radio"> Yes</label>` the group label resolves to the
  option text "Yes" and the legend is never consulted.

- **Likely fix:** pass the fieldset to `labelFor` when present so the
  wrapping-label/`label[for]` branches are skipped and the legend is used, e.g.

  ```js
  label: labelFor(el.closest('fieldset') || el),
  ```

  (A `<fieldset>` has no `closest('label')` and no `label[for]`, so `labelFor`
  would fall through to the `legend` branch.) The per-option `options` list is
  built separately from `labelFor(r)` on each radio (`src/form_filler.py:74-77`)
  and already returns "Yes"/"No" correctly, so it should be unaffected.

---

## Notes / confirmed working (green)

The remaining 52 tests pass, confirming these behave correctly:

- `extract_fields`: text (`label[for]`), email, textarea (wrapping `<label>`),
  select (drops the leading `Select...` placeholder option), checkbox,
  aria-label-only input, and `required` detection.
- `apply_answers`: fills text/email/textarea/tel, selects an option by label,
  checks/unchecks a checkbox, selects a radio by matching option label, and
  skips blank values without error.
- `brain._extract_json`: raw JSON, fenced ```json block with prose, bare fenced
  block, JSON embedded in prose, and raises `ValueError` on non-JSON / empty.
- `adapters.pick_adapter`: greenhouse, lever, linkedin, naukri, indeed, workday
  (both domains), oracle (oraclecloud + /CandidateExperience), generic fallback.
- `human_loop._flag` / `review()` (approve, edit-then-approve, cancel,
  blocked-until-required-filled) and `applicator._apply_always_ask`.
- `gmail_otp._CODE_RE`: extracts 4-8 digit codes; ignores no-digit text, a
  10-digit run (phone number), and a lone 3-digit number.

---

## 2. I1 — review() approves unconfirmed sensitive fields with a non-blank value

- **Tests:** `tests/test_human_loop.py::test_review_blocks_approve_of_unconfirmed_nonblank_sensitive_field`,
  `::test_review_confirm_command_satisfies_gate_without_changing_value`
- **Expected (contract):** `review()` must NOT return `approved=True` while any
  answer has `needs_human=True and not edited_by_human` — regardless of whether
  the value is blank or non-blank. Typing `a` while such a field remains is
  refused and the loop continues. A NEW command `c <id>` (confirm) sets that
  field's `edited_by_human=True` WITHOUT changing its value, satisfying the gate;
  editing (`e <id>`) also satisfies it.
- **Actual:** The approve gate only blocks BLANK needs_human fields
  (`src/human_loop.py:67-70`): `blocking = [a for a in answers if a.needs_human
  and not a.edited_by_human and _is_blank(a.value)]`. A sensitive field with a
  pre-filled non-blank value (e.g. a demographic default "Prefer not to say")
  sails through — `a` → confirm → submitted without the human ever confirming it.
  There is also no `c`/confirm command.
- **Suspected source:** `src/human_loop.py:67-70` (drop the `_is_blank(a.value)`
  condition) and the action dispatch at `src/human_loop.py:60-83` (add a `c`
  command that sets `edited_by_human=True` on the target without touching value).

## 3. I4 — OTP extraction grabs the first arbitrary number, not the real code

- **Tests:** `tests/test_gmail_otp.py::test_extract_code_prefers_keyword_or_sixdigit`,
  `::test_extract_code_returns_none_for_phone_without_keyword`
- **Expected (contract):** a new `extract_code(text: str) -> str | None` in
  `src/gmail_otp.py` that prefers a digit run adjacent to a keyword
  ("code"/"verification"/"passcode"/"otp"/"pin", case-insensitive) or a
  standalone 6-digit token, over earlier unrelated numbers; returns None when
  nothing plausible is present.
  - "Your order 2026 total was 1200. Your verification code is 482913." → "482913"
  - "123456 is your LinkedIn verification code" → "123456"
  - "Use passcode 7788 to continue" → "7788"
  - "No code here, call 9876543210" → None
- **Actual:** `extract_code` does not exist (tests fail with ImportError). The
  current `_CODE_RE.search` (`src/gmail_otp.py:30`, used at line 115) returns the
  FIRST 4-8 digit run, so for the order/total example it would return "2026",
  not the real code "482913".
- **Suspected source:** `src/gmail_otp.py:30` + `:115` — add the keyword-aware
  `extract_code` and use it in `wait_for_code`. `_CODE_RE` can remain as a helper.

## 4. I5 — radio option matched by substring selects the wrong option

- **Test:** `tests/test_form_filler.py::test_apply_radio_prefers_exact_match_over_substring`
- **Fixture:** `tests/fixtures/radio_exact.html` (options "Yes", "Not applicable",
  "No" — "Not applicable" intentionally placed before "No").
- **Expected (contract):** radio matching prefers EXACT normalized equality
  (case/space-insensitive) before any containment fallback, so answering "No"
  selects the option labelled exactly "No".
- **Actual:** answering "No" checks "Not applicable" (value `na`) and leaves the
  real "No" unchecked, because the match is a substring test and
  "not applicable" contains "no".
- **Suspected source:** `src/form_filler.py:206` —
  `if lbl and ans.value.strip().lower() in lbl.strip().lower():`. Try an exact
  normalized equality pass over all radios first, then fall back to containment.
