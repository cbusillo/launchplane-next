"""What the client may send."""

from __future__ import annotations

import shlex

TEXT_LIMIT = 32_000
REPLY_LIMIT = 16_000
TURN_DONE = "Turn complete. Replies here will start the next turn."


def command_argv(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return [command]


# Half a character, such as a cut emoji, can't be sent, and what's shown would no longer be what runs.
def can_be_sent_whole(text: str) -> bool:
    return len(text) <= TEXT_LIMIT and as_sent(text) == text


def as_sent(text: str) -> str:
    return text.encode(errors="replace").decode()
