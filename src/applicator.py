"""Orchestrates one job application end to end.

Flow:
  1. pick the platform adapter from the URL
  2. log in if needed (CODE types password + reads OTP — AI never sees them)
  3. open the application form
  4. for each form step:
       a. extract fields
       b. Claude proposes answers (with confidence + needs_human flags)
       c. HUMAN REVIEW GATE — you approve / edit
       d. fill approved answers
       e. advance to next step (multi-step forms)
  5. submit — only after you approved
  6. save a record of what was submitted
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .adapters import pick_adapter, redetect_adapter
from .brain import Brain
from .gate import CliGate, Gate
from .profile_store import Profile

ROOT = Path(__file__).resolve().parent.parent


class Applicator:
    def __init__(self, settings, secrets):
        self.settings = settings
        self.secrets = secrets
        self.profile = Profile.load()
        brain_cfg = settings.brain
        self.brain = Brain(
            model=brain_cfg.get("model", "claude-opus-5-5"),
            effort=brain_cfg.get("effort", "medium"),
            backend=brain_cfg.get("backend", "auto"),
            cli_model=brain_cfg.get("cli_model", "sonnet"),
        )

    def apply(self, browser, job_url: str, job_context: str = "", dry_run: bool = False,
              gate: "Gate | None" = None, detect_walls: bool = False,
              email_assist=None, auth_resolver=None):
        # Default to the terminal gate so run.py and existing behaviour are unchanged;
        # the service worker passes a ServiceGate that resolves via the phone dashboard.
        gate = gate or CliGate()
        started = time.time()  # bound Gmail reads to mail that arrives during THIS run
        adapter_cls = pick_adapter(job_url)
        adapter = adapter_cls(self.settings.browser)
        print(f"\n→ Platform: {adapter.name}   |   {job_url}")

        # Code-login ONLY for sites with a dedicated login page (LinkedIn, Naukri);
        # their login() navigates there itself. Workday/Oracle/Indeed reach login
        # through the apply flow, so we must NOT pre-login on a blank page.
        if adapter.env_prefix and adapter.auto_login:
            try:
                print("→ Logging in (the code types your password; the AI never sees it)…")
                adapter.login(browser, self.secrets)
            except RuntimeError as exc:
                print(f"   ({exc})")
                if not gate.wall("login", "→ Please sign in in the browser window."):
                    print("✗ Aborted at login. Nothing submitted.")
                    return False

        print("→ Opening the application form…")
        adapter.open_form(browser, job_url)  # bot-check handled inside browser.goto()

        # Some ATSes (Greenhouse) EMBED their form on the company's own domain, so
        # the URL-based pick landed on the generic adapter. Re-detect from the now-
        # loaded DOM; if we upgraded, let the specific adapter run its own reveal so
        # extraction reads the real form (and, for Greenhouse, its iframe).
        _redet = redetect_adapter(adapter, browser)
        if _redet is not adapter:
            adapter = _redet
            print(f"→ Detected an embedded {adapter.name} form — switching to the "
                  f"{adapter.name} adapter.")
            adapter.open_form(browser, job_url)

        # Sites whose login/account is reached through the apply flow: let the
        # human sign in / create the account / click through in the visible window.
        # When an auth_resolver is present we SKIP this blind human-park (red-team
        # #8): the wall loop below detects the login/account wall and the resolver
        # tries a deterministic auto-login first, so auth isn't double-handled.
        if adapter.env_prefix and not adapter.auto_login and auth_resolver is None:
            if not gate.wall(
                "login",
                "→ If the site is asking you to sign in, create an account, or click "
                "Apply, do that in the browser window now. Continue once the "
                "application FORM (with fields) is on screen.",
            ):
                print("✗ Aborted before the form. Nothing submitted.")
                return False
            if hasattr(browser, "wait_past_bot_check"):
                browser.wait_past_bot_check()

        # Service mode: automatically detect human-only walls (CAPTCHA / login /
        # 2FA / consent) and hand each to the gate (the phone taps it on the live
        # browser), re-probing until the page is clear.
        if detect_walls:
            if not self._clear_walls(browser, gate, adapter, self.secrets,
                                     auth_resolver, email_assist=email_assist,
                                     since_epoch=started):
                print("✗ Aborted at a wall. Nothing submitted.")
                self._save_record(adapter, job_url, [], submitted=False)
                return False

        documents = self.profile.data.get("documents", {})
        all_approved: list = []
        threshold = self.settings.review.get("confidence_threshold", 0.75)
        always_ask = [t.lower() for t in self.settings.review.get("always_ask_topics", [])]

        step = 0
        wall_tries = 0
        while True:
            # BRAIN-CLEAR GUARD (red-team): the Brain must NEVER be invoked on an
            # auth page. Before extracting fields / asking Claude, re-check the page
            # — if a wall reappeared (e.g. a session expired into a login redirect),
            # route it back through the wall path (auto-login when possible), then
            # re-probe on a clean page. Only runs in service mode (detect_walls).
            if detect_walls:
                page = getattr(browser, "page", None)
                if page is not None:
                    from .wall_detector import PlaywrightProbe, classify  # lazy
                    try:
                        guard_res = classify(PlaywrightProbe(page))
                    except Exception:
                        guard_res = None
                    if guard_res is not None and guard_res.reason != "clear":
                        wall_tries += 1
                        if wall_tries > 5 or not self._clear_walls(
                                browser, gate, adapter, self.secrets, auth_resolver,
                                email_assist=email_assist, since_epoch=started):
                            print("✗ Aborted at an auth wall. Nothing submitted.")
                            self._save_record(adapter, job_url, all_approved, submitted=False)
                            return False
                        continue  # re-probe + re-extract on a (hopefully) clear page
            step += 1
            fields = adapter.get_fields(browser)
            if not fields:
                print(f"→ Step {step}: no fillable fields detected.")
            else:
                print(f"→ Step {step}: {len(fields)} field(s) detected. Asking Claude…")
                answers = self.brain.answer_fields(fields, self.profile, job_context)
                _apply_always_ask(answers, always_ask)

                result = gate.review(answers, threshold=threshold)
                if not result.approved:
                    print("✗ Cancelled by you. Nothing submitted.")
                    self._save_record(adapter, job_url, all_approved, submitted=False)
                    return False

                notes = adapter.fill(browser, fields, result.answers, documents=documents)
                for n in notes:
                    print(f"   ! {n}")
                all_approved.extend(result.answers)

            if not adapter.is_multi_step:
                break
            print("→ Advancing to the next step…")
            if not adapter.advance(browser):
                break

        if self.settings.output.get("screenshots", True):
            shot = f"{self.settings.output.get('screenshots_dir', 'screenshots')}/" \
                   f"{adapter.name}-{int(time.time())}.png"
            try:                                   # best-effort: never fail the job on a shot
                browser.screenshot(shot)
                print(f"→ Screenshot saved: {shot}")
            except Exception as exc:               # noqa: BLE001
                print(f"→ (screenshot skipped: {exc})")

        # SAFETY: never offer to submit an empty / un-reviewed application. If no
        # fields were ever found and approved, there is nothing to send.
        if not all_approved:
            print(
                "\n✗ No application-form fields were found, so there is nothing to "
                "review or submit — nothing was sent.\n"
                "  Likely causes: the site blocked automation, or you weren't "
                "signed in / not on the form page when fields were read.\n"
                "  The browser is still open — if the form IS visible, this "
                "adapter's field selectors need tuning for this site."
            )
            self._save_record(adapter, job_url, all_approved, submitted=False)
            return False

        if dry_run:
            print("◼ DRY RUN — form filled but NOT submitted. Review the browser.")
            self._save_record(adapter, job_url, all_approved, submitted=False)
            return True

        # Final explicit confirmation before the irreversible submit.
        if not gate.confirm_submit():
            print("✗ Not submitted. The filled form is still open in the browser.")
            self._save_record(adapter, job_url, all_approved, submitted=False)
            return False

        print("→ Submitting…")
        gate.before_submit()           # commit 'submitting' BEFORE the click (at-most-once)
        try:
            adapter.submit(browser)
        except Exception:
            gate.after_submit(False)
            raise
        gate.after_submit(True)
        print("✓ Submitted.")
        self._save_record(adapter, job_url, all_approved, submitted=True)
        return True

    # Reasons whose wall screenshot is suppressed entirely (defense-in-depth: a
    # password/OTP may be on screen; never ship even a redacted shot to the phone).
    _NO_SHOT_REASONS = frozenset({"login", "account", "2fa"})

    @staticmethod
    def _adapter_has_tuned_login(adapter) -> bool:
        """True iff ``adapter`` is a KNOWN adapter with a TUNED, honeypot-safe
        login(): it has an env_prefix, reaches login through the apply flow
        (auto_login is False), and exposes a callable login(). Generic/unknown
        adapters (no env_prefix) and up-front-login adapters (auto_login True) are
        excluded — they keep using the generic auth_resolver path."""
        if adapter is None:
            return False
        if not getattr(adapter, "env_prefix", ""):
            return False
        if getattr(adapter, "auto_login", True):
            return False
        return callable(getattr(adapter, "login", None))

    def _run_tuned_login(self, adapter, browser, secrets) -> bool:
        """Call the adapter's tuned login() once. Return True if it RAN (so the
        caller re-probes), False if credentials were missing or login raised (so
        the caller degrades to the generic auth_resolver path). Never crashes the
        job: every failure is contained here."""
        try:
            adapter.login(browser, secrets)
            return True
        except Exception:  # noqa: BLE001 — cred-missing / login error -> generic path
            return False

    def _clear_walls(self, browser, gate, adapter=None, secrets=None,
                     auth_resolver=None, *, email_assist=None,
                     since_epoch: float | None = None, max_rounds: int = 5) -> bool:
        """Detect human-only walls on the current page and clear each until the
        page is clear. Returns False only when the application must abort.

        For login/account walls, when an ``auth_resolver`` is present it runs a
        deterministic, code-only auto-login FIRST (red-team #8). Its verdict routes:
        'recovered' re-probes and continues; 'captcha'/'2fa' falls to the human gate
        with that reason; 'stuck' parks the human with the original reason.

        When an ``email_assist`` is given, email walls are helped best-effort: an
        email-verification wall auto-opens a claimed single-use link in this same
        browser and re-probes; a 2FA wall surfaces the code on the wall card. All
        assist failures fall through to the normal human hand-off.

        A missing page (unit tests) or detector error is treated as 'clear' so this
        never blocks the flow spuriously. On max-rounds exhaustion where the last
        reason was login/account we PARK (return False) rather than silently fill
        behind an unverified login (red-team #7)."""
        page = getattr(browser, "page", None)
        if page is None:
            return True
        from . import wall_detector  # lazy
        from .wall_detector import PlaywrightProbe, classify  # lazy
        shots_dir = self.settings.output.get("screenshots_dir", "screenshots")
        since = since_epoch or 0.0
        last_reason = None
        tuned_login_tried = False
        for _ in range(max_rounds):
            try:
                res = classify(PlaywrightProbe(page))
            except Exception:
                return True
            if res.reason == "clear":
                return True

            reason = res.reason
            prompt = res.prompt
            last_reason = reason

            # ADAPTER LOGGED-IN OVERRIDE (the Amadeus loop fix): classify() flags a
            # login/account wall from HEURISTICS — a residual password input, a
            # login-ish URL, or "sign in"/"password" body text. Those can persist on
            # a page we are ALREADY past: e.g. a Workday apply wizard that still has a
            # "Sign In" link in its header, or a hidden login node left in the DOM.
            # Without this, after the human signs in and taps Done, the SAME page
            # re-classifies as login every round and the job burns all max_rounds and
            # fails ("application returned not-ok"). So on a login/account wall, if the
            # adapter has a precise, NON-navigating logged-in signal and it says we're
            # in, trust it over classify() and proceed. (Returns None when unsure, so
            # a real sign-in form — probe False/None — still parks the human.)
            if reason in ("login", "account") and adapter is not None:
                _probe = getattr(adapter, "auth_logged_in_probe", None)
                if callable(_probe):
                    try:
                        _in = _probe(browser)
                    except Exception:  # noqa: BLE001 — never crash the wall loop
                        _in = None
                    if _in is True:
                        print("✓ Already signed in (adapter confirms the apply wizard "
                              "is on screen) — proceeding past the login wall.")
                        return True

            # TUNED ADAPTER LOGIN (preferred, honeypot-safe): for a KNOWN adapter
            # whose login() is tuned (auto_login False + env_prefix, reaching login
            # through the apply flow — e.g. Workday), try the adapter's own login
            # FIRST on a login/account wall, then re-probe. Only once per wall-clear
            # cycle; a cred-missing / raising login degrades cleanly to the generic
            # auth_resolver path below (never crashes the job). The code types the
            # password; the AI never sees it; nothing is submitted here.
            if (reason in ("login", "account") and not tuned_login_tried
                    and self._adapter_has_tuned_login(adapter)):
                tuned_login_tried = True
                if self._run_tuned_login(adapter, browser, secrets):
                    continue  # re-probe: the page should now be past the login
                # creds missing or login raised -> fall through to the generic path.

            # AUTO-AUTH: try a deterministic code-only login BEFORE bothering the
            # human (login/account walls only). Never invokes the Brain.
            if auth_resolver is not None and reason in ("login", "account"):
                host = _current_host(browser)
                try:
                    outcome = auth_resolver.resolve(
                        browser, gate, adapter, reason, host, since_epoch=since)
                except Exception:  # noqa: BLE001 — auth failure must not crash the job
                    outcome = "stuck"
                if outcome == "recovered":
                    continue  # re-probe: the page should now be past the login
                if outcome in ("captcha", "2fa"):
                    reason = outcome  # fall to the human gate with that reason
                    prompt = wall_detector.PROMPTS.get(outcome, prompt)
                # AUTO-SKIP a dead-end account wall: creation is disabled / not
                # allow-listed for this host OR there's no vault to persist into,
                # and no existing login worked — so neither code nor a human tap can
                # clear it. Dropping it keeps the single worker from blocking on a
                # park nobody can resolve. (Login walls still park — a human may be
                # able to sign in there.)
                if outcome == "stuck" and reason == "account" \
                        and not _safe_can_create(auth_resolver, host) \
                        and hasattr(gate, "skip"):
                    print("↷ Account creation isn't enabled for this site and no "
                          "existing login worked — skipping (nothing a tap could clear).")
                    gate.skip("account", "Account creation not enabled for this "
                              "site; no existing login worked.")
                    return False
                # 'stuck' -> keep (login/account) and hand to the human below.

            # Email verification: auto-open a claimed verification link in the
            # shared Chrome and re-probe (never raw-fetched — opened in-browser).
            # If the open fails, surface the link so the human can finish manually
            # (the link is already claimed, so a peer session won't also open it).
            if email_assist is not None and reason == "email_verify":
                link = email_assist.fetch_claimable_link(since_epoch=since)
                if link:
                    try:
                        browser.goto(link)
                        print("→ Opened the email verification link in the browser.")
                        continue  # re-probe: the page may now show the form
                    except Exception:
                        prompt = (f"{prompt}\n\nWe found your verification link but "
                                  f"couldn't open it automatically — open it yourself:\n{link}")

            # 2FA / OTP: surface the code from Gmail on the wall card.
            if email_assist is not None and reason == "2fa":
                code = email_assist.fetch_code(since_epoch=since)
                if code:
                    prompt = f"{prompt}\n\nCode from your email: {code}"

            # Screenshot — SUPPRESSED for login/account/2fa (a secret may be visible).
            shot = None
            if reason not in self._NO_SHOT_REASONS and \
                    self.settings.output.get("screenshots", True):
                shot = f"{shots_dir}/wall-{int(time.time())}.png"
                try:
                    browser.screenshot(shot)
                except Exception:
                    shot = None
            if not gate.wall(reason, prompt, screenshot=shot):
                return False
        # Exhausted the rounds. Never fill behind an unverified login (red-team #7).
        if last_reason in ("login", "account"):
            return False
        return True  # gave up detecting after max_rounds; proceed to the form

    def _save_record(self, adapter, job_url, answers, submitted):
        from .form_filler import looks_secret  # lazy: shared secret predicate

        out_dir = ROOT / self.settings.output.get("applications_dir", "applications")
        out_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "platform": adapter.name,
            "url": job_url,
            "submitted": submitted,
            "answers": [
                {
                    "field_id": a.field_id, "label": a.label,
                    # Defense-in-depth: a secret should never have reached an
                    # answer at all (extract_fields skips password/OTP inputs), but
                    # if a label/kind looks secret, mask the value so no password
                    # can ever be written to applications/*.json.
                    "value": (
                        "[redacted]"
                        if looks_secret(a.label) or looks_secret(getattr(a, "kind", ""))
                        else a.value
                    ),
                    "confidence": a.confidence, "needs_human": a.needs_human,
                    "edited_by_human": a.edited_by_human,
                }
                for a in answers
            ],
        }
        fname = out_dir / f"{adapter.name}-{int(time.time())}.json"
        fname.write_text(json.dumps(record, indent=2, ensure_ascii=False))
        print(f"→ Record saved: {fname.relative_to(ROOT)}")


def _safe_can_create(auth_resolver, host: str) -> bool:
    """Whether the resolver COULD create an account on ``host``. Defaults to True
    on any error / missing method so an account wall is NEVER silently dropped when
    we're unsure — only a confident 'no' (creation off/not-allowed, no vault)
    triggers the auto-skip."""
    fn = getattr(auth_resolver, "can_create", None)
    if not callable(fn):
        return True
    try:
        return bool(fn(host))
    except Exception:  # noqa: BLE001
        return True


def _current_host(browser) -> str:
    """Best-effort host of the browser's current page (for the auth resolver).
    Guarded: a missing page / flaky url yields '' rather than raising."""
    from urllib.parse import urlsplit
    page = getattr(browser, "page", None)
    try:
        url = getattr(page, "url", "") or ""
    except Exception:
        return ""
    try:
        return (urlsplit(url).hostname or "").lower()
    except Exception:
        return ""


def _apply_always_ask(answers, always_ask_topics) -> None:
    """Force needs_human=True for any answer whose question hits a watched topic."""
    if not always_ask_topics:
        return
    for a in answers:
        text = (a.label or "").lower()
        if any(topic in text for topic in always_ask_topics):
            a.needs_human = True
