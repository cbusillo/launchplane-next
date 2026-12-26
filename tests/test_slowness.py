from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import Mock

import pytest

from launchplane import slowness
from launchplane.docker_answers import CommandResult, ContainerHostError
from launchplane.slowness import DAY, HOUR, Traffic, read_log, read_slowness, summarize

NOW = datetime(2026, 12, 26, 18, tzinfo=UTC)
PRIVATE = (
    b'2026-12-26 10:00:00,000 1 INFO shop odoo.http.server: 192.0.2.1 S/not-for-storage - [date] "GET /customer?q=private HTTP/1.1" '
)
FAST = PRIVATE + b"200 27 45 0.250 0.250 rw"
SLOW = PRIVATE + b"200 27 45 2.000 1.000 rw"
FAILED = PRIVATE + b"500 stream 57 0.002 0.500 ro->rw"


def log_of(*lines: tuple[timedelta, bytes]) -> bytes:
    return b"\n".join((NOW - age).isoformat().replace("+00:00", "Z").encode() + b" " + line for age, line in lines)


def test_only_numbers_survive_the_access_and_error_logs() -> None:
    error = b"2026-12-26 10:00:01,900 1 ERROR shop odoo.http: private"
    age = timedelta(minutes=5)
    found = summarize(log_of((age, SLOW), (age, FAILED), (age, error), (age, b"  File customer?q=private")), NOW)
    assert found.hour == Traffic(
        requests=2, server_errors=1, log_errors=1, elapsed=3502, sql=2002, slow=1, slow_elapsed=3000, slow_sql=2000
    )
    assert all(secret not in found.model_dump_json() for secret in ("private", "192.0.2.1", "customer", "not-for-storage"))


def test_each_window_counts_its_own_answers_and_the_worst_five_minutes_is_the_slowest() -> None:
    morning = timedelta(hours=8)
    found = summarize(
        log_of((DAY + HOUR, SLOW), (morning, SLOW), (morning, SLOW), (timedelta(hours=3), FAILED), (timedelta(minutes=2), FAST)),
        NOW,
    )
    assert (found.hour.requests, found.hour.slow) == (1, 0)
    assert (found.day.requests, found.day.slow) == (4, 2)
    assert found.worst and found.worst_at
    assert found.worst.slow == 2
    assert timedelta() <= NOW - morning - found.worst_at < timedelta(seconds=slowness.PERIOD)
    assert found.covers(DAY)


def test_the_same_rush_is_crowded_only_for_a_site_that_loads_few_pages_at_once() -> None:
    found = summarize(log_of(*[(timedelta(minutes=2), SLOW)] * 80), NOW)
    assert found.crowded
    assert not found.model_copy(update={"workers": 4}).crowded
    assert not summarize(log_of((timedelta(minutes=2), SLOW)), NOW).crowded


def test_a_log_that_starts_late_never_counts_as_a_day_or_an_hour() -> None:
    recent = summarize(log_of((timedelta(minutes=29), FAST)), NOW)
    assert not recent.covers(HOUR)
    assert recent.last_hour
    assert recent.last_hour.since == NOW - timedelta(minutes=29)
    assert summarize(log_of((timedelta(hours=2), FAST)), NOW).covers(HOUR)
    empty = summarize(b"", NOW)
    assert not empty.covers(HOUR)
    assert empty.last_hour is None


def test_a_changed_log_format_is_reported_as_unreadable() -> None:
    found = summarize(log_of((timedelta(minutes=1), PRIVATE + b"200 changed")), NOW)
    assert (found.hour.requests, found.hour.unreadable) == (0, 1)


def test_an_oversized_log_keeps_the_newest_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    newest = log_of((timedelta(minutes=1), SLOW))
    monkeypatch.setattr(slowness, "MAX_BYTES", len(newest) + 20)
    web = Mock()
    web.logs.return_value = BytesIO(log_of(*[(timedelta(hours=2), FAST)] * 50) + b"\n" + newest)
    found = summarize(read_log(web), NOW)
    assert (found.day.requests, found.day.slow) == (1, 1)
    assert not found.covers(HOUR)
    assert web.logs.return_value.closed


def test_a_log_cut_off_by_the_deadline_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(slowness, "LOG_SECONDS", 0.01)

    class Stalled:
        closed = False

        def __iter__(self) -> Iterator[bytes]:
            yield log_of((timedelta(minutes=1), FAST))
            while not self.closed:
                pass

        def close(self) -> None:
            self.closed = True

    web = Mock()
    web.logs.return_value = Stalled()
    with pytest.raises(ContainerHostError):
        read_log(web)


@pytest.mark.parametrize("result", [CommandResult(1, "no such file"), CommandResult(0, "max")])
def test_missing_memory_figures_do_not_hide_the_log(result: CommandResult) -> None:
    host = Mock()
    web = host.client.containers.get.return_value
    web.logs.return_value = BytesIO(b"")
    web.attrs = {"Config": {"Cmd": ["odoo", "--workers=3"]}}
    host.command_result_in.return_value = result
    assert read_slowness(host, "web").workers == 3
