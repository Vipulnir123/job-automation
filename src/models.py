"""Shared data structures used across the engine."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

FieldKind = Literal[
    "text", "email", "tel", "textarea", "select", "radio", "checkbox", "file", "date"
]


@dataclass
class FormField:
    """One answerable field detected on an application form."""

    field_id: str                      # stable id we assign, e.g. "f3"
    label: str                         # the visible question/label text
    kind: FieldKind
    selector: str                      # Playwright selector to act on it
    required: bool = False
    options: list[str] = field(default_factory=list)   # for select/radio/checkbox
    current_value: str = ""
    placeholder: str = ""

    def to_prompt_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.field_id,
            "label": self.label,
            "kind": self.kind,
            "required": self.required,
        }
        if self.options:
            d["options"] = self.options
        if self.placeholder:
            d["placeholder"] = self.placeholder
        return d


@dataclass
class FieldAnswer:
    """Claude's proposed answer for one field."""

    field_id: str
    value: str                 # the text to type, option to pick, or "" to skip
    confidence: float          # 0.0 – 1.0
    needs_human: bool          # True => must be reviewed before submit
    reasoning: str = ""        # short why, shown in the review table

    # Filled in later by the engine:
    label: str = ""
    kind: str = ""
    edited_by_human: bool = False
