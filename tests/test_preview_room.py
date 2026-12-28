import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from launchplane.container_host import ContainerHost
from launchplane.docker_sizing import HostCapacity, UsageSample, held_by_container
from launchplane.overlay_copy import main
from launchplane.preview_room import NOTHING, ServerUse, SiteUse, longest_unused, named_previews
from launchplane.proxy import EntryPoint, holds_connection
from launchplane.sizing import MIB, Limit

NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)
TESTING = ("shop", "testing")
OPEN, OLDER, OLDEST = (("shop", f"preview-{number}") for number in (1, 2, 3))


def mib(count: int) -> Limit:
    return Limit(0, count * MIB)


def site(web: int, database: int = 0, *, extra: int = 0) -> SiteUse:
    parts = {"web": mib(web), "database": mib(database)}
    return SiteUse(mib(web + database + extra), parts, "web", NOW)


def test_each_site_keeps_room_for_one_more_copy_of_itself() -> None:
    sites = {("shop", "production"): site(700, 300), TESTING: site(400, 200), OPEN: site(9000)}
    assert ServerUse(mib(5000), sites).kept_for_sites == mib(1600)


def test_a_site_that_already_runs_its_second_copy_does_not_need_that_room_again() -> None:
    alone = ServerUse(mib(1000), {TESTING: site(400, 200)})
    moving = ServerUse(mib(400), {TESTING: site(400, 200, extra=600)})
    assert alone.free_for_previews() == moving.free_for_previews() == mib(400)


def test_a_preview_that_has_not_grown_yet_counts_as_its_testing_site_unless_its_limit_is_lower() -> None:
    small = site(100)
    server = ServerUse(mib(2000), {TESTING: site(400, 200), OPEN: small})
    assert server.free_for_previews() == mib(2000 - 600 - 500)
    server = ServerUse(mib(2000), {TESTING: site(400, 200), OPEN: replace(small, capped=True)})
    assert server.free_for_previews() == mib(2000 - 600)


def test_a_preview_that_is_starting_has_its_room_already() -> None:
    server = ServerUse(mib(1300), {TESTING: site(400, 200)})
    assert server.size_of_preview("shop") == mib(600)
    assert server.free_for_previews([mib(600)]) == mib(100)


def test_the_preview_used_longest_ago_sleeps_first_and_only_as_many_as_needed() -> None:
    held = {OPEN: mib(600), OLDER: mib(600), OLDEST: mib(600)}
    used = {OPEN: NOW, OLDEST: NOW - timedelta(days=3), OLDER: NOW - timedelta(days=1)}
    assert longest_unused(mib(500), mib(0), held, used) == ([OLDEST], True)
    assert longest_unused(mib(900), mib(0), held, used) == ([OLDEST, OLDER], True)
    assert longest_unused(mib(900), mib(0), held, {OLDER: NOW}) == ([OLDER], False)


def test_another_products_previews_are_counted_and_not_named() -> None:
    lanes = [("shop", "preview-12"), ("shop", "preview-3"), ("secret", "preview-4")]
    assert named_previews("shop", lanes) == "preview 3, preview 12 and 1 preview of another site"


@pytest.mark.parametrize(("limit", "held"), [(0, 400 * MIB), (512 * MIB, 512 * MIB)])
def test_idle_file_cache_is_room_unless_the_container_was_promised_it(limit: int, held: int) -> None:
    host = HostCapacity.model_validate({"NCPU": 4, "MemTotal": 8192 * MIB, "MemoryLimit": True})
    container = Mock(attrs={"HostConfig": {"Memory": limit}})
    stats: dict[str, object] = {"usage": 5320 * MIB, "stats": {"inactive_file": 5000 * MIB}}
    assert held_by_container(host, container, UsageSample(memory_stats=stats)).memory == held


def test_the_proxys_own_setting_says_when_a_visitor_has_left() -> None:
    answer = {"transport": {"respondingTimeouts": {"readTimeout": "1m0s", "idleTimeout": "3m0s"}}}
    assert EntryPoint.model_validate(answer).keeps_visitors_for == timedelta(minutes=3)


def test_an_open_page_is_a_live_connection_to_the_events_port() -> None:
    heading = "  sl  local_address rem_address   st tx_queue rx_queue"
    listening = "   0: 00000000:1F88 00000000:0000 0A 00000000:00000000"
    page = "   1: 0200000A:1F88 0300000A:D431 01 00000000:00000000"
    request = "   2: 0200000A:1F85 0300000A:D432 01 00000000:00000000"
    assert holds_connection("\n".join((heading, listening, page)), 8072)
    assert not holds_connection("\n".join((heading, listening, request)), 8072)


def test_disk_counts_what_a_site_keeps_once_and_says_what_is_free(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    kept = tmp_path / "site-data" / "plain"
    kept.mkdir(parents=True)
    (kept / "file").write_bytes(b"x" * MIB)
    (kept / "same-file").hardlink_to(kept / "file")
    saved = tmp_path / "site-data" / "preview" / "plain"
    saved.mkdir(parents=True)
    (saved / "file").write_bytes(b"x" * 2 * MIB)
    main(["room", str(tmp_path), "source", "record", json.dumps(["site-data", "gone"])])
    free, sizes = json.loads(capsys.readouterr().out)
    assert free > 0
    assert sizes["gone"] == [0, 0]
    whole, copied_for_a_preview = sizes["site-data"]
    assert 2 * MIB <= copied_for_a_preview < 3 * MIB <= whole < 4 * MIB


def running_container(product: str, lane: str, part: str, usage: int, started: str) -> Mock:
    labels = {"launchplane.product": product, "launchplane.lane": lane, "launchplane.part": part}
    found = Mock(
        labels=labels, attrs={"HostConfig": {}, "State": {"StartedAt": started, "Running": True}}, id=f"{product}-{lane}-{part}"
    )
    found.name = f"{lane}-{part}"
    found.usage = usage
    return found


def test_a_server_reports_each_site_from_its_running_containers() -> None:
    running = [
        running_container("shop", "testing", "web", 400, "2026-12-28T10:00:00.123456789Z"),
        running_container("shop", "testing", "database", 200, "2026-12-28T09:00:00Z"),
        running_container("shop", "preview-1", "web", 200, "2026-12-28T11:00:00Z"),
    ]
    stopped = running_container("other", "testing", "web", 0, "2026-12-28T08:00:00Z")
    database = running_container("other", "testing", "database", 100, "2026-12-28T08:00:00Z")
    old = running_container("shop", "testing", "web", 0, "2026-12-28T08:00:00Z")
    for each in (stopped, old):
        each.attrs["State"]["Running"] = False
    client = Mock()
    client.containers.list.return_value = [*running, database, stopped, old]
    usage = {each.id: {"memory_stats": {"usage": each.usage * MIB}} for each in (*running, database)}
    client.api.stats.side_effect = lambda name, stream, one_shot: usage[name]  # pyright: ignore[reportUnknownLambdaType]
    client.api.info.return_value = {"NCPU": 4, "MemTotal": 8192 * MIB, "MemoryLimit": True}
    host = ContainerHost(client, "fixture")
    server = host.server_use()
    assert set(server.sites) == {TESTING, OPEN, ("other", "testing")}
    assert server.stopped == {("other", "testing")}
    assert server.sites[TESTING].web == "testing-web"
    assert server.sites[TESTING].started == datetime(2026, 12, 28, 10, 0, 0, 123456, tzinfo=UTC)
    assert server.kept_for_sites == mib(500 + 250 + 132)
    assert NOTHING.memory < server.room.memory < 8192 * MIB - server.kept_for_sites.memory


def test_a_sleeping_preview_needs_the_limits_it_has_and_an_unlimited_one_says_nothing() -> None:
    asleep = [running_container("shop", "preview-1", part, 0, "2026-12-28T11:00:00Z") for part in ("web", "database")]
    client = Mock()
    client.containers.list.return_value = asleep
    host = ContainerHost(client, "fixture")
    assert host.limits_of(OPEN) is None
    for each in asleep:
        each.attrs["HostConfig"] = {"Memory": 300 * MIB}
    assert host.limits_of(OPEN) == mib(600)
