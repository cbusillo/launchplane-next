import json
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import IO

import pytest

from launchplane.secret_scan import SecretScanUnavailable, scan
from launchplane.turn_capture import CaptureError, capture


def test_a_missing_scanner_cannot_return_a_clean_result(tmp_path: Path) -> None:
    def write(stream: IO[bytes]) -> None:
        stream.write(b"Save this transcript.")

    with pytest.raises(SecretScanUnavailable):
        scan(write, binary=tmp_path / "missing-scanner", timeout=1)


def test_the_scanner_timeout_also_bounds_writing_to_its_input(tmp_path: Path) -> None:
    binary = tmp_path / "stalled-scanner"
    binary.write_text("#!/bin/sh\nexec /bin/sleep 20\n")
    binary.chmod(0o700)

    def write(stream: IO[bytes]) -> None:
        stream.write(b"message\n" * 200000)

    started = monotonic()
    with pytest.raises(SecretScanUnavailable):
        scan(write, binary=binary, timeout=1)
    assert monotonic() - started < 5


def save(path: Path, *rows: dict[str, object]) -> bytes:
    lines = b"".join(
        json.dumps({"sessionId": "session", "timestamp": "2000-01-01T00:00:01Z", **row}).encode() + b"\n" for row in rows
    )
    path.write_bytes(lines)
    return lines.splitlines(keepends=True)[-1]


def test_typed_input_with_an_image_keeps_text_and_whitespace(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    context = "Agent's request\n"
    text = " \t🎨 mispelled\r\nlast line  "
    raw = save(
        path,
        {"uuid": "agent", "type": "assistant", "message": {"content": [{"type": "text", "text": context}]}},
        {
            "uuid": "typed",
            "parentUuid": "agent",
            "type": "user",
            "promptSource": "typed",
            "origin": {"kind": "human"},
            "message": {"content": [{"type": "text", "text": text[:-2]}, {"type": "image"}, {"type": "text", "text": "  "}]},
        },
    )
    result = capture(path, "typed")
    assert result["text"] == text
    assert result["answered_text"] == context
    assert result["line_sha256"] == sha256(raw).hexdigest()


def test_queued_input_can_be_found_by_source_uuid_and_skips_later_assistant_text(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    save(
        path,
        {"uuid": "earlier", "type": "assistant", "message": {"content": "The original question"}},
        {
            "uuid": "later",
            "parentUuid": "earlier",
            "type": "assistant",
            "timestamp": "2000-01-01T00:00:02Z",
            "message": {"content": "Later"},
        },
        {
            "uuid": "delivery",
            "parentUuid": "later",
            "type": "attachment",
            "session_id": "resumed",
            "attachment": {
                "type": "queued_command",
                "commandMode": "prompt",
                "humanTurn": True,
                "origin": {"kind": "human"},
                "source_uuid": "source",
                "prompt": "A response during the turn",
            },
        },
    )
    result = capture(path, "source")
    assert result["entry"] == "source"
    assert result["session"] == "session"
    assert result["answered_entry"] == "earlier"
    with pytest.raises(CaptureError, match="No earlier assistant text"):
        capture(path, "delivery", "later")


def test_refuses_incomplete_transcript_without_echoing_contents(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    path.write_bytes(b'{"message":"private text')
    with pytest.raises(CaptureError, match=r"^Transcript line 1 is not a complete UTF-8 JSON object\.$"):
        capture(path, "entry")
