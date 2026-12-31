import re
from datetime import date
from typing import Any, NamedTuple, cast

from markupsafe import Markup

from .session_markdown import inline, link_buttons

# What fits the Director's approved example with room to spare.
LIMITS = {
    "subject": 120,
    "why": 500,
    "senior": 400,
    "you_do": 200,
    "checked": 300,
    "replaces_why": 500,
    "label": 40,
    "outcome": 300,
    "reason": 300,
}
TEXTS = ("subject", "why", "senior", "you_do", "checked", "replaces_why")
ONE_LINE = ("subject", "checked")
# A commit hash (lowercase, with digits and letters), #123, "PR 12", "question 12" or Q1234.
REFERENCES = re.compile(
    r"\b(?=(?:[a-f]*\d){3})(?=\d*[a-f])[0-9a-f]{7,40}\b|#\d+|(?i:\b(?:pr|pull request|question)\s*#?\d+\b|\bQ\d{3,}\b)"
)


class Choice(NamedTuple):
    position: int
    label: str
    outcome: str
    recommended: bool
    reason: str
    keeps: bool


def text_of(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""


def choices_of(value: object) -> list[Choice]:
    # noinspection PyUnnecessaryCast
    rows = cast(list[object], value) if isinstance(value, list) else []
    # noinspection PyUnnecessaryCast
    datas = [cast(dict[str, Any], row) if isinstance(row, dict) else {} for row in rows]
    return [
        Choice(
            position,
            text_of(data, "label"),
            text_of(data, "outcome"),
            data.get("recommended") is True,
            text_of(data, "reason"),
            data.get("keeps") is True,
        )
        for position, data in enumerate(datas)
    ]


def tidy(values: dict[str, Any]) -> dict[str, Any]:
    texts = {name: text_of(values, name) for name in TEXTS if name in values}
    choices = [
        {"label": row.label, "outcome": row.outcome, "recommended": row.recommended}
        | ({"reason": row.reason} if row.recommended else {})
        | ({"keeps": True} if row.keeps else {})
        for row in choices_of(values.get("choices"))
    ]
    return values | texts | ({"choices": choices} if "choices" in values else {})


def words_of(values: dict[str, Any]) -> list[str]:
    choices = choices_of(values.get("choices"))
    return [text_of(values, name) for name in TEXTS] + [part for row in choices for part in (row.label, row.outcome, row.reason)]


def at_most(name: str) -> str:
    return f"At most {LIMITS[name]} characters."


def too_long(name: str, value: str) -> str | None:
    return f"{name} is {len(value)} characters; keep it to {LIMITS[name]}." if len(value) > LIMITS[name] else None


def replacing_problems(values: dict[str, Any], choices: list[Choice]) -> list[str]:
    keeping = sum(choice.keeps for choice in choices)
    if not values.get("replaces_id"):
        return ["replaces_why and keeps go with replaces_id."] if keeping or text_of(values, "replaces_why") else []
    problems = [] if text_of(values, "replaces_why") else ["replaces_why is required with replaces_id."]
    if not 0 < keeping < len(choices):
        problems.append("Set keeps on each choice that leaves the older decision as it is, and on no other.")
    return problems


def brief_problems(values: dict[str, Any]) -> list[str]:
    problems = [
        f"{name} must be text." for name in TEXTS if values.get(name) not in (None, False) and not isinstance(values.get(name), str)
    ]
    problems += [f"{name} is required." for name in ("subject", "why", "senior") if not text_of(values, name)]
    problems += [too_long(name, text_of(values, name)) or "" for name in TEXTS]
    problems += [f"{name} must be one line." for name in ONE_LINE if "\n" in text_of(values, name)]
    if REFERENCES.search(text_of(values, "subject")):
        problems.append("subject names a commit, issue or question number; say what is being decided instead.")
    choices = choices_of(values.get("choices"))
    if not 2 <= len(choices) <= 4:
        problems.append(f"choices has {len(choices)}; give two to four.")
    if sum(choice.recommended for choice in choices) != 1:
        problems.append("Mark exactly one choice recommended.")
    problems += replacing_problems(values, choices)
    if len({choice.label.casefold() for choice in choices}) != len(choices):
        problems.append("Give each choice its own label.")
    for choice in choices:
        where = f"Choice {choice.position + 1}"
        if not choice.label or not choice.outcome:
            problems.append(f"{where} needs a label and an outcome.")
        if "\n" in choice.label:
            problems.append(f"{where}: label must be one line.")
        if choice.recommended and not choice.reason:
            problems.append(f"{where} is recommended and needs a reason.")
        problems.extend(
            f"{where}: {problem}" for name in ("label", "outcome", "reason") if (problem := too_long(name, getattr(choice, name)))
        )
    return [problem for problem in problems if problem]


def brief_html(why: str, choices: list[Choice], senior: str, you_do: str, due: date | None, checked: str) -> Markup:
    parts = [Markup("<p>%s</p>") % inline(why)]
    parts.extend(
        Markup("<p><strong>Recommended: %s.</strong> %s %s</p>") % (choice.label, inline(choice.reason), inline(choice.outcome))
        for choice in choices
        if choice.recommended
    )
    others = [Markup("<em>%s.</em> %s") % (choice.label, inline(choice.outcome)) for choice in choices if not choice.recommended]
    if others:
        parts.append(Markup("<p><strong>Other ways:</strong> %s</p>") % Markup(" ").join(others))
    parts.append(Markup("<p><strong>A senior developer would say:</strong> %s</p>") % inline(senior))
    if you_do:
        parts.append(Markup("<p><strong>You do:</strong> %s</p>") % inline(you_do))
    if due:
        parts.append(Markup("<p><strong>By when:</strong> %s</p>") % due.strftime("%b %-d, %Y"))
    if checked:
        parts.append(Markup('<div class="text-muted small">What I checked: %s</div>') % inline(checked))
    return Markup('<div class="text-break">%s</div>') % Markup("").join(parts)


def to_do_html(you_do: str) -> Markup:
    buttons = link_buttons(you_do)
    row = Markup('<div class="d-flex flex-wrap gap-2 mt-2">%s</div>') % buttons if buttons else ""
    return Markup('<div class="text-break"><strong>You do:</strong> %s%s</div>') % (inline(you_do), row)
