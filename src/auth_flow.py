"""AuthResolver — the deterministic, code-only auth orchestrator (Stage 4b).

At a ``login`` / ``account`` wall the applicator hands control here instead of
immediately parking for the human. :meth:`AuthResolver.resolve` runs a bounded,
monotonic sequence (S1-S8 of the design) and returns ONE of:

    'recovered' — logged in (re-probe the page and continue the application)
    'captcha'   — a CAPTCHA / SSO page: hand to the human (reason 'captcha')
    '2fa'       — an OTP is needed and we couldn't complete it: hand to the human
    'stuck'     — park for the human with the original wall reason

INVARIANTS (never bend):
  * The Brain/LLM is NEVER called here — this layer is fully deterministic.
  * The AI never sees/types/generates a password; only ``LoginFiller`` (code) types
    it, via ``browser.type_secret``. This module handles only a one-way fingerprint.
  * SUCCESS is confirmed with a NON-NAVIGATING probe (never ``adapter.logged_in()``,
    which navigates on some sites) — red-team #3.
  * Every login attempt is recorded in the persisted ledger BY FINGERPRINT before
    it can fill the form, under the per-account caps — red-team #4.

Phase 4 adds the forgot-password RESET branch (``_handle_reset``), keyed off the
UNAMBIGUOUS WRONG_PASSWORD_CONFIRMED outcome ALONE — never the ambiguous /
transient BAD_CREDENTIALS bucket, which still parks (locked decision #3). The
reset is FULLY AUTOMATIC (no phone tap): the compensating technical guards carry
the whole safety load — resettable cred, an open vault to write-ahead into, the
login email tied to our readable mailbox, a once-per-site cap, and an ATOMIC
account claim before anything is typed so a crash/requeue can never fire a second
reset. NO_ACCOUNT / SSO_ONLY / STILL_ON_LOGIN / UNKNOWN all still park ('stuck');
account-create arrives in Phase 5.
"""
from __future__ import annotations

import time
from typing import Any, Optional

from . import vault as _vaultmod
from . import wall_detector
from .auth_guard import KillSwitchActive, account_key, cred_fpr
from .credentials import (
    Credential, candidate_keys, registrable_domain, site_key_for,
)

# Return values (the ONLY strings resolve() may emit).
RECOVERED = "recovered"
CAPTCHA = "captcha"
TWO_FA = "2fa"
STUCK = "stuck"


class AuthResolver:
    def __init__(self, secrets: Any, store: Any, vault: Any, email_assist: Any,
                 guard: Any, settings: Any, *,
                 filler_factory=None, probe_factory=None, clock=None):
        self.secrets = secrets
        self.store = store
        self.vault = vault
        self.email_assist = email_assist
        self.guard = guard
        self.settings = settings
        self._filler_factory = filler_factory
        self._probe_factory = probe_factory
        self._clock = clock or time.time

    # -- seams (overridable for tests) ---------------------------------------
    def _filler(self, browser):
        if self._filler_factory is not None:
            return self._filler_factory(browser)
        from .login_form import LoginFiller  # lazy: no playwright for unit tests
        return LoginFiller(browser)

    def _probe(self, browser):
        if self._probe_factory is not None:
            return self._probe_factory(browser)
        from .login_form import PlaywrightProbe  # lazy
        return PlaywrightProbe(browser.page)

    def _auth_cfg(self) -> dict[str, Any]:
        cfg = getattr(self.settings, "auth", None)
        return cfg if isinstance(cfg, dict) else {}

    # -- guards --------------------------------------------------------------
    def _host_allowed(self, adapter, host: str) -> bool:
        """A site is auto-login-eligible if it is a KNOWN adapter (has an
        env_prefix) OR its host matches the configured allowlist."""
        if getattr(adapter, "env_prefix", ""):
            return True
        hosts = self._auth_cfg().get("auto_login_hosts") or []
        h = (host or "").lower()
        return any(str(x).lower() in h for x in hosts if x)

    def _resolve_credential(self, adapter, host: str):
        """Per-site credential for any candidate key beats the global pair; the
        global EMAIL_for_ALL / PASSWORD_for_ALL is the last resort."""
        resolve = getattr(self.secrets, "resolve", None)
        if not callable(resolve):
            return None
        keys = candidate_keys(host, adapter) or [""]
        for key in keys:
            try:
                cred = resolve(key, allow_global=False)
            except TypeError:
                cred = resolve(key)
            if cred is not None:
                return cred
        try:
            return resolve(keys[0], allow_global=True)
        except TypeError:
            return None

    # -- orchestration -------------------------------------------------------
    def resolve(self, browser, gate, adapter, reason: str, host: str, *,
                since_epoch: float, now: Optional[float] = None) -> str:
        now = now if now is not None else self._clock()

        # S1 — guards: kill-switch off, and this host is auto-login-eligible.
        try:
            self.guard.ensure_live()
        except KillSwitchActive:
            return STUCK
        if not self._host_allowed(adapter, host):
            return STUCK

        # S2 — resolve credentials (per-site, then global). None -> park.
        cred = self._resolve_credential(adapter, host)
        if cred is None or not getattr(cred, "email", "") or not getattr(cred, "password", ""):
            return STUCK

        # S3 — ledger/cap check (under the per-account login cap, not locked out).
        acct = account_key(cred.email, host)
        if not self.guard.may_attempt_login(acct, now=now):
            return STUCK

        # S4 — pre-type re-check: never type into a CAPTCHA/SSO page.
        probe = self._probe(browser)
        pre = wall_detector.classify(probe)
        if pre.reason == wall_detector.CAPTCHA:
            return CAPTCHA
        from .login_form import classify_login_form, SSO_ONLY  # lazy
        if classify_login_form(probe).kind == SSO_ONLY:
            return CAPTCHA

        # S5 — rate-limit, record the attempt by fingerprint, then try login.
        if not self.guard.rate_limit(host, now=now):
            return STUCK
        self.guard.record_login(acct, cred_fpr(cred.password), outcome="attempt", now=now)
        filler = self._filler(browser)
        result = filler.login(cred)

        # S6 — classify the outcome (deterministic strings from login_form).
        from .login_form import (  # lazy
            SUCCESS, OTP_REQUIRED, WRONG_PASSWORD_CONFIRMED, NO_ACCOUNT,
            CAPTCHA as LF_CAPTCHA,
        )
        outcome = result.outcome
        if outcome == SUCCESS:
            return self._confirm_success(browser, adapter)
        if outcome == OTP_REQUIRED:
            return self._handle_otp(browser, filler, adapter, since_epoch)
        if outcome == LF_CAPTCHA:
            return CAPTCHA
        # S9 — forgot-password RESET, keyed off the UNAMBIGUOUS wrong-password
        # outcome ALONE (locked decision #3). The ambiguous/transient
        # BAD_CREDENTIALS bucket — and SSO_ONLY / STILL_ON_LOGIN / UNKNOWN — still
        # park to the human and NEVER drive a reset.
        if outcome == WRONG_PASSWORD_CONFIRMED:
            # Master kill-switch for the destructive forgot-password machinery
            # (settings `auth.allow_password_reset`). Fail CLOSED: an operator who
            # disables it must get a human park, never a live reset. Gated HERE at
            # the direct S9 branch so the create->reset pivot (governed by
            # `allow_account_creation` in _handle_create) stays intact.
            if not self._auth_cfg().get("allow_password_reset", False):
                return STUCK
            return self._handle_reset(
                browser, adapter, cred, acct, host,
                since_epoch=since_epoch, now=now,
            )
        # S10 — account CREATE, keyed off the UNAMBIGUOUS no-account outcome ALONE
        # (locked decisions #2/#3). NO_ACCOUNT is the only explicit signal that may
        # drive a create; the ambiguous BAD_CREDENTIALS bucket never does.
        if outcome == NO_ACCOUNT:
            return self._handle_create(
                browser, adapter, cred, acct, host,
                since_epoch=since_epoch, now=now,
            )
        return STUCK

    # -- OTP continuation ----------------------------------------------------
    def _handle_otp(self, browser, filler, adapter, since_epoch: float) -> str:
        code = None
        if self.email_assist is not None:
            try:
                code = self.email_assist.fetch_code(since_epoch=since_epoch)
            except Exception:  # noqa: BLE001 — a broken read must not raise into us
                code = None
        if not code:
            return TWO_FA
        result = filler.submit_otp(code)
        from .login_form import SUCCESS, CAPTCHA as LF_CAPTCHA  # lazy
        if result.outcome == SUCCESS:
            return self._confirm_success(browser, adapter)
        if result.outcome == LF_CAPTCHA:
            return CAPTCHA
        return TWO_FA

    # -- S9: forgot-password RESET (full-auto, no phone tap) -----------------
    def _can_persist_reset(self) -> bool:
        """True only when there is an OPEN vault to write-ahead the new password
        into. No vault -> reset degrades to a human park (NEVER a plaintext
        side-store) — red-team #5 / locked decision #4."""
        fn = getattr(self.secrets, "can_persist_reset", None)
        if not callable(fn):
            return False
        try:
            return bool(fn())
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _norm_mailbox(addr: str) -> str:
        """Normalize an email for mailbox comparison: lower-cased, with the
        ``+tag`` sub-address dropped and (for Gmail) dots removed from the local
        part, since those all deliver to the same inbox."""
        a = (addr or "").strip().lower()
        if "@" not in a:
            return a
        local, _, domain = a.partition("@")
        local = local.split("+", 1)[0]
        if domain in ("gmail.com", "googlemail.com"):
            local = local.replace(".", "")
        return f"{local}@{domain}"

    def _mailbox_readable(self, email: str) -> bool:
        """True iff the login email delivers to the Gmail mailbox we can READ.

        A reset emails the link to the login address; if that address is not the
        inbox we poll, we could never fetch the link AND we'd have changed the
        password on an account we can't get back into — so we must park instead.
        """
        mailbox = self._norm_mailbox(getattr(self.secrets, "gmail_address", "") or "")
        if not mailbox:
            return False
        return self._norm_mailbox(email) == mailbox

    def _generate_password(self) -> str:
        """Generate a strong password with CODE (never the AI). Prefer the vault's
        own generator when present (lets tests control it), else the vault module."""
        gen = getattr(self.vault, "generate_password", None)
        if callable(gen):
            return gen()
        return _vaultmod.generate_password()

    def _handle_reset(self, browser, adapter, cred, acct: str, host: str, *,
                      since_epoch: float, now: float, skip_claim: bool = False) -> str:
        """Drive a one-shot forgot-password reset, fully automatically.

        Ordering (red-team #1/#4 — atomic claim, then write-ahead, THEN type):
          1. guards: resettable cred, an open vault, the login email ties to our
             readable mailbox, and the reset cap (once/site, not locked out);
          2. ATOMICALLY claim the account for reset (mirrors claim_email) FIRST —
             a lost claim means a peer already owns the single reset, so we park.
             Claiming before the vault write guarantees there is NEVER a second
             reset AND that only the winner ever writes this site's vault entry
             (no losing-peer clobber, red-team #1); record the reset in the ledger;
          3. generate a NEW password with code and WRITE-AHEAD persist it to the
             vault as ``verified=False`` BEFORE anything is typed, so a crash can
             never lose it;
          4. drive the forgot-password request form;
          5. fetch the single-use reset link from Gmail (strict domain match); no
             link -> park with the new password safely in the vault (unverified);
          6. open the link, set the new password on the reset page, then RE-LOGIN
             with the new (code-held) password to CONFIRM;
          7. on confirmed success, promote the vault entry to verified and report
             'recovered'; anything else parks.
        """
        # (1) guards -----------------------------------------------------------
        if not getattr(cred, "resettable", False):
            return STUCK
        if not self._can_persist_reset():
            return STUCK
        if not self._mailbox_readable(getattr(cred, "email", "")):
            return STUCK
        if not self.guard.may_reset(acct, now=now):
            return STUCK

        email = cred.email
        # A reset writes a PER-SITE password (decoupled from a shared global pair),
        # keyed by the site's own key — never the shared credential's key.
        key = site_key_for(host, adapter)
        site_domain = registrable_domain(host)
        if not site_domain:
            return STUCK

        # (2) ATOMICally claim the account for reset BEFORE any mutation. A lost
        # claim means a peer already owns the single reset -> park. Claiming FIRST
        # (before the vault write) also guarantees only the claim winner ever
        # writes this site's vault entry, so a losing peer can never clobber the
        # winner's new password (red-team #1 last-writer-wins). This is the hard
        # guarantee that there is NEVER a second reset.
        #
        # ``skip_claim`` is set ONLY when a create flow pivots here after it ALREADY
        # won this same account's single claim (ALREADY_EXISTS): the one claim
        # covers the whole create->reset chain, so we must not re-claim (which would
        # always lose to our own earlier claim and wrongly park).
        if not skip_claim and not self.store.claim_account(acct, now=now):
            return STUCK
        self.guard.record_reset(acct, outcome="attempt", now=now)

        # (3) WRITE-AHEAD the new password to the vault as verified=False BEFORE it
        # is typed on the site, so a crash mid-reset can never lose it.
        newpw = self._generate_password()
        try:
            self.secrets.store_reset_password(key, email, newpw, source="reset")
        except Exception:  # noqa: BLE001 — can't persist safely -> park
            return STUCK

        # (4) drive the forgot-password request.
        filler = self._filler(browser)
        try:
            filler.request_password_reset(email)
        except Exception:  # noqa: BLE001
            return STUCK

        # (5) fetch the single-use reset link (strict same-domain). None -> park;
        # the new password is already safely in the vault (unverified).
        link = None
        if self.email_assist is not None:
            try:
                link = self.email_assist.fetch_claimable_reset_link(
                    since_epoch=since_epoch, site_domain=site_domain)
            except Exception:  # noqa: BLE001
                link = None
        if not link:
            return STUCK

        # (6) open the link, set the new password, then re-login to CONFIRM.
        try:
            browser.goto(link)
            filler.set_new_password(newpw)
        except Exception:  # noqa: BLE001
            return STUCK
        new_cred = Credential(
            email=email, password=newpw, site_key=key, source="reset",
            shared=False, resettable=False,
        )
        try:
            relogin = filler.login(new_cred)
        except Exception:  # noqa: BLE001
            return STUCK

        from .login_form import SUCCESS  # lazy
        if relogin.outcome == SUCCESS and self._confirm_success(browser, adapter) == RECOVERED:
            # (7) promote the write-ahead entry to verified: it is now known-good.
            mark = getattr(self.vault, "mark_verified", None)
            if callable(mark):
                try:
                    mark(key)
                except Exception:  # noqa: BLE001
                    pass
            return RECOVERED
        return STUCK

    # -- S10: account CREATE (full-auto, no phone tap) -----------------------
    def _host_in_create_allowlist(self, host: str) -> bool:
        """True iff ``host`` matches the per-site ``create_allowlist`` (substring).

        This is the real gate for WHICH sites account-create may fire on (locked
        decision #2). An EMPTY allowlist -> creation off on every site."""
        hosts = self._auth_cfg().get("create_allowlist") or []
        h = (host or "").lower()
        return any(str(x).lower() in h for x in hosts if x)

    def can_create(self, host: str) -> bool:
        """True if account creation COULD fire on ``host`` — the master switch is on,
        the host is in the per-site ``create_allowlist``, AND there is an open vault
        to persist the created credential into.

        The caller uses this to AUTO-SKIP an account wall that can never be cleared
        (creation off/not-allowed, or no vault) instead of parking a human who also
        cannot usefully act. It mirrors guards (1)-(3) of ``_handle_create``; the
        secondary guards there (readable mailbox, per-account cap) still apply when
        creation actually fires."""
        cfg = self._auth_cfg()
        return (bool(cfg.get("allow_account_creation", False))
                and self._host_in_create_allowlist(host)
                and self._can_persist_reset())

    def _signup_profile(self) -> dict[str, Any]:
        """Best-effort, non-secret profile (name/phone) for a signup form. Never a
        password. Sourced from an optional ``secrets.signup_profile`` mapping; {}
        when absent, in which case ``create_account`` just skips profile fields."""
        prof = getattr(self.secrets, "signup_profile", None)
        return dict(prof) if isinstance(prof, dict) else {}

    def _rollback_vault(self, key: str) -> None:
        """Remove a write-ahead vault entry (ALREADY_EXISTS rollback), best-effort."""
        remove = getattr(self.vault, "remove", None)
        if not callable(remove):
            return
        try:
            remove(key)
            save = getattr(self.vault, "save", None)
            if callable(save):
                save()
        except Exception:  # noqa: BLE001
            pass

    def _handle_create(self, browser, adapter, cred, acct: str, host: str, *,
                       since_epoch: float, now: float) -> str:
        """Drive a one-shot account creation, fully automatically.

        Ordering mirrors reset (red-team #1/#4 — guards, ATOMIC claim, write-ahead,
        THEN type), with these create-specific rules:
          1. guards: the master create switch, the per-site ``create_allowlist``,
             an open vault to write-ahead into, and the once/account create cap;
          2. the signup email is FORCED to our readable Gmail mailbox
             (``secrets.gmail_address``) so the verification/reset mail always
             lands where we can read it (locked decision #1/#2);
          3. ATOMICALLY claim the account BEFORE any mutation (one claim covers the
             whole create — and a create->reset pivot) so a crash/requeue/peer can
             never fire a second create; record the create in the ledger;
          4. generate a NEW password with code and WRITE-AHEAD persist it as
             ``source='created', verified=False`` BEFORE anything is typed;
          5. drive the signup form (email + pw + profile) and auto-tick a REQUIRED
             Terms/Privacy consent box (logged); optional/marketing boxes untouched;
          6. classify the post-signup page (``account_detect``) and route:
               ALREADY_EXISTS -> roll back the write-ahead entry, pivot to the S9
                                 reset branch (reusing the SAME claim, skip_claim);
               EMAIL_VERIFY   -> auto-open the claimed verification link, re-login
                                 to confirm, then promote the vault entry to verified;
               LOGGED_IN      -> promote to verified, report 'recovered';
               else           -> park (the write-ahead password stays unverified).
        """
        # (1) guards -----------------------------------------------------------
        if not self._auth_cfg().get("allow_account_creation", False):
            return STUCK
        if not self._host_in_create_allowlist(host):
            return STUCK
        if not self._can_persist_reset():
            return STUCK

        # (2) FORCE the signup email to our readable mailbox.
        create_email = self._norm_src(getattr(self.secrets, "gmail_address", ""))
        if not create_email:
            return STUCK
        create_acct = account_key(create_email, host)

        if not self.guard.may_create(create_acct, now=now):
            return STUCK

        key = site_key_for(host, adapter)
        site_domain = registrable_domain(host)
        if not site_domain:
            return STUCK

        # (3) ATOMIC claim BEFORE any mutation (one claim covers create + any pivot).
        if not self.store.claim_account(create_acct, now=now):
            return STUCK
        self.guard.record_create(create_acct, outcome="attempt", now=now)

        # (4) WRITE-AHEAD the new password as verified=False BEFORE it is typed.
        newpw = self._generate_password()
        try:
            self.secrets.store_reset_password(key, create_email, newpw, source="created")
        except Exception:  # noqa: BLE001 — can't persist safely -> park
            return STUCK

        # (5) drive the signup form + auto-tick required consent (logged).
        filler = self._filler(browser)
        create_cred = Credential(
            email=create_email, password=newpw, site_key=key, source="created",
            shared=False, resettable=False,
        )
        try:
            filler.create_account(create_cred, profile=self._signup_profile())
        except Exception:  # noqa: BLE001
            return STUCK

        # (6) classify the post-signup page and route.
        from . import account_detect  # lazy
        probe = self._probe(browser)
        result = account_detect.classify_result(probe)

        if result == account_detect.ALREADY_EXISTS:
            # The email is already registered: roll back the write-ahead entry and
            # pivot to the reset branch on the SAME (already-claimed) account. The
            # reset email goes to our readable mailbox (create_email == gmail).
            self._rollback_vault(key)
            pivot_cred = Credential(
                email=create_email, password=getattr(cred, "password", "") or "x",
                site_key=key, source="created", shared=False, resettable=True,
            )
            return self._handle_reset(
                browser, adapter, pivot_cred, create_acct, host,
                since_epoch=since_epoch, now=now, skip_claim=True,
            )

        if result == account_detect.EMAIL_VERIFY:
            # Auto-open the claimed single-use verification link in this browser,
            # then re-login to CONFIRM before promoting the vault entry.
            link = None
            if self.email_assist is not None:
                try:
                    # Pass the site's own registrable domain so the verification
                    # link is found/host-matched even when the site's sender is not
                    # pre-listed in verify_senders — mirrors the reset path, so
                    # create-then-verify works on EVERY allowlisted site (decision
                    # #2), not only those whose sender is in verify_senders.
                    link = self.email_assist.fetch_claimable_link(
                        since_epoch=since_epoch, site_domain=site_domain)
                except Exception:  # noqa: BLE001
                    link = None
            if not link:
                return STUCK
            try:
                browser.goto(link)
            except Exception:  # noqa: BLE001
                return STUCK
            return self._confirm_created_login(browser, adapter, create_cred, key)

        if result == account_detect.LOGGED_IN:
            # Signup logged us straight in: promote and recover.
            self._mark_verified(key)
            return RECOVERED

        # CAPTCHA / TWO_FA / CONSENT / RATE_LIMITED / UNKNOWN -> park (the
        # write-ahead password stays unverified so a retry never reuses it blindly).
        return STUCK

    def _confirm_created_login(self, browser, adapter, create_cred, key: str) -> str:
        """Re-login with the created (code-held) password to CONFIRM, then promote
        the vault entry to verified. Anything short of a confirmed success parks."""
        filler = self._filler(browser)
        try:
            relogin = filler.login(create_cred)
        except Exception:  # noqa: BLE001
            return STUCK
        from .login_form import SUCCESS  # lazy
        if relogin.outcome == SUCCESS and self._confirm_success(browser, adapter) == RECOVERED:
            self._mark_verified(key)
            return RECOVERED
        return STUCK

    def _mark_verified(self, key: str) -> None:
        """Promote a write-ahead vault entry to verified (best-effort)."""
        mark = getattr(self.vault, "mark_verified", None)
        if callable(mark):
            try:
                mark(key)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _norm_src(addr: str) -> str:
        return (addr or "").strip()

    # -- conservative, NON-NAVIGATING success confirmation -------------------
    def _confirm_success(self, browser, adapter) -> str:
        """Re-probe with a pure (non-navigating) check: the page must not be a
        login/account/captcha/2fa page. If the adapter exposes a non-navigating
        logged-in probe, honor an explicit False. Never calls adapter.logged_in()."""
        probe = self._probe(browser)
        post = wall_detector.classify(probe)
        if post.reason == wall_detector.CAPTCHA:
            return CAPTCHA
        if post.reason == wall_detector.TWO_FA:
            return TWO_FA
        if post.reason in (wall_detector.LOGIN, wall_detector.ACCOUNT):
            return STUCK
        signal = self._adapter_signal(adapter, browser)
        if signal is False:
            return STUCK
        return RECOVERED

    @staticmethod
    def _adapter_signal(adapter, browser):
        """An OPTIONAL, non-navigating per-adapter logged-in signal. Returns True /
        False / None (no signal). Never the navigating ``logged_in()``."""
        probe = getattr(adapter, "auth_logged_in_probe", None)
        if not callable(probe):
            return None
        try:
            return probe(browser)
        except Exception:  # noqa: BLE001
            return None
