"""Diagnosis only, never for main: the step that lost its answer, again and again, where one copy fits."""
import json
from tests.bed import move_lane, needs_test_bed, on_scratch, request_timeline, ask
from tests.test_bed_previews import WEBSITE_A, WEBSITE_B, awake, heavy, product, room, website_without_listener
import pytest

__all__ = ["product"]
pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]


def test_the_step_that_lost_its_answer(product: str) -> None:
    first, second = heavy(WEBSITE_A), heavy(WEBSITE_B)
    assert move_lane(product, "testing", second)[0] == 200
    before = room(product)
    promised = before["free"] - before["preview"] * 3 // 2
    on_scratch(f"docker run -d --name {product}-neighbor --memory {promised} --memory-swap {promised} {WEBSITE_A}")
    assert move_lane(product, "preview-2", first)[0] == 200
    print("ROOM", room(product))
    seen = []
    for number in range(14):
        good = second if number % 2 else first
        status, answer = move_lane(product, "preview-2", good)
        print("GOOD", number, status, json.dumps(answer)[:300])
        status, answer = move_lane(product, "preview-2", website_without_listener())
        seen.append((status, answer.get("outcome")))
        print("BAD", number, status, json.dumps(answer)[:1500], sorted(awake(product)))
    print("SEEN", seen)
    assert set(seen) == {(422, "check failed")}, seen
