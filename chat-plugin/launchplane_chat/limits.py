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
