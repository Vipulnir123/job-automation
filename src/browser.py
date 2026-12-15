"""Playwright browser session — does the mechanical + sensitive steps.

The code (not the AI) types passwords and OTP codes here. Login cookies are
persisted to a storage-state file so you usually log in only once per site.
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent.parent

# Restores the .value of every input blanked by _redact_secret_inputs, reading
# the per-frame stash on that frame's window. Shared by redact (fail-closed undo)
# and restore so the two can never drift.
_RESTORE_SECRET_JS = """() => {
  const r = window.__jafSecretRestore || [];
  r.forEach((o) => { try { o.el.value = o.val; } catch (e) {} });
  delete window.__jafSecretRestore;
}"""

# Org-name substrings (case-insensitive) that mark a datacenter/VPN egress rather
# than a residential ISP. Job sites instant-block these, so we must not run behind
# one (e.g. Cloudflare WARP). Kept as a plain list so it is trivially unit-testable.
_DATACENTER_ORG_MARKERS = (
    "cloudflare", "warp", "amazon", "aws", "ec2", "google llc", "google cloud",
    "gcp", "microsoft", "azure", "digitalocean", "ovh", "hetzner", "linode",
    "vultr", "oracle cloud", "m247", "datacamp", "choopa", "leaseweb",
)


def classify_egress(org: str, warp: bool) -> bool:
    """Return True if the egress looks like a datacenter/VPN (NOT a residential ISP).

    Pure function — no network. True if `warp` is set, or if `org` contains any
    known datacenter/VPN marker (case-insensitive). Otherwise False.
    """
    if warp:
        return True
    low = (org or "").lower()
    return any(marker in low for marker in _DATACENTER_ORG_MARKERS)


def check_egress_residential(*, timeout: float = 6.0) -> tuple[bool, str]:
    """Best-effort egress check. Returns (is_datacenter, human_message).

    Fetches Cloudflare's trace (for warp=) and ipinfo.io (for org). Never hard-fails
    on a network error — an unreachable check returns (False, "egress check skipped: ...").
    """
    import json as _json
    import urllib.request as _urlreq

    warp = False
    org = ""
    try:
        with _urlreq.urlopen(
            "https://www.cloudflare.com/cdn-cgi/trace", timeout=timeout
        ) as resp:
            trace = resp.read().decode("utf-8", "replace")
        for line in trace.splitlines():
            if line.startswith("warp="):
                warp = line.split("=", 1)[1].strip().lower() not in ("off", "", "no")
    except Exception as exc:  # pragma: no cover - network path
        return (False, f"egress check skipped: {exc}")

    try:
        with _urlreq.urlopen("https://ipinfo.io/json", timeout=timeout) as resp:
            info = _json.loads(resp.read().decode("utf-8", "replace"))
        org = str(info.get("org", "") or "")
    except Exception as exc:  # pragma: no cover - network path
        # We still have the warp signal; classify on that alone.
        is_dc = classify_egress(org, warp)
        if is_dc:
            return (True, f"egress looks like a datacenter/VPN (warp={warp})")
        return (False, f"egress check partial (ipinfo unavailable: {exc}); warp={warp}")

    is_dc = classify_egress(org, warp)
    msg = f"egress org={org!r} warp={warp} -> {'datacenter/VPN' if is_dc else 'residential'}"
    return (is_dc, msg)


def guard_egress_or_raise() -> None:
    """Raise if the egress IP looks like a datacenter/VPN; else print a one-line OK."""
    is_dc, msg = check_egress_residential()
    if is_dc:
        raise RuntimeError(
            f"Egress IP looks like a datacenter/VPN ({msg}). "
            "Turn OFF Cloudflare WARP / any VPN and retry."
        )
    print(f"[egress] OK — {msg}")


class Browser:
    def __init__(self, settings: dict[str, Any]):
        self.cfg = settings
        self._pw = None
        self._browser = None
        self.context = None
        self.page = None

    def start(self) -> "Browser":
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        try:
            if self.cfg.get("attach_cdp", False):
                # Attach to a human-launched, already-running headful Chrome over
                # CDP (see scripts/start_chrome.sh). This removes navigator.webdriver
                # and lets Chrome outlive worker crashes. Guard the egress IP first:
                # a datacenter/VPN IP (e.g. WARP) gets us instant-blocked.
                guard_egress_or_raise()
                self._browser = self._pw.chromium.connect_over_cdp(
                    self.cfg.get("cdp_url", "http://127.0.0.1:9222")
                )
                # Reuse the already-open context — do NOT create a new one (that
                # would be a throwaway without the human's cookies/session).
                self.context = self._browser.contexts[0]
                self.page = (
                    self.context.pages[0] if self.context.pages
                    else self.context.new_page()
                )
                self.context.set_default_timeout(self.cfg.get("timeout_ms", 30000))
                return self
            headless = self.cfg.get("headless", False)
            slow_mo = self.cfg.get("slow_mo_ms", 0)
            # Anti-bot: job sites (Workday, LinkedIn, Indeed…) sit behind
            # challenges (e.g. Cloudflare Turnstile) that block throwaway headless
            # browsers. A real, PERSISTENT, headful Chrome profile with a normal
            # fingerprint gets through: the human solves any one-time "verify you
            # are human" / login in the visible window, and cookies persist in the
            # profile dir so later runs skip it.
            args = ["--disable-blink-features=AutomationControlled"]
            if self.cfg.get("persistent", True):
                profile_dir = ROOT / self.cfg.get("user_data_dir", ".auth/chrome-profile")
                profile_dir.mkdir(parents=True, exist_ok=True)
                self.context = self._pw.chromium.launch_persistent_context(
                    str(profile_dir),
                    headless=headless,
                    slow_mo=slow_mo,
                    args=args,
                    viewport={"width": 1366, "height": 900},
                    user_agent=self.cfg.get("user_agent") or None,
                )
                self.page = (
                    self.context.pages[0] if self.context.pages
                    else self.context.new_page()
                )
            else:
                self._browser = self._pw.chromium.launch(
                    headless=headless, slow_mo=slow_mo, args=args,
                )
                state_path = ROOT / self.cfg.get("storage_state", ".auth/state.json")
                context_kwargs: dict[str, Any] = {}
                if state_path.exists():
                    context_kwargs["storage_state"] = str(state_path)
                self.context = self._browser.new_context(**context_kwargs)
                self.page = self.context.new_page()
            self.context.set_default_timeout(self.cfg.get("timeout_ms", 30000))
        except Exception:
            # Launch/context creation failed after sync_playwright().start();
            # tear down whatever was partially initialized so _pw isn't leaked.
            self.close()
            raise
        return self

    def wait_past_bot_check(self, timeout_s: int = 120) -> bool:
        """If a Cloudflare/'verify you are human' interstitial is showing, wait
        for the human to solve it in the visible window. Returns True once the
        real page is through (or if there was no challenge)."""
        import time as _t

        deadline = _t.time() + timeout_s
        prompted = False
        while _t.time() < deadline:
            title = (self.page.title() or "").lower()
            body = ""
            try:
                body = self.page.inner_text("body")[:600].lower()
            except Exception:
                pass
            challenged = (
                "just a moment" in title
                or "security check" in body
                or "verify you are human" in body
            )
            if not challenged:
                return True
            if not prompted:
                print(
                    "\n⚠  The site is showing a 'verify you are human' check.\n"
                    "   Please click the checkbox in the browser window. "
                    "Waiting for you…"
                )
                prompted = True
            self.page.wait_for_timeout(2000)
        return False

    def save_state(self) -> None:
        state_path = ROOT / self.cfg.get("storage_state", ".auth/state.json")
        state_path.parent.mkdir(parents=True, exist_ok=True)
        self.context.storage_state(path=str(state_path))

    def goto(self, url: str) -> None:
        self.page.goto(url, wait_until="domcontentloaded")
        # Handle a Cloudflare / "verify you are human" interstitial right away,
        # before any adapter tries to click or read the page.
        self.wait_past_bot_check(timeout_s=self.cfg.get("bot_check_timeout_s", 120))

    # --- sensitive input, done by code -----------------------------------
    def type_secret(self, selector: str, value: str) -> None:
        """Type a password/secret. Never logged, never sent to the AI."""
        el = self.page.locator(selector).first
        el.wait_for(state="visible")
        try:
            el.fill(value)
        except Exception as exc:
            # NEVER let `value` reach an error message / traceback / log. Re-raise
            # a scrubbed error that names only the selector, not the secret.
            raise RuntimeError(
                f"type_secret failed for selector {selector!r} "
                f"({type(exc).__name__})"
            ) from None

    # --- secret redaction for screenshots --------------------------------
    def _redact_secret_inputs(self) -> int:
        """Blank the .value of every secret-ish input in EVERY frame of the page
        and stash the originals (per-frame, on that frame's
        window.__jafSecretRestore) for _restore_secret_inputs().

        Uses the SAME predicate as extract_fields (imported from form_filler), and
        does NOT trust native type=password masking — a show-password toggle can
        flip a secret field to type=text, so we blank by predicate, not by type.

        A secret can also live inside a child frame/iframe, whose document is NOT
        reachable from the main frame's `document`. So we run the blanking in each
        frame (page.frames includes the main frame). Fail-closed: if any frame's
        redaction raises, we first restore the frames we already blanked (so the
        live form is left intact) and then re-raise, so the caller takes NO shot
        rather than risk a plaintext secret in the capture.
        """
        from .form_filler import _SECRET_PREDICATE_JS  # lazy: shared predicate

        blank_js = (
            "() => {" + _SECRET_PREDICATE_JS + """
  window.__jafSecretRestore = [];
  document.querySelectorAll('input, textarea').forEach((el) => {
    if (isSecretInput(el)) {
      window.__jafSecretRestore.push({el: el, val: el.value});
      el.value = '';
    }
  });
  return (window.__jafSecretRestore || []).length;
}"""
        )

        total = 0
        done: list[Any] = []
        try:
            for frame in self.page.frames:
                total += frame.evaluate(blank_js)
                done.append(frame)
        except Exception:
            # Undo whatever we already blanked so the user's typed creds survive,
            # then re-raise: a partial blank must not leave the live form wiped,
            # and the caller must still take no screenshot.
            for frame in done:
                try:
                    frame.evaluate(_RESTORE_SECRET_JS)
                except Exception:
                    pass
            raise
        return total

    def _restore_secret_inputs(self) -> None:
        for frame in self.page.frames:
            try:
                frame.evaluate(_RESTORE_SECRET_JS)
            except Exception:
                pass

    def submit_otp(
        self,
        otp_selector: str,
        *,
        sender_contains: str = "",
        subject_contains: str = "",
        auto_from_gmail: bool = True,
    ) -> None:
        """Fetch OTP from Gmail (or ask you) and type it in."""
        code = ""
        started = time.time()
        if auto_from_gmail:
            try:
                from . import gmail_otp

                code = gmail_otp.wait_for_code(
                    sender_contains=sender_contains,
                    subject_contains=subject_contains,
                    since_epoch=started,
                )
            except Exception as exc:  # fall back to manual entry
                print(f"[otp] Gmail auto-read failed ({exc}).")
        if not code:
            code = input("Enter the verification code from your email/SMS: ").strip()
        self.page.locator(otp_selector).first.fill(code)

    def screenshot(self, path: str) -> None:
        p = ROOT / path
        p.parent.mkdir(parents=True, exist_ok=True)
        # SECRET HYGIENE: blank every secret-ish input's value BEFORE capture, then
        # restore it in finally. If redaction itself fails we let it raise (and take
        # NO shot) rather than risk a screenshot with a visible password — callers
        # treat a screenshot failure as "no shot".
        self._redact_secret_inputs()
        try:
            # Short timeout + disabled animations: some pages (e.g. Lever) never
            # settle web-font loading, and the default 30s screenshot wait would
            # otherwise stall — or kill — the whole job. A screenshot is
            # best-effort; callers treat a failure as "no shot".
            try:
                self.page.screenshot(path=str(p), timeout=4000, animations="disabled")
            except Exception:
                # Playwright's screenshot stabilization waits for web fonts; some
                # pages (Workday) never report fonts "ready", so that wait times out.
                # Fall back to a raw CDP capture, which snapshots immediately with no
                # font/animation wait. Secrets are already blanked above.
                self._cdp_screenshot(p)
        finally:
            try:
                self._restore_secret_inputs()
            except Exception:
                pass

    def _cdp_screenshot(self, p) -> None:
        """Capture via CDP Page.captureScreenshot (no font/animation stabilization)."""
        import base64

        client = self.page.context.new_cdp_session(self.page)
        try:
            result = client.send("Page.captureScreenshot", {"format": "png"})
        finally:
            try:
                client.detach()
            except Exception:
                pass
        p.write_bytes(base64.b64decode(result["data"]))

    def close(self) -> None:
        try:
            if self.cfg.get("attach_cdp", False):
                # Attach mode: the human's Chrome must OUTLIVE us. Closing the
                # context/browser would kill their window / log them out. Only
                # detach our Playwright driver.
                if self._pw:
                    self._pw.stop()
                return
            if self.context:
                self.context.close()
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass


@contextmanager
def session(settings: dict[str, Any]) -> Iterator[Browser]:
    b = Browser(settings).start()
    try:
        yield b
    finally:
        b.close()
