import argparse
import json
import os
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from urllib.parse import urlsplit

from launchplane.record import CarriesASecret

SECRET_FOUND: Final = 42
REFUSED_TRANSCRIPT: Final = "The transcript looks like it contains a secret. Record the decision again without it."


class CaptureError(ValueError):
    pass


class SecretScanUnavailable(RuntimeError):
    pass


def check_transcript(*texts: str) -> None:
    try:
        scanned = subprocess.run(  # noqa: S603 the image supplies the fixed scanner binary
            [
                "/usr/local/bin/gitleaks",
                "stdin",
                "--no-banner",
                "--ignore-gitleaks-allow",
                "--redact=100",
                "--exit-code",
                str(SECRET_FOUND),
            ],
            input="\n".join(texts),
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={},
            timeout=10,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        raise SecretScanUnavailable from None
    if scanned.returncode == SECRET_FOUND:
        raise CarriesASecret(REFUSED_TRANSCRIPT)
    if scanned.returncode:
        raise SecretScanUnavailable


class Entry(NamedTuple):
    row: dict[str, Any]
    line: int
    line_sha256: str


def object_value(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        # noinspection PyUnnecessaryCast
        return cast(dict[str, Any], value)
    return {}


def read_entries(path: Path) -> dict[str, Entry]:
    entries: dict[str, Entry] = {}
    with path.open("rb") as transcript:
        for line, raw in enumerate(transcript, 1):
            try:
                row = json.loads(raw.decode("utf-8")) if raw.endswith(b"\n") else None
            except UnicodeError, json.JSONDecodeError:
                row = None
            if not isinstance(row, dict):
                raise CaptureError(f"Transcript line {line} is not a complete UTF-8 JSON object.")
            # noinspection PyUnnecessaryCast
            row = cast(dict[str, Any], row)
            attachment = object_value(row.get("attachment"))
            alias = attachment.get("source_uuid") if attachment.get("type") == "queued_command" else None
            for key in (row.get("uuid"), alias):
                if not isinstance(key, str) or not key:
                    continue
                if key in entries and entries[key].line != line:
                    raise CaptureError(f"Transcript line {line} repeats an entry ID.")
                entries[key] = Entry(row, line, sha256(raw).hexdigest())
    return entries


def text_blocks(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    # noinspection PyUnnecessaryCast
    blocks = map(object_value, cast(list[object], content))
    texts = [block.get("text") for block in blocks if block.get("type") == "text"]
    if not all(isinstance(text, str) for text in texts):
        raise CaptureError("A transcript text block is malformed.")
    return "".join(cast(list[str], texts))


def incoming(row: dict[str, Any]) -> tuple[object, str]:
    if not row.get("isSidechain") and not row.get("isMeta") and not row.get("isCompactSummary"):
        if (
            row.get("type") == "user"
            and row.get("promptSource") == "typed"
            and object_value(row.get("origin")).get("kind") == "human"
        ):
            return row.get("uuid"), text_blocks(object_value(row.get("message")).get("content"))
        attachment = object_value(row.get("attachment"))
        if (
            row.get("type") == "attachment"
            and attachment.get("type") == "queued_command"
            and attachment.get("commandMode") == "prompt"
            and attachment.get("humanTurn") is True
            and object_value(attachment.get("origin")).get("kind") == "human"
        ):
            return attachment.get("source_uuid"), text_blocks(attachment.get("prompt"))
    raise CaptureError("The selected entry is not a typed or queued Claude Code input.")


def timestamp(row: dict[str, Any]) -> datetime:
    value = row.get("timestamp")
    if not isinstance(value, str):
        raise CaptureError("The transcript entry has no timestamp.")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise CaptureError("The transcript timestamp has no time zone.")
    return parsed


def answered(entries: dict[str, Entry], source: Entry, explicit: str | None) -> tuple[str, str]:
    said_at = timestamp(source.row)
    parent = explicit or source.row.get("parentUuid")
    next_line = source.line
    while isinstance(parent, str) and (entry := entries.get(parent)) and entry.line < next_line:
        row = entry.row
        if (
            row.get("sessionId") == source.row.get("sessionId")
            and row.get("type") == "assistant"
            and not row.get("isSidechain")
            and timestamp(row) <= said_at
            and (text := text_blocks(object_value(row.get("message")).get("content")))
        ):
            return parent, text
        if explicit:
            break
        parent, next_line = row.get("parentUuid"), entry.line
    raise CaptureError("No earlier assistant text was found. Select its transcript ID with --answered-entry.")


def capture(path: Path, key: str, context: str | None = None) -> dict[str, str | int]:
    entries = read_entries(path)
    source = entries.get(key)
    if source is None:
        raise CaptureError("The requested entry ID was not found in the transcript.")
    entry, text = incoming(source.row)
    session = source.row.get("sessionId")
    if not (isinstance(session, str) and session and isinstance(entry, str) and entry and text):
        raise CaptureError("The selected input needs a session ID, an entry ID and text.")
    parent, parent_text = answered(entries, source, context)
    for value in (text, parent_text):
        if b"\x00" in value.encode("utf-8"):
            raise CaptureError("Transcript text contains a NUL character.")
    return {
        "harness": "claude_code",
        "session": session,
        "entry": entry,
        "text": text,
        "said_at": source.row["timestamp"],
        "path": str(path.absolute()),
        "line": source.line,
        "line_sha256": source.line_sha256,
        "answered_entry": parent,
        "answered_text": parent_text,
    }


def post(base_url: str, token: str, turn: dict[str, str | int]) -> dict[str, int | str | bool]:
    url = urlsplit(base_url)
    host = url.hostname
    if not host or url.username or url.password or url.query or url.fragment or url.path not in ("", "/"):
        raise CaptureError("Enter the Launchplane base URL without credentials, a path or a query.")
    connection_type: type[HTTPConnection] = HTTPSConnection
    if url.scheme == "http" and host in {"127.0.0.1", "::1", "localhost"}:
        connection_type = HTTPConnection
    elif url.scheme != "https":
        raise CaptureError("Use HTTPS for Launchplane or HTTP on the local test bed.")
    with closing(connection_type(host, url.port, timeout=15)) as connection:
        connection.request(
            "POST", "/launchplane/turns", json.dumps(turn), {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        )
        with connection.getresponse() as response:
            if response.status != 200:
                if response.status == 422:
                    try:
                        reason = object_value(json.loads(response.read(4096))).get("code")
                    except ValueError:
                        reason = None
                    if reason == "transcript_secret":
                        raise CaptureError(REFUSED_TRANSCRIPT)
                raise CaptureError(f"Launchplane refused the turn (HTTP {response.status}).")
            receipt = object_value(json.loads(response.read(4096)))
    expected = sha256(str(turn["text"]).encode()).hexdigest()
    if receipt.get("text_sha256") != expected:
        raise CaptureError("Launchplane did not return a receipt matching the captured text.")
    record, replayed = receipt.get("id"), receipt.get("replayed")
    if type(record) is not int or not isinstance(replayed, bool):
        raise CaptureError("Launchplane returned an invalid turn receipt.")
    return {"id": record, "text_sha256": expected, "replayed": replayed}


def main() -> int:
    parser = argparse.ArgumentParser(description="Record one Claude Code transcript entry in Launchplane for Director review.")
    parser.add_argument("url", help="Launchplane base URL")
    parser.add_argument("transcript", type=Path)
    parser.add_argument("entry", help="Claude Code entry UUID or queued input source UUID")
    parser.add_argument("--answered-entry", help="Earlier assistant entry UUID to use as context")
    args = parser.parse_args()
    if not (token := os.environ.get("LAUNCHPLANE_CAPTURE_TOKEN")):
        parser.exit(1, "Set LAUNCHPLANE_CAPTURE_TOKEN to the capture bearer.\n")
    try:
        receipt = post(args.url, token, capture(args.transcript, args.entry, args.answered_entry))
    except CaptureError as error:
        parser.exit(1, f"{error}\n")
    except (OSError, HTTPException, ValueError) as error:
        parser.exit(1, f"Could not capture the transcript entry ({type(error).__name__}).\n")
    sys.stdout.write(f"{json.dumps(receipt)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
