import json
import re
from typing import Any, Final, NamedTuple

from markupsafe import Markup
from pydantic import BaseModel, ValidationError

from .session_line import Event

# No text that may be shown holds this sign, so no part can pass for two.
BETWEEN_PARTS: Final = "\x1e"
# Only for tools of Claude Code itself. Another tool may call something else by these names.
LABELS: Final[dict[str, dict[str, str]]] = {
    "Edit": {"file_path": "File", "old_string": "Old", "new_string": "New", "replace_all": "Everywhere in the file"},
    "Write": {"file_path": "File", "content": "New content"},
}
PLAIN_NAME: Final = re.compile(r"[A-Za-z0-9_-]{1,40}")
SHORT: Final = 80
# Not a <pre>: a page drops a line break at its very start, and Odoo reads each message twice.
WHOLE = Markup('<code class="lp_prompt_words lp_box d-block mb-1">%s</code>')
IN_A_LINE = Markup('<div class="mb-1"><span class="small text-muted me-1">%s</span><code class="lp_prompt_words">%s</code></div>')
IN_A_BOX = Markup('<div class="small text-muted">%s</div><code class="lp_prompt_words lp_box d-block mb-1">%s</code>')


class ToolCall(BaseModel):
    tool: str
    input: dict[str, Any] = {}


class Part(NamedTuple):
    label: str
    text: str


def tool_call_in(event: Event) -> ToolCall | None:
    try:
        return ToolCall.model_validate_json(event.content_text or "") if event.approval_kind == "tool" else None
    except ValidationError:
        return None


# Everything the tool gets, each part by itself. Nothing when a part can't be named plainly.
def parts_of(event: Event) -> list[Part]:
    if event.command_text is not None:
        return [Part("", event.command_text)]
    if not (call := tool_call_in(event)) or not all(PLAIN_NAME.fullmatch(name) for name in (call.tool, *call.input)):
        return []
    labels = LABELS.get(call.tool, {})
    return [Part("Tool", call.tool), *(Part(labels.get(name, name), _as_text(value)) for name, value in call.input.items())]


def _as_text(value: object) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def words_of(parts: list[Part]) -> str:
    return BETWEEN_PARTS.join(part.text for part in parts)


def drawn(parts: list[Part]) -> Markup:
    return Markup("").join(_drawn(part) for part in parts)


def _drawn(part: Part) -> Markup:
    if not part.label:
        return WHOLE % part.text
    label = part.label if part.text else f"{part.label} (empty)"
    is_short = len(part.text) <= SHORT and "\n" not in part.text
    return (IN_A_LINE if is_short else IN_A_BOX) % (label, part.text)
