from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import Mock

import pytest

from launchplane.performance import (
    INTERVAL,
    MAX_LINES,
    STEP,
    IncompleteReadingError,
    Load,
    Performance,
    Reading,
    Traffic,
    read_period,
    sample,
    traffic,
)
from launchplane.sizing import MIB

ACCESS = (
    b'2026-12-25 10:00:00,000 1 INFO shop odoo.http.server: 192.0.2.1 S/not-for-storage - [date] "GET /customer?q=private HTTP/1.1" '
)


def test_only_numbers_survive_the_access_and_error_logs() -> None:
    log = b"\n".join(
        (
            ACCESS + b"200 27 45 0.750 1.250 rw",
            ACCESS + b"500 stream 57 1.502 0.500 ro->rw",
            ACCESS + b"404 - 0 0.0 0.001 -",
            b"2026-12-25 10:00:01,900 1 ERROR shop odoo.http: private",
            b"  File customer?q=private",
        )
    )
    totals = traffic(log)
    assert totals == Traffic(
        requests=3,
        client_errors=1,
        server_errors=1,
        log_errors=1,
        elapsed=4003,
        sql=2252,
        slow=1,
        slow_elapsed=2002,
        slow_sql=1502,
    )
    assert all(isinstance(n, int) for n in totals.model_dump().values())


def test_a_rejected_header_counts_without_discarding_the_other_requests() -> None:
    fallback = b'2026-12-25 10:00:00,000 1 INFO shop odoo.http.server: - - - [date] "- - HTTP/?" 431 0 0 0.0 0.001 -'
    totals = traffic(ACCESS + b"200 1 2 0.2 0.3 rw\n" + fallback)
    assert totals == Traffic(requests=2, client_errors=1, elapsed=501, sql=200)


def test_a_truncated_or_unreadable_window_never_looks_fast() -> None:
    for log in (b"x\n" * (MAX_LINES + 1), ACCESS + b"200 truncated"):
        with pytest.raises(IncompleteReadingError):
            traffic(log)


def test_docker_samples_use_cpu_deltas_and_exclude_inactive_file_cache() -> None:
    web = Mock(id="first")
    web.attrs = {"State": {"StartedAt": "today"}, "HostConfig": {"Memory": 512 * MIB}}
    start = datetime(2026, 12, 25, tzinfo=UTC)
    points: list[dict[str, Reading]] = []
    for elapsed in range(0, INTERVAL + 1, STEP):
        web.stats.return_value = {
            "read": (start + timedelta(seconds=elapsed)).isoformat(),
            "cpu_stats": {"cpu_usage": {"total_usage": 123 + 1_500_000_000 * elapsed}},
            "memory_stats": {"usage": (200 if elapsed == STEP else 100) * MIB, "limit": 512 * MIB, "stats": {"inactive_file": MIB}},
        }
        points.append({"Web": sample(web)})
    web.logs.return_value = BytesIO(ACCESS + b"200 0 5 0.025 0.075 rw")
    data = read_period(web, int(start.timestamp()), points, odoo=True)
    assert "tail" not in web.logs.call_args.kwargs
    assert web.logs.return_value.closed
    assert web.logs.call_args.kwargs["follow"] is False
    assert data.parts["Web"] == Load(cores=1.5, peak=199 * MIB, limit=512 * MIB)
    assert data.traffic == Traffic(requests=1, elapsed=100, sql=25)
    assert web.logs.call_args.kwargs["until"] - web.logs.call_args.kwargs["since"] == INTERVAL
    assert all(secret not in data.model_dump_json() for secret in ("private", "192.0.2.1", "customer", "not-for-storage"))


def test_an_oversized_log_is_closed_before_reading_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    web = Mock()
    monkeypatch.setattr("launchplane.performance.MAX_BYTES", len(ACCESS))
    web.logs.return_value = BytesIO(ACCESS + b"200 0 5 0.025 0.075 rw\n" + ACCESS)
    with pytest.raises(IncompleteReadingError):
        read_period(web, 1, [], odoo=True)
    assert web.logs.return_value.closed


def test_missing_samples_and_container_changes_do_not_mix_sites_or_generations() -> None:
    first = Reading(("web", "a"), datetime.now(UTC), 5, MIB, 0)
    rows = [{"Web": replace(first, at=first.at + timedelta(seconds=t))} for t in range(0, INTERVAL + 1, STEP)]
    for broken in (
        rows[:-1],
        [*rows[:-1], {"Web": replace(rows[-1]["Web"], at=first.at + timedelta(seconds=2 * INTERVAL))}],
        [*rows[:-1], {}],
        [*rows[:-1], {"Web": replace(rows[-1]["Web"], identity=("web", "b"))}],
    ):
        with pytest.raises(IncompleteReadingError):
            Performance.measure(broken, None)
