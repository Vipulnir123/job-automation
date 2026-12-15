"""Load the user's profile (structured YAML) + resume (free text)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Profile:
    data: dict[str, Any]
    resume_text: str

    @classmethod
    def load(cls) -> "Profile":
        prof_path = ROOT / "profile" / "profile.yaml"
        if not prof_path.exists():
            raise FileNotFoundError(
                "Missing profile/profile.yaml — copy profile/profile.example.yaml "
                "and fill in your details."
            )
        with prof_path.open() as f:
            data = yaml.safe_load(f) or {}

        resume_text = ""
        resume_path = ROOT / "profile" / "resume.md"
        if resume_path.exists():
            resume_text = resume_path.read_text(encoding="utf-8")

        return cls(data=data, resume_text=resume_text)

    # Convenience accessors ----------------------------------------------
    @property
    def email(self) -> str:
        return self.data.get("personal", {}).get("email", "")

    @property
    def full_name(self) -> str:
        return self.data.get("personal", {}).get("full_name", "")

    def to_prompt_block(self) -> str:
        """A compact, readable dump of the profile for the Claude prompt."""
        return yaml.safe_dump(self.data, sort_keys=False, allow_unicode=True)
