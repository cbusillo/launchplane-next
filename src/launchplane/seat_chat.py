import argparse
import json
import os
import sys
import time
from collections.abc import Iterator
from http import HTTPStatus
from itertools import takewhile
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from urllib.parse import urlsplit

import requests

from launchplane.turn_capture import CaptureError, incoming, object_value, text_blocks

LOOK_EVERY: Final = 2.0
# A message handed out just before this wait began may not be in the transcript yet.
CATCH_UP: Final = 6.0


class RefusedError(Exception):
    pass


class Settings(NamedTuple):
    url: str
    key: str

    @classmethod
    def read(cls, path: Path) -> Settings:
        data: dict[str, str] = json.loads(path.read_text())
        address = urlsplit(data["url"])
        if address.scheme != "https" and address.hostname not in {"127.0.0.1", "localhost"}:
            message = "Use HTTPS for Launchplane, or HTTP on this Mac."
            raise RefusedError(message)
        return cls(data["url"].rstrip("/"), Path(data["key_file"]).read_text().strip())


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
    return (entry, "director", text) if isinstance(entry, str) and text.strip() else None


def entries_after(transcript: str, last: str | None) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for row in rows_of(transcript):
        if not (said := said_in(row)):
            continue
        entry, speaker, text = said
        entries.append({"entry": entry, "speaker": speaker, "text": text, "said_at": row["timestamp"]})
    held = next((place for place, row in enumerate(entries, 1) if row["entry"] == last), 0)
    return entries[held:]


def mark_of(message: dict[str, Any]) -> str:
    return f"launchplane-message:{message['id']}:{message['sha256'][:12]}"


class Line:
    def __init__(self, settings: Settings, session: str, transcript: Path) -> None:
        self.settings, self.session, self.transcript = settings, session, transcript
        self.last: str | None = None
        self.asked_last = False

    def post(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.settings.key}"}
        address = f"{self.settings.url}/launchplane/seat-chat/{name}"
        answer = requests.post(address, json=body, headers=headers, timeout=20, allow_redirects=False)
        said = object_value(answer.json())
        if answer.status_code == HTTPStatus.OK:
            return said
        if answer.status_code < HTTPStatus.INTERNAL_SERVER_ERROR and "error" in said:
            message = f"Launchplane refused this ({answer.status_code}): {said['error']}"
            raise RefusedError(message)
        message = f"Launchplane did not answer ({answer.status_code})."
        raise requests.HTTPError(message)

    def copy(self) -> str:
        transcript = self.transcript.read_text(encoding="utf-8")
        if not self.asked_last:
            self.last = self.post("copy", {"session": self.session, "entries": []})["last"]
            self.asked_last = True
        if entries := entries_after(transcript, self.last):
            self.last = self.post("copy", {"session": self.session, "entries": entries})["last"]
        return transcript

    def look(self) -> dict[str, Any]:
        transcript = self.copy()
        told = self.post("waiting", {})
        read = "\n".join(results_in(row) for row in rows_of(transcript))
        messages: list[dict[str, Any]] = told["messages"]
        unread = [message for message in messages if mark_of(message) not in read]
        reached = list(takewhile(lambda message: message not in unread, messages))
        if reached:
            self.post("reached", {"message": reached[-1]["id"]})
        return told | {"messages": unread}


def shown(told: dict[str, Any]) -> str:
    parts: list[str] = []
    for message in told["messages"]:
        settled = ", ".join(f"{number} is {answer}" for number, answer in message["settled"].items())
        parts += [
            f"Chris wrote this in Launchplane, signed in, at {message['said_at']}:",
            message["text"],
            f"-- End of message [{mark_of(message)}]. Launchplane settled: {settled or 'nothing from it'}.",
        ]
    still = "; ".join(f"{number}: {subject}" for number, subject in told["open"].items())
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
        "Filed. Copy this line into your reply exactly, so Chris sees it and can answer it:\n"
        f"{asked['number']}: {asked['subject']} ({choices})"
    )


def took(line: Line, number: str, choice: str, message: int) -> str:
    answer = line.post("took", {"question": int(number.upper().removeprefix("Q")), "choice": choice, "message": message})
    return (
        f"{answer['number']} now shows: I took that as {answer['reading']}. That is your reading, not Chris's decision.\n"
        "Go on only with what can be undone. Chris still confirms or corrects it, and you hear which."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Talk with Chris through this session's Launchplane chat.")
    parser.add_argument("--settings", type=Path, default=os.environ.get("LAUNCHPLANE_SEAT_CHAT"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("wait", help="Run in the background. Ends when Chris writes in Launchplane, and prints it.")
    commands.add_parser("open", help="Show which questions are still open.")
    commands.add_parser("ask", help="File a question and get its number.").add_argument("question", type=Path)
    take = commands.add_parser("took", help="Show Chris how you took a message that did not settle a question by itself.")
    take.add_argument("question", help="Its number, such as Q1789.")
    take.add_argument("choice", help="The choice you took it for, exactly as the question names it.")
    take.add_argument("message", type=int, help="The number in the message's own mark, launchplane-message:NUMBER:...")
    options = parser.parse_args()
    if not options.settings:
        parser.error("Name the settings file with --settings or LAUNCHPLANE_SEAT_CHAT.")
    try:
        line = Line(Settings.read(options.settings), *own_transcript())
        if options.command == "wait":
            said = wait(line)
        elif options.command == "ask":
            said = ask(line, options.question)
        elif options.command == "took":
            said = took(line, options.question, options.choice, options.message)
        else:
            said = shown(line.look() | {"messages": []})
    except (RefusedError, OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    sys.stdout.write(f"{said}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
