"""Read one-time passcodes / verification links from Gmail.

This is one of the "things AI can't do, so the code does it" steps: when a job
site emails a login code, this fetches it automatically so the browser step can
continue without you typing it in.

Setup (one time):
1. In Google Cloud Console, enable the Gmail API and create an OAuth client
   (type: Desktop app). Download the JSON as ./credentials.json.
2. First run opens a browser to authorize read-only access; the token is cached
   in ./token.json. Account used: GMAIL_ADDRESS from .env
   (hard rule: use your personal Gmail only, never a work account).

Only the gmail.readonly scope is requested — this tool can read, never send or
delete mail.
"""
from __future__ import annotations

import base64
import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
CREDENTIALS = ROOT / "credentials.json"
TOKEN = ROOT / "token.json"

# Common OTP shapes: 4–8 digit codes.
_CODE_RE = re.compile(r"\b(\d{4,8})\b")

# Keyword-aware extraction. We prefer a 4–8 digit run sitting next to an
# OTP keyword, then a standalone 6-digit token, over any earlier unrelated
# number (order ids, totals, phone numbers, etc.).
_KEYWORDS = r"(?:verification|passcode|verify|code|otp|pin)"
# keyword ... digits  (digits within a few chars AFTER the keyword)
_KW_AFTER = re.compile(_KEYWORDS + r".{0,6}?(?<!\d)(\d{4,8})(?!\d)", re.IGNORECASE)
# digits ... keyword  (digits within a few chars BEFORE the keyword)
_KW_BEFORE = re.compile(r"(?<!\d)(\d{4,8})(?!\d).{0,6}?" + _KEYWORDS, re.IGNORECASE)
# standalone 6-digit token (the most common OTP length)
_SIX_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def extract_code(text: str) -> str | None:
    """Pull the most plausible OTP out of free text.

    Preference order:
      (a) a 4–8 digit run adjacent to an OTP keyword (code/verification/verify/
          passcode/otp/pin), on either side within a few characters;
      (b) else a standalone 6-digit token;
      (c) else None.

    This deliberately does NOT just grab the first 4–8 digit run, so order
    numbers / totals / phone numbers don't get mistaken for the code.
    """
    if not text:
        return None
    m = _KW_AFTER.search(text)
    if m:
        return m.group(1)
    m = _KW_BEFORE.search(text)
    if m:
        return m.group(1)
    m = _SIX_RE.search(text)
    if m:
        return m.group(1)
    return None


def _service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if TOKEN.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CREDENTIALS.exists():
                raise FileNotFoundError(
                    "Missing credentials.json. Create an OAuth Desktop client in "
                    "Google Cloud Console (Gmail API enabled) and download it here."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS), SCOPES)
            creds = flow.run_local_server(port=0)
        TOKEN.write_text(creds.to_json())
    return build("gmail", "v1", credentials=creds)


def _message_text(service, msg_id: str) -> str:
    msg = service.users().messages().get(userId="me", id=msg_id, format="full").execute()
    payload = msg.get("payload", {})
    chunks: list[str] = []

    def walk(part):
        body = part.get("body", {})
        data = body.get("data")
        if data:
            chunks.append(base64.urlsafe_b64decode(data).decode("utf-8", "ignore"))
        for p in part.get("parts", []) or []:
            walk(p)

    walk(payload)
    # Include the snippet too — codes often appear there.
    chunks.append(msg.get("snippet", ""))
    return "\n".join(chunks)


def wait_for_code(
    sender_contains: str = "",
    subject_contains: str = "",
    since_epoch: float | None = None,
    timeout_s: int = 120,
    poll_s: int = 5,
) -> str:
    """Poll Gmail until a matching recent message arrives; return its OTP code.

    Call this right AFTER triggering the site to send a code, passing
    since_epoch=time.time() so you only match fresh mail.
    """
    service = _service()
    since = since_epoch or time.time()
    query_parts = ["newer_than:1d"]
    if sender_contains:
        query_parts.append(f"from:{sender_contains}")
    if subject_contains:
        query_parts.append(f'subject:"{subject_contains}"')
    query = " ".join(query_parts)

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        resp = (
            service.users().messages()
            .list(userId="me", q=query, maxResults=5)
            .execute()
        )
        for m in resp.get("messages", []):
            meta = (
                service.users().messages()
                .get(userId="me", id=m["id"], format="metadata",
                     metadataHeaders=["Date"])
                .execute()
            )
            internal = int(meta.get("internalDate", "0")) / 1000.0
            if internal < since - 10:          # too old, skip
                continue
            text = _message_text(service, m["id"])
            code = extract_code(text)
            if code:
                return code
        time.sleep(poll_s)

    raise TimeoutError(
        f"No verification code found in Gmail within {timeout_s}s "
        f"(query: {query}). You can type it manually instead."
    )
