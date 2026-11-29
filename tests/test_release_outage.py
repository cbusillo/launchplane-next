import pytest

from tests.observe_release import outage


def test_an_earlier_copy_cannot_supply_the_release_outage() -> None:
    copying, releasing = ("copy", "maintenance"), ("release", "maintenance")
    original, candidate = ("copy", "original"), ("release", "candidate")
    samples = [
        (1.0, 503, copying, copying),
        (2.0, 200, original, original),
        (5.0, 503, original, releasing),
        (38.0, 200, releasing, candidate),
    ]
    assert outage(samples, "release", "maintenance") == (33.0, "candidate")


def test_a_sampler_joining_a_release_already_in_maintenance_cannot_report_a_shorter_time() -> None:
    route = ("release", "maintenance")
    with pytest.raises(AssertionError, match="first maintenance"):
        outage([(10.0, 503, route, route)], "release", "maintenance")
