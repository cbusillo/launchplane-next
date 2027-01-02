import json
import re
from collections.abc import Iterator
from typing import Any, Final, NamedTuple, cast

from markupsafe import Markup

from .session_line import Event

# No text that may be shown holds one of these signs, so no part can pass for two, and no value for a name.
BETWEEN_PARTS: Final = "\x1e"
AFTER_A_NAME: Final = "\x1f"
# What Claude Code's own tools take, and what it's called here. With a setting that isn't known here, the terminal asks.
KNOWN: Final[dict[str, dict[str, tuple[str, type]]]] = {
    "Bash": {
        "command": ("Command", str),
        "description": ("The session says", str),
        "timeout": ("Time limit in milliseconds", int),
        "run_in_background": ("Goes on in the background", bool),
        "dangerouslyDisableSandbox": ("Runs without the sandbox", bool),
    },
    "Edit": {
        "file_path": ("File", str),
        "old_string": ("Old", str),
        "new_string": ("New", str),
        "replace_all": ("Everywhere in the file", bool),
    },
    "Write": {"file_path": ("File", str), "content": ("New content", str)},
}
# A name that the tool brings along ends with a colon. None of ours does.
KINDS: Final[dict[type, str]] = {
    bool: " (yes or no)",
    int: " (number)",
    float: " (number)",
    list: " (list)",
    dict: " (group)",
    type(None): " (nothing)",
}
PLAIN_NAME: Final = re.compile(r"[A-Za-z0-9_.-]{1,128}")
SHORT: Final = 80
# Not a <pre>: a page drops a line break at its very start, and Odoo reads each message twice.
WHOLE = Markup('<code class="lp_prompt_words lp_box d-block mb-1">%s</code>')
IN_A_LINE = Markup(
    '<div class="lp_prompt_part mb-1"><span class="lp_prompt_name small text-muted">%s</span> '
    '<code class="lp_prompt_words">%s</code></div>'
)
IN_A_BOX = Markup(
    '<div class="lp_prompt_part mb-1"><div class="lp_prompt_name small text-muted">%s</div>'
    '<code class="lp_prompt_words lp_box d-block">%s</code></div>'
)


class Part(NamedTuple):
    name: str
    text: str


class NotPlainError(ValueError):
    pass


# Everything the tool gets, each part by itself. Nothing when that can't be shown as plainly as it will be used.
def parts_of(event: Event) -> list[Part]:
    if event.command_text is not None:
        return [] if event.content_text is not None else [Part("", event.command_text)]
    if event.approval_kind != "tool":
        return []
    try:
        call = json.loads(event.content_text or "", object_pairs_hook=_once_each)
        return _parts_in(call)
    except ValueError, RecursionError:
        return []


def _once_each(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise NotPlainError
    return found


def _parts_in(call: Any) -> list[Part]:  # noqa: ANN401
    if not isinstance(call, dict):
        raise NotPlainError
    asked = cast(dict[str, Any], call)
    if asked.keys() != {"tool", "input"} or not isinstance(asked["tool"], str) or not isinstance(asked["input"], dict):
        raise NotPlainError
    tool, given = asked["tool"], cast(dict[str, Any], asked["input"])
    if not all(PLAIN_NAME.fullmatch(name) for name in (tool, *given)):
        raise NotPlainError
    known = KNOWN.get(tool, {})
    if known and not all(name in known and type(value) is known[name][1] for name, value in given.items()):
        raise NotPlainError
    parts = [Part("Tool", tool)]
    for name, value in given.items():
        kind = next((said for each, said in KINDS.items() if type(value) is each), "")
        called = known[name][0] if known else f"{name}{kind}:"
        text = _as_text(value)
        parts.append(Part(called if text else f"{called} (empty)", text))
    return parts


def _as_text(value: Any) -> str:  # noqa: ANN401
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "yes" if value else "no"
    # Inside a list or a group, line breaks would stand as signs in one long line.
    if any(not text.isprintable() for text in _texts_in(value)):
        raise NotPlainError
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)


def _texts_in(value: Any) -> Iterator[str]:  # noqa: ANN401
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for name, inner in value.items():  # pyright: ignore[reportUnknownVariableType]
            yield from _texts_in(name)
            yield from _texts_in(inner)
    elif isinstance(value, list):
        for inner in value:  # pyright: ignore[reportUnknownVariableType]
            yield from _texts_in(inner)


def words_of(parts: list[Part]) -> str:
    return BETWEEN_PARTS.join(f"{part.name}{AFTER_A_NAME}{part.text}" if part.name else part.text for part in parts)


def drawn(parts: list[Part]) -> Markup:
    return Markup("").join(_drawn(part) for part in parts)


def _drawn(part: Part) -> Markup:
    if not part.name:
        return WHOLE % part.text
    is_short = len(part.text) <= SHORT and "\n" not in part.text
    return (IN_A_LINE if is_short else IN_A_BOX) % (part.name, part.text)
