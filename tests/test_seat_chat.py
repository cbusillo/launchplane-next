import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from launchplane.seat_chat import Line, Settings, entries_after, mark_of


def transcript(*rows: dict[str, Any], tail: str = "") -> str:
    return "".join(json.dumps({"sessionId": "s", "timestamp": "2026-12-30T01:00:00Z"} | row) + "\n" for row in rows) + tail


def turn(uuid: str, text: str, stop: str = "end_turn") -> dict[str, Any]:
    return {"uuid": uuid, "type": "assistant", "message": {"stop_reason": stop, "content": [{"type": "text", "text": text}]}}


def returned(text: str) -> dict[str, Any]:
    return {"uuid": f"r-{text}", "type": "user", "message": {"content": [{"type": "tool_result", "content": text}]}}


def test_each_question_goes_with_the_turn_that_filed_it() -> None:
    rows = transcript(
        returned("[launchplane-question:1] Filed."),
        returned("[launchplane-question:2] Filed."),
        turn("working", "Let me look.", stop="tool_use"),
        turn("first", "News, 1 and 2."),
        returned("[launchplane-question:3] Filed."),
        turn("second", "One more, 3."),
    )
    assert [(row["entry"], row["questions"]) for row in entries_after(rows, None)] == [("first", [1, 2]), ("second", [3])]
    assert [row["entry"] for row in entries_after(rows, "first")] == ["second"]


def test_a_message_from_launchplane_is_not_copied_back_as_something_typed() -> None:
    mark = mark_of({"id": 7, "sha256": "a" * 64})
    notice = {"uuid": "n", "type": "user", "origin": {"kind": "task-notification"}, "message": {"content": "A command ended."}}
    assert entries_after(transcript(notice, returned(f"Chris wrote this [{mark}]: hello")), None) == []


def test_a_line_still_being_written_waits_for_the_next_look() -> None:
    assert [row["entry"] for row in entries_after(transcript(turn("whole", "Done."), tail='{"uuid": "ha'), None)] == ["whole"]


def test_a_message_already_read_is_not_handed_over_again_when_an_earlier_one_is_missing(tmp_path: Path) -> None:
    first: dict[str, Any] = {"id": 1, "sha256": "1" * 64}
    second: dict[str, Any] = {"id": 2, "sha256": "2" * 64}
    path = tmp_path / "session.jsonl"
    path.write_text(transcript(returned(f"[{mark_of(second)}]")))

    def answer(_line: Line, name: str, _body: object, **_key: object) -> dict[str, Any]:
        # Marking anything reached would ask for an answer that is not here.
        return {"copy": {"last": None}, "waiting": {"messages": [first, second], "open": {}}}[name]

    with patch.object(Line, "post", answer):
        assert Line(Settings("", "", "", ""), "s", path).look()["messages"] == [first]
