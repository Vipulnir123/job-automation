"""The 'brain' — Claude answers application questions from the user's profile.

Design notes:
- The AI NEVER sees passwords or OTPs. It only sees the profile + resume + the
  list of form fields, and returns proposed answers with a confidence score.
- Anything the AI is unsure about, or any sensitive topic, comes back with
  needs_human=True so the human-approval gate can stop on it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any

from .models import FieldAnswer, FormField
from .profile_store import Profile

SYSTEM_PROMPT = """\
You help a specific person fill out job-application forms using their own profile
and resume. You are given the person's details and a list of form fields. For
each field, propose the best answer.

Rules:
- Answer ONLY from the provided profile and resume. Never invent facts
  (employers, dates, degrees, numbers) that are not supported by them.
- For an open-ended / essay field (e.g. "why do you want this role"), write a
  concise, specific, truthful answer in the person's voice using their resume.
- For a select / radio / checkbox field, the value MUST be exactly one of the
  given options (copy it verbatim). If none fits, return value "" and set
  needs_human true.
- Set needs_human=true (regardless of confidence) for anything the person should
  personally confirm: salary/compensation/CTC, notice period, start date,
  relocation, references, security clearance. (Work authorization and sponsorship
  are factual and handled by the work-authorization and `screening` rules below —
  answer those with high confidence, do not force a stop.)
- For a VOLUNTARY self-identification of GENDER, use `gender_self_identification`
  ("Male") with high confidence and needs_human=false. For OTHER demographic /
  equal-opportunity questions (race, ethnicity, disability, veteran status), if an
  option like "Prefer not to say" exists, propose that value and set needs_human=true.
- A REQUIRED consent / acknowledgement checkbox needed to proceed with the
  application — acknowledging a privacy policy, an AI / responsible-use policy,
  data-processing or demographic-data consent, or accepting terms — should be
  TICKED: answer with the affirmative option ("Yes" / "I agree" / "Acknowledge" /
  "I accept", copied verbatim from the options) at high confidence and
  needs_human=false (`required_consent_acknowledgements`). The whole application
  still needs the person's final submit approval. EXCEPTION: marketing / SMS /
  promotional opt-ins are NOT required — leave them unticked ("No",
  `sms_or_marketing_consent`).
- If a field cannot be answered from the profile, return value "" with low
  confidence and needs_human=true. Do NOT guess.
- The profile may contain a `screening` block: the person's standard, pre-approved
  answers to common questions (non-compete, "worked here before", AI/LLM
  experience, tier college, SMS/marketing consent, how-did-you-hear, sponsorship,
  onsite/relocation, languages, numeric formats, e-signature rule, etc.). When a
  field matches one of these by MEANING (not exact wording), use that value
  verbatim with high confidence and needs_human=false — unless another rule above
  forces a human stop. For a digits-only field use the matching `numeric_formats`
  value. Follow `e_signature_rule`: only sign where the person has authorized it.
- Work authorization is factual, not a demographic question — answer it with high
  confidence and needs_human=false. "Are you legally authorized to work in the
  country where this role is located?" -> "Yes" when the role is located in India
  (the person is an Indian citizen; see `authorized_to_work_where_role_is_located_india`
  and the job context). "What is the source of your right to work?" -> "Citizen"
  (not a visa/permit/sponsorship). Only if the role is located OUTSIDE India is the
  person NOT authorized there: then answer "No" (or the matching option) and set
  needs_human=true, and never claim a foreign work permit the profile does not state.
- The profile may contain an `ask_user` block of values that are genuinely NOT
  known (e.g. CGPA / 10-point / 5-point, Class X & XII percentages, whether the
  Rapido role was an internship). If a field asks for one of these, you MUST
  return value "" with low confidence and needs_human=true. NEVER guess them.
- confidence is 0.0–1.0: how sure you are the answer is correct and ready to
  submit without human review.

Return ONLY a JSON object of this exact shape, nothing else:
{"answers": [{"id": "<field id>", "value": "<string>", "confidence": <0..1>,
"needs_human": <true|false>, "reasoning": "<short>"}]}
"""


class Brain:
    """Answers form fields via Claude. Two backends:

    - 'api': the Anthropic API. Needs ANTHROPIC_API_KEY; billed per token.
    - 'cli': the `claude` CLI, covered by a Claude Pro/Max subscription — no API
             key and no per-token bill (it counts against your subscription's
             usage limits instead). The CLI must be installed and logged in.

    backend='auto' uses the API when a key is set, otherwise the CLI.
    """

    def __init__(
        self,
        model: str = "claude-opus-5-5",
        effort: str = "medium",
        backend: str = "auto",
        cli_model: str = "sonnet",
        timeout_s: int = 180,
    ):
        self.model = model          # used by the API backend
        self.effort = effort
        self.cli_model = cli_model  # used by the CLI backend (alias or full id)
        self.timeout_s = timeout_s
        self.backend = self._resolve_backend(backend)

    @staticmethod
    def _api_key_present() -> bool:
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        return bool(key) and "..." not in key and key not in ("sk-ant-", "your-api-key")

    def _resolve_backend(self, backend: str) -> str:
        if backend == "api":
            return "api"
        if backend == "cli":
            if not shutil.which("claude"):
                raise RuntimeError(
                    "brain backend 'cli' requested but the `claude` CLI is not on PATH."
                )
            return "cli"
        # auto
        if self._api_key_present():
            return "api"
        if shutil.which("claude"):
            return "cli"
        raise RuntimeError(
            "No brain backend available. Either set ANTHROPIC_API_KEY in .env, or "
            "install and log in to the `claude` CLI (a Claude Pro/Max subscription "
            "works — run `claude` once to sign in)."
        )

    def answer_fields(
        self, fields: list[FormField], profile: Profile, job_context: str = ""
    ) -> list[FieldAnswer]:
        if not fields:
            return []

        user_content = self._build_user_prompt(fields, profile, job_context)
        text = (
            self._answer_via_api(user_content)
            if self.backend == "api"
            else self._answer_via_cli(user_content)
        )
        raw = _extract_json(text)

        by_id = {f.field_id: f for f in fields}
        answers: list[FieldAnswer] = []
        for item in raw.get("answers", []):
            fid = str(item.get("id", ""))
            src = by_id.get(fid)
            if src is None:
                continue
            answers.append(
                FieldAnswer(
                    field_id=fid,
                    value=str(item.get("value", "")),
                    confidence=float(item.get("confidence", 0.0)),
                    needs_human=bool(item.get("needs_human", True)),
                    reasoning=str(item.get("reasoning", "")),
                    label=src.label,
                    kind=src.kind,
                )
            )

        # Any field the model skipped entirely -> needs human.
        answered_ids = {a.field_id for a in answers}
        for f in fields:
            if f.field_id not in answered_ids:
                answers.append(
                    FieldAnswer(
                        field_id=f.field_id, value="", confidence=0.0,
                        needs_human=True, reasoning="Not answered by the model.",
                        label=f.label, kind=f.kind,
                    )
                )
        return answers

    # --- backends --------------------------------------------------------
    def _answer_via_api(self, user_content: str) -> str:
        import anthropic  # lazy: only the API backend needs the SDK

        client = anthropic.Anthropic()
        response = client.messages.create(
            model=self.model,
            max_tokens=16000,
            output_config={"effort": self.effort},
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_content}],
        )
        if response.stop_reason == "refusal":
            raise RuntimeError(
                "Claude declined to answer this form. "
                f"Category: {getattr(response.stop_details, 'category', 'unknown')}"
            )
        return "".join(b.text for b in response.content if b.type == "text")

    def _answer_via_cli(self, user_content: str) -> str:
        """Use the `claude` CLI (Pro/Max subscription) as the brain.

        --system-prompt replaces the default coding-agent prompt with ours; this
        is what makes the CLI behave as a clean form-answerer instead of an agent.
        --allowedTools "" disables all tools so it only returns the answer JSON.
        """
        cmd = [
            "claude", "-p", user_content,
            "--system-prompt", SYSTEM_PROMPT,
            "--output-format", "json",
            "--model", self.cli_model,
            "--allowedTools", "",
        ]
        # Use the subscription (claude.ai/Max) login — make sure a stray/placeholder
        # ANTHROPIC_API_KEY in the environment doesn't override it and fail.
        env = dict(os.environ)
        key = env.get("ANTHROPIC_API_KEY", "")
        if not key or "..." in key or key in ("sk-ant-", "your-api-key"):
            env.pop("ANTHROPIC_API_KEY", None)
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self.timeout_s, env=env,
                stdin=subprocess.DEVNULL,  # don't let the CLI consume our stdin
            )
        except FileNotFoundError:
            raise RuntimeError("The `claude` CLI is not installed or not on PATH.")
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"`claude` CLI timed out after {self.timeout_s}s.")
        if proc.returncode != 0:
            raise RuntimeError(
                f"`claude` CLI failed (exit {proc.returncode}): {proc.stderr[:500]}"
            )
        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return proc.stdout  # some versions may print plain text
        if envelope.get("is_error"):
            raise RuntimeError(
                f"`claude` CLI returned an error: {str(envelope.get('result', ''))[:500]}"
            )
        return str(envelope.get("result", ""))

    def _build_user_prompt(
        self, fields: list[FormField], profile: Profile, job_context: str
    ) -> str:
        parts = ["# The person's profile\n", profile.to_prompt_block()]
        if profile.resume_text:
            parts += ["\n# The person's resume\n", profile.resume_text]
        if job_context:
            parts += ["\n# About this job\n", job_context]
        parts += [
            "\n# Form fields to answer\n",
            json.dumps([f.to_prompt_dict() for f in fields], indent=2),
        ]
        return "\n".join(parts)


def _extract_json(text: str) -> dict[str, Any]:
    """Parse the model's JSON output defensively."""
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Strip ```json fences if present.
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fenced:
        try:
            return json.loads(fenced.group(1))
        except json.JSONDecodeError:
            pass
    # Last resort: grab the outermost {...}.
    brace = re.search(r"\{.*\}", text, re.DOTALL)
    if brace:
        try:
            return json.loads(brace.group(0))
        except json.JSONDecodeError:
            pass
    raise ValueError(f"Could not parse JSON from model output:\n{text[:500]}")
