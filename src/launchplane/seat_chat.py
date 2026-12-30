"""One waiting command between a running Claude Code session and its Launchplane chat."""

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Iterator
from http import HTTPStatus
from itertools import takewhile
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

import requests

from launchplane.turn_capture import CaptureError, incoming, object_value, text_blocks

LOOK_EVERY: Final = 2.0
# A message handed out just before this wait began may not be in the transcript yet.
CATCH_UP: Final = 6.0
ASKED: Final = re.compile(r"launchplane-question:(\d+)\b")


class RefusedError(Exception):
    pass


class Settings(NamedTuple):
    url: str
    seat: str
    seat_key: str
    capture_key: str

    @classmethod
    def read(cls, path: Path) -> Settings:
        data = json.loads(path.read_text())
        keys = [Path(data[name]).read_text().strip() for name in ("seat_key_file", "capture_key_file")]
        return cls(data["url"].rstrip("/"), data["seat"], *keys)


def own_transcript() -> tuple[str, Path]:
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    found = list((home / "projects").glob(f"*/{session}.jsonl")) if session else []
    if len(found) != 1:
        message = "Run this inside the Claude Code session that holds the seat."
        raise RefusedError(message)
    return session, found[0]


def rows_of(transcript: str) -> Iterator[dict[str, Any]]:
    # The last line may still be being written.
    for line in transcript.split("\n")[:-1]:
        yield object_value(json.loads(line))


def results_in(row: dict[str, Any]) -> str:
    """Read what commands and file reads returned to the session."""
    content = object_value(row.get("message")).get("content")
    if row.get("type") != "user" or row.get("isSidechain") or not isinstance(content, list):
        return ""
    # noinspection PyUnnecessaryCast
    blocks = map(object_value, cast(list[object], content))
    return "\n".join(json.dumps(block.get("content"), ensure_ascii=False) for block in blocks if block.get("type") == "tool_result")


def said_in(row: dict[str, Any]) -> tuple[str, str, str] | None:
    message = object_value(row.get("message"))
    if row.get("type") == "assistant":
        text = text_blocks(message.get("content"))
        ends = message.get("stop_reason") == "end_turn" and not row.get("isSidechain")
        return (row["uuid"], "seat", text) if ends and text.strip() else None
    try:
        entry, text = incoming(row)
    except CaptureError:
        return None
    return (entry, "chris", text) if isinstance(entry, str) and text.strip() else None


def entries_after(transcript: str, last: str | None) -> list[dict[str, Any]]:
    """List what Chris typed and how each turn ended, with the questions filed during that turn."""
    entries: list[dict[str, Any]] = []
    asked: list[int] = []
    for row in rows_of(transcript):
        asked += [int(number) for number in ASKED.findall(results_in(row)) if int(number) not in asked]
        if not (said := said_in(row)):
            continue
        entry, speaker, text = said
        entries.append({"entry": entry, "speaker": speaker, "text": text, "said_at": row["timestamp"], "questions": []})
        if speaker == "seat":
            entries[-1]["questions"], asked = asked, []
    held = next((place for place, row in enumerate(entries, 1) if row["entry"] == last), 0)
    return entries[held:]


def mark_of(message: dict[str, Any]) -> str:
    return f"launchplane-message:{message['id']}:{message['sha256'][:12]}"


class Line:
    def __init__(self, settings: Settings, session: str, transcript: Path) -> None:
        self.settings, self.session, self.transcript = settings, session, transcript
        self.last: str | None = None
        self.asked_last = False

    def post(self, name: str, body: dict[str, Any], *, key: str | None = None) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {key or self.settings.seat_key}"}
        answer = requests.post(f"{self.settings.url}/launchplane/seat-chat/{name}", json=body, headers=headers, timeout=20)
        if HTTPStatus.BAD_REQUEST <= answer.status_code < HTTPStatus.INTERNAL_SERVER_ERROR:
            message = f"Launchplane refused this ({answer.status_code}): {answer.text[:2000]}"
            raise RefusedError(message)
        answer.raise_for_status()
        return answer.json()

    def copy(self) -> str:
        """Send what the chat does not hold yet. Safe to repeat: Launchplane keeps each entry once."""
        transcript = self.transcript.read_text(encoding="utf-8")
        entries = entries_after(transcript, self.last) if self.asked_last else []
        if entries or not self.asked_last:
            body = {"seat": self.settings.seat, "session": self.session, "entries": entries}
            self.last = self.post("copy", body, key=self.settings.capture_key)["last"]
            if not self.asked_last:
                self.asked_last = True
                return self.copy()
        return transcript

    def look(self) -> dict[str, Any]:
        """Find what Chris wrote in Launchplane that the session has not read."""
        transcript = self.copy()
        told = self.post("waiting", {})
        read = "\n".join(results_in(row) for row in rows_of(transcript))
        unread = [message for message in told["messages"] if mark_of(message) not in read]
        reached = list(takewhile(lambda message: message not in unread, told["messages"]))
        if reached:
            self.post("reached", {"message": reached[-1]["id"]})
        return told | {"messages": unread}


def shown(told: dict[str, Any]) -> str:
    parts: list[str] = []
    for message in told["messages"]:
        settled = ", ".join(f"question {number} is {answer}" for number, answer in message["settled"].items())
        parts += [
            f"Chris wrote this in Launchplane, signed in, at {message['said_at']} [{mark_of(message)}]:",
            message["text"],
            f"-- Launchplane settled: {settled or 'nothing from this message'}.",
        ]
    still = "; ".join(f"{number}. {subject}" for number, subject in told["open"].items())
    return "\n".join([*parts, f"-- Still open: {still or 'nothing'}."])


def wait(line: Line) -> str:
    began = time.monotonic()
    nothing: dict[str, Any] = {"messages": []}
    while True:
        try:
            told = line.look()
        except requests.RequestException:
            told = nothing
        if told["messages"] and time.monotonic() - began > CATCH_UP:
            return shown(told)
        time.sleep(LOOK_EVERY)


def ask(line: Line, question: Path) -> str:
    asked = line.post("ask", json.loads(question.read_text(encoding="utf-8")))
    choices = " / ".join(asked["choices"])
    return (
        f"[launchplane-question:{asked['number']}] Filed. Write it in this reply, with its number, so Chris sees it:\n"
        f"{asked['number']}. {asked['subject']} ({choices})"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Talk with Chris through this session's Launchplane chat.")
    parser.add_argument("--settings", type=Path, default=os.environ.get("LAUNCHPLANE_SEAT_CHAT"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("wait", help="Run in the background. Ends when Chris writes in Launchplane, and prints it.")
    commands.add_parser("open", help="Show which questions are still open.")
    commands.add_parser("ask", help="File a question and get its number.").add_argument("question", type=Path)
    options = parser.parse_args()
    if not options.settings:
        parser.error("Name the settings file with --settings or LAUNCHPLANE_SEAT_CHAT.")
    try:
        line = Line(Settings.read(options.settings), *own_transcript())
        if options.command == "wait":
            said = wait(line)
        elif options.command == "ask":
            said = ask(line, options.question)
        else:
            said = shown(line.look() | {"messages": []})
    except (RefusedError, OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    sys.stdout.write(f"{said}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
