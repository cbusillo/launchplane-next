from pathlib import Path

import pytest

from launchplane import seat_door
from tests.test_control_door import CLOSED_CALLS, OPEN_CALLS

DOOR = Path(__file__).parents[1] / "deploy/odoo/production/door.conf"


@pytest.fixture(autouse=True)
def the_live_door(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seat_door, "DOOR", DOOR)


# The same calls that nginx itself is asked in the door's own test.
def test_a_copy_opens_and_closes_exactly_what_the_live_door_does() -> None:
    assert [call for call in OPEN_CALLS if not seat_door.is_open_to_seats(*call)] == []
    assert [call for call in CLOSED_CALLS if seat_door.is_open_to_seats(*call)] == []


def test_a_copy_refuses_in_the_doors_own_words(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    door = tmp_path / "door.conf"
    door.write_text(DOOR.read_text().replace("Seats cannot do that here.", "Ask somewhere else."))
    monkeypatch.setattr(seat_door, "DOOR", door)

    assert seat_door.seat_refusal() == {"error": "Ask somewhere else."}


@pytest.mark.parametrize("content", [None, "", "map $uri $other {\n}"])
def test_without_a_readable_list_nothing_is_open_and_the_refusal_still_says_something(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    door = tmp_path / "door.conf"
    if content is not None:
        door.write_text(content)
    monkeypatch.setattr(seat_door, "DOOR", door)

    assert not any(seat_door.is_open_to_seats(*call) for call in OPEN_CALLS)
    assert seat_door.seat_refusal()["error"]
