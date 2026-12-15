"""Human-in-the-loop review gate.

Before anything is submitted, this shows you every answer Claude proposes,
highlights the ones that need your attention, lets you edit any of them, and
requires an explicit tick to submit. Nothing is sent until you approve.
"""
from __future__ import annotations

from dataclasses import dataclass

from .models import FieldAnswer

try:
    from rich.console import Console
    from rich.table import Table
    _RICH = True
    _console = Console()
except Exception:                       # rich optional
    _RICH = False
    _console = None


@dataclass
class ReviewResult:
    approved: bool
    answers: list[FieldAnswer]


def _flag(ans: FieldAnswer, threshold: float) -> str:
    if ans.needs_human:
        return "REVIEW"
    if ans.confidence < threshold:
        return "LOW"
    return "ok"


def review(answers: list[FieldAnswer], *, threshold: float = 0.75) -> ReviewResult:
    """Interactive CLI review. Returns the (possibly edited) answers + approval."""
    print("\n" + "=" * 70)
    print("  APPLICATION REVIEW — nothing is submitted until you approve")
    print("=" * 70)

    _render(answers, threshold)

    needs = [a for a in answers if _flag(a, threshold) != "ok"]
    if needs:
        print(f"\n{len(needs)} field(s) need your attention (marked REVIEW/LOW).")

    while True:
        print(
            "\nActions:  [e <id>] edit a field   [c <id>] confirm a field   "
            "[v] view again   [a] approve & submit   [q] cancel"
        )
        choice = input("> ").strip()
        if not choice:
            continue
        cmd, _, arg = choice.partition(" ")
        cmd = cmd.lower()

        if cmd == "q":
            return ReviewResult(approved=False, answers=answers)
        if cmd == "v":
            _render(answers, threshold)
        elif cmd == "e":
            _edit(answers, arg.strip())
        elif cmd == "c":
            _confirm(answers, arg.strip())
        elif cmd == "a":
            # Any field that needs human sign-off and has NOT been edited or
            # confirmed blocks submission — whether its value is blank or not.
            blocking = [
                a for a in answers if a.needs_human and not a.edited_by_human
            ]
            if blocking:
                ids = ", ".join(a.field_id for a in blocking)
                print(
                    f"Cannot submit: {len(blocking)} field(s) still need your "
                    f"confirmation ({ids}). Edit them (e <id>) or confirm the "
                    "proposed value (c <id>) first, or cancel (q)."
                )
                continue
            confirm = input(
                f"Submit application with these {len(answers)} answers? (yes/no) "
            ).strip().lower()
            if confirm in ("y", "yes"):
                return ReviewResult(approved=True, answers=answers)
        else:
            print("Unknown action.")


def _is_blank(v: str) -> bool:
    return not v or not v.strip()


def _edit(answers: list[FieldAnswer], fid: str) -> None:
    target = next((a for a in answers if a.field_id == fid), None)
    if target is None:
        print(f"No field with id '{fid}'.")
        return
    print(f"\n[{target.field_id}] {target.label}")
    print(f"current value: {target.value!r}")
    new = input("new value (blank to keep): ")
    if new != "":
        target.value = new
        target.edited_by_human = True
        target.needs_human = False
        print("updated.")


def _confirm(answers: list[FieldAnswer], fid: str) -> None:
    """Confirm a field's proposed value as-is, satisfying the approval gate
    WITHOUT changing the value."""
    target = next((a for a in answers if a.field_id == fid), None)
    if target is None:
        print(f"No field with id '{fid}'.")
        return
    target.edited_by_human = True
    print(f"[{target.field_id}] confirmed: {target.value!r}")


def _render(answers: list[FieldAnswer], threshold: float) -> None:
    if _RICH:
        table = Table(show_lines=False)
        table.add_column("id", style="dim", width=4)
        table.add_column("flag", width=7)
        table.add_column("question", max_width=40)
        table.add_column("answer", max_width=40)
        table.add_column("conf", width=5)
        for a in answers:
            flag = _flag(a, threshold)
            style = {"REVIEW": "bold red", "LOW": "yellow"}.get(flag, "green")
            table.add_row(
                a.field_id,
                f"[{style}]{flag}[/{style}]",
                a.label or "(no label)",
                (a.value or "—")[:200],
                f"{a.confidence:.2f}",
            )
        _console.print(table)
    else:
        for a in answers:
            flag = _flag(a, threshold)
            print(f"[{a.field_id}] ({flag} conf={a.confidence:.2f}) {a.label}")
            print(f"      -> {a.value or '—'}")
