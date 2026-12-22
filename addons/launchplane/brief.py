import re
from datetime import date
from typing import Any, NamedTuple, cast

from markupsafe import Markup
from odoo.tools import plaintext2html

# What fits the Director's approved example with room to spare.
LIMITS = {"subject": 120, "why": 500, "senior": 400, "you_do": 200, "checked": 300, "label": 40, "outcome": 300, "reason": 300}
REFERENCES = re.compile(
    r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b|#\d+|\b(?:issue|pr|pull request)\s*#?\d+\b|\bQ\d+\b", re.IGNORECASE
)


class Choice(NamedTuple):
    position: int
    label: str
    outcome: str
    recommended: bool
    reason: str


def text_of(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""


def choices_of(value: object) -> list[Choice]:
    rows = cast(list[object], value) if isinstance(value, list) else []
    datas = [cast(dict[str, Any], row) if isinstance(row, dict) else {} for row in rows]
    return [
        Choice(position, text_of(data, "label"), text_of(data, "outcome"), data.get("recommended") is True, text_of(data, "reason"))
        for position, data in enumerate(datas)
    ]


def too_long(name: str, value: str) -> str | None:
    return f"{name} is {len(value)} characters; keep it to {LIMITS[name]}." if len(value) > LIMITS[name] else None


def brief_problems(values: dict[str, Any]) -> list[str]:
    problems = [f"{name} is required." for name in ("subject", "why", "senior") if not str(values.get(name) or "").strip()]
    problems.extend(too_long(name, str(values.get(name) or "")) or "" for name in ("subject", "why", "senior", "you_do", "checked"))
    if REFERENCES.search(str(values.get("subject") or "")):
        problems.append("subject names a commit, issue or question number; say what is being decided instead.")
    choices = choices_of(values.get("choices"))
    if not 2 <= len(choices) <= 4:
        problems.append(f"choices has {len(choices)}; give two to four.")
    if sum(choice.recommended for choice in choices) != 1:
        problems.append("Mark exactly one choice recommended.")
    for choice in choices:
        where = f"Choice {choice.position + 1}"
        if not choice.label or not choice.outcome:
            problems.append(f"{where} needs a label and an outcome.")
        if choice.recommended and not choice.reason:
            problems.append(f"{where} is recommended and needs a reason.")
        problems.extend(
            f"{where}: {problem}" for name in ("label", "outcome", "reason") if (problem := too_long(name, getattr(choice, name)))
        )
    return [problem for problem in problems if problem]


def brief_html(why: str, choices: list[Choice], senior: str, you_do: str, due: date | None, checked: str) -> Markup:
    parts = [Markup("<p>%s</p>") % why]
    parts.extend(
        Markup("<p><strong>Recommended: %s.</strong> %s %s</p>") % (choice.label, choice.reason, choice.outcome)
        for choice in choices
        if choice.recommended
    )
    others = [Markup("<em>%s.</em> %s") % (choice.label, choice.outcome) for choice in choices if not choice.recommended]
    if others:
        parts.append(Markup("<p><strong>Other ways:</strong> %s</p>") % Markup(" ").join(others))
    parts.append(Markup("<p><strong>A senior developer would say:</strong> %s</p>") % senior)
    if you_do:
        parts.append(Markup("<p><strong>You do:</strong> %s</p>") % you_do)
    if due:
        parts.append(Markup("<p><strong>By when:</strong> %s</p>") % due.strftime("%b %-d, %Y"))
    if checked:
        parts.append(
            Markup('<div class="text-muted small">What I checked: %s</div>') % plaintext2html(checked, container_tag="span")
        )
    return Markup("").join(parts)
