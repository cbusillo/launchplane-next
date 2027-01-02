"""What the client may send, and what it leaves to the terminal because a chat would not show it whole."""

from __future__ import annotations

import shlex

TEXT_LIMIT = 32_000
REPLY_LIMIT = 16_000
COMMAND_LIMIT = 1600
MESSAGE_LIMIT = 2000
TURN_DONE = "Turn complete. Replies here will start the next turn."
CARD = "**Tool call approval requested**\nQuick review: `\u2705` approve \u00b7 `\u2716\ufe0f` deny\n\n```json\n{}\n```"


def command_argv(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return [command]


def command_text_displayable(text: str) -> bool:
    return bool(text) and len(text) <= COMMAND_LIMIT and "```" not in text


def tool_content_displayable(text: str) -> bool:
    return bool(text) and "```" not in text and len(CARD.format(text).encode("utf-16-le")) // 2 <= MESSAGE_LIMIT
