from typing import Any

import pytest

from launchplane.instance import BACK_SOON
from launchplane.proxy import instance_url
from tests.observe_release import outage


def visit(start: int, duration: int, generation: str, target: str, status: int) -> dict[str, Any]:
    return {
        "StartUTC": f"2026-11-29T12:00:{start:02d}+00:00",
        "Duration": duration * 1_000_000_000,
        "RouterName": "lane@file",
        "ServiceName": generation + "@file",
        "ServiceURL": instance_url(target),
        "DownstreamStatus": status,
    }


def test_a_late_original_response_cannot_hide_another_visitors_first_503() -> None:
    # The first maintenance reply finished at :08. The old web request finished at :12.
    records = [
        {"DownstreamStatus": 404},
        visit(0, 1, "copy", BACK_SOON, 503),
        visit(7, 1, "release", BACK_SOON, 503),
        visit(3, 9, "copy", "original", 200),
        visit(14, 1, "release", BACK_SOON, 503),
        visit(41, 1, "release", "original", 200),
    ]
    assert outage(records, "lane", "release", instance_url("original")) == 34


def test_a_200_from_another_release_cannot_end_this_outage() -> None:
    records = [visit(1, 1, "release", BACK_SOON, 503), visit(3, 1, "other", "original", 200)]
    with pytest.raises(ValueError, match="both ends"):
        outage(records, "lane", "release", instance_url("original"))
