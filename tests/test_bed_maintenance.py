import sys
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any

import pytest
from psycopg import sql

from tests.bed import (
    ask,
    ask_and_wait,
    describe_bed_product,
    hold,
    kill_held_launchplane,
    kill_once,
    launchplane_held,
    let_go,
    move_lane,
    needs_test_bed,
    on_scratch,
    register_bed_website,
    request_ended,
    retire,
    scratch_connection,
    wait_for,
    wait_until_stopped_at,
)
from tests.test_bed_data_set import (
    BUILD_A,
    BUILD_B,
    DESCRIPTION,
    LANE,
    PRODUCT,
    LaneView,
    asked_of_server,
    build_pretend_product,
    database_of,
    environment_of,
    lane_view,
    logins_on,
    move,
    read_running,
    retire_lane_and_its_data,
    rows_read,
    web_address_of,
    write_row,
)
from tests.website_builds import WEBSITE_A, WEBSITE_B

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]

SITE = "test-bed-site"
SITE_LANE = "maintenance"
SITE_BUILD = WEBSITE_A
BEAT_SECONDS = 0.2


def begin(product: str = PRODUCT, lane: str = LANE) -> tuple[int, dict[str, Any]]:
    return ask_and_wait(f"/lanes/{product}/{lane}/maintenance/begin", {})


def end(product: str = PRODUCT, lane: str = LANE) -> tuple[int, dict[str, Any]]:
    return ask_and_wait(f"/lanes/{product}/{lane}/maintenance/end", {})


def visit(web_address: str, method: str, path: str, body: str | None = None) -> tuple[int, str | None, str | None]:
    connection = scratch_connection()
    try:
        connection.request(method, path, body=body, headers={"Host": web_address})
        response = connection.getresponse()
        response.read()
        return response.status, response.getheader("Retry-After"), response.getheader("Cache-Control")
    finally:
        connection.close()


BACK_SOON = (503, "60", "no-store")


def shows_back_soon(web_address: str) -> bool:
    try:
        return visit(web_address, "GET", "/") == BACK_SOON
    except OSError:
        return False


def ids(database: str, table: str, where: sql.Composable | None = None) -> list[int]:
    query = sql.SQL("SELECT id FROM {} WHERE {} ORDER BY id").format(sql.Identifier(table), where or sql.SQL("true"))
    return [int(line) for line in asked_of_server(database, query.as_string())]


def scratch_time() -> str:
    return on_scratch("date --utc +%Y-%m-%dT%H:%M:%S.%N+00").strip()


def database_accepts_a_connection(network: str) -> bool:
    probe = f"docker run --rm --network {network} postgres:18-alpine pg_isready --host=database --timeout=3"
    return on_scratch(f"{probe} >/dev/null 2>&1; echo exit=$?").strip() == "exit=0"


def states(view: LaneView) -> set[str]:
    databases = [database for data_set in view.data_sets for database in data_set["databases"]]
    return {part["state"] for part in [*view.instances, *view.background_services, *databases]}


def running_containers_of(product: str, lane: str) -> str:
    return on_scratch(f"docker ps --quiet --filter label=launchplane.product={product} --filter label=launchplane.lane={lane}")


def verdict_of(product: str, lane: str) -> dict[str, Any]:
    [verdict] = [each for each in read_running()["lanes"] if (each["product"], each["lane"]) == (product, lane)]
    return verdict


def restart_docker_on_scratch() -> None:
    on_scratch("systemctl restart docker")
    read_running()


@pytest.fixture(scope="module", autouse=True)
def pretend_product() -> Iterator[None]:
    build_pretend_product(BUILD_A, "a")
    build_pretend_product(BUILD_B, "b")
    describe_bed_product(PRODUCT, DESCRIPTION)
    register_bed_website(SITE)
    yield
    retire_lane_and_its_data(LANE)


@pytest.fixture
def ledger() -> Iterator[LaneView]:
    retire_lane_and_its_data(LANE)
    move(BUILD_A)
    yield lane_view()
    retire_lane_and_its_data(LANE)


@pytest.fixture
def site() -> Iterator[str]:
    status, body = move_lane(SITE, SITE_LANE, SITE_BUILD)
    assert status == 200, body
    yield f"{SITE_LANE}.{SITE}.test"
    status, body = retire(SITE, SITE_LANE)
    assert status == 200, body


# It works until it is asked to stop, and then needs ten more seconds to finish and save what it was doing.
JOB = """
import signal, sys, time
sys.path.insert(0, "/")
import app

def note(what):
    with app.connect() as connection:
        connection.execute("INSERT INTO entries (body, build) VALUES (%s, 'job')", (what,))

asked = []
signal.signal(signal.SIGTERM, lambda *_: asked.append(True))
app.create_tables_once_the_database_answers()
note("job began")
while not asked:
    time.sleep(0.1)
note("asked to stop")
time.sleep(10)
note("job finished")
"""


def ended_at(container: str) -> tuple[str, datetime]:
    code, at = on_scratch(f"docker inspect --format '{{{{.State.ExitCode}}}} {{{{.State.FinishedAt}}}}' {container}").split()
    return code, datetime.fromisoformat(at)


@pytest.fixture
def ledger_with_a_job() -> Iterator[LaneView]:
    retire_lane_and_its_data(LANE)
    describe_bed_product(PRODUCT, DESCRIPTION | {"background_service": {"command": ["python", "-c", JOB]}})
    try:
        move(BUILD_A)
        yield lane_view()
        retire_lane_and_its_data(LANE)
    finally:
        describe_bed_product(PRODUCT, DESCRIPTION)


def test_a_job_in_the_middle_of_its_work_finishes_and_saves_it_before_its_web_part_stops(
    ledger_with_a_job: LaneView,
) -> None:
    wait_for(lambda: rows_read() == ["job began"], seconds=30)
    [web], [job] = ledger_with_a_job.instances, ledger_with_a_job.background_services

    status, body = begin()
    assert (status, body["outcome"]) == (200, "in maintenance"), body

    web_ended, job_ended, database_ended = (
        ended_at(name) for name in (web["container"], job["container"], database_of(ledger_with_a_job.data_sets[0]))
    )
    # It ended by itself and was not killed. A job may call its own site, so the web part and the database outlive it.
    assert job_ended[0] == "0"
    assert job_ended[1] < web_ended[1] < database_ended[1]
    assert end()[0] == 200
    assert rows_read()[:3] == ["job began", "asked to stop", "job finished"]


@pytest.mark.studio_only
@pytest.mark.isolated_bed
def test_a_ledger_lane_in_maintenance_takes_no_write_even_across_a_docker_restart_and_comes_out_with_every_row(
    ledger: LaneView,
) -> None:
    database = database_of(ledger.data_sets[0])
    [network] = ledger.data_sets[0]["networks"]
    web_address = web_address_of(LANE)
    write_row("before")
    wait_for(lambda: bool(ids(database, "beats")), seconds=10)
    entries_before, beats_before = ids(database, "entries"), ids(database, "beats")
    assert database_accepts_a_connection(network["name"])

    status, body = begin()
    assert (status, body["outcome"], body["in_maintenance"]) == (200, "in maintenance", True), body
    began = scratch_time()
    assert visit(web_address, "GET", "/rows") == BACK_SOON
    assert visit(web_address, "POST", "/rows", "during") == BACK_SOON
    assert not database_accepts_a_connection(network["name"])
    assert states(lane_view()) == {"stopped"}
    time.sleep(2 * BEAT_SECONDS)

    restart_docker_on_scratch()
    wait_for(lambda: shows_back_soon(web_address), seconds=30)
    assert states(lane_view()) == {"stopped"}
    assert running_containers_of(PRODUCT, LANE) == ""
    verdict = verdict_of(PRODUCT, LANE)
    assert (verdict["in_maintenance"], verdict["problems"]) == (True, [])
    before_the_end = scratch_time()

    status, body = end()
    assert (status, body["outcome"], body["in_maintenance"]) == (200, "ended", False), body
    assert ids(database, "entries") == entries_before
    assert set(beats_before) <= set(ids(database, "beats"))
    during = sql.SQL("at > {} AND at < {}").format(sql.Literal(began), sql.Literal(before_the_end))
    assert ids(database, "beats", during) == []
    write_row("after")
    assert rows_read() == ["before", "after"]
    after = sql.SQL("at > {}").format(sql.Literal(before_the_end))
    wait_for(lambda: bool(ids(database, "beats", after)), seconds=10)
    assert verdict_of(PRODUCT, LANE)["in_maintenance"] is False


def test_a_plain_site_lane_goes_into_maintenance_and_out_and_asking_again_changes_nothing(site: str) -> None:
    first = begin(SITE, SITE_LANE)
    assert (first[0], first[1]["outcome"]) == (200, "in maintenance"), first
    stopped_at = on_scratch(f"docker inspect --format '{{{{.State.FinishedAt}}}}' $({containers_of(SITE, SITE_LANE)})")
    assert begin(SITE, SITE_LANE) == first
    assert on_scratch(f"docker inspect --format '{{{{.State.FinishedAt}}}}' $({containers_of(SITE, SITE_LANE)})") == stopped_at
    assert visit(site, "DELETE", "/any/path") == BACK_SOON
    [entry] = [each for each in read_running()["web_addresses"] if each["web_address"] == site]
    assert (entry["shows_back_soon_page"], entry["answers"]) == (True, False)

    status, body = end(SITE, SITE_LANE)
    assert (status, body["outcome"]) == (200, "ended"), body
    assert visit(site, "GET", "/")[0] == 200
    status, body = end(SITE, SITE_LANE)
    assert (status, body["outcome"]) == (200, "not in maintenance"), body


def containers_of(product: str, lane: str) -> str:
    return f"docker ps --all --quiet --filter label=launchplane.product={product} --filter label=launchplane.lane={lane}"


def test_a_move_is_refused_while_the_lane_is_in_maintenance_and_retiring_it_still_works(site: str) -> None:
    begin(SITE, SITE_LANE)
    status, body = move_lane(SITE, SITE_LANE, WEBSITE_B)
    assert status == 503, body
    assert "End maintenance first" in body["error"]
    assert running_containers_of(SITE, SITE_LANE) == ""
    status, body = retire(SITE, SITE_LANE)
    assert (status, body["outcome"], body["route_removed_to_container"]) == (200, "retired", "launchplane-back-soon"), body
    assert visit(site, "GET", "/")[0] == 404


def test_a_part_that_crashes_is_started_again_by_docker(ledger: LaneView) -> None:
    web = ledger.receiving()["container"]
    on_scratch(f"kill -KILL $(docker inspect --format '{{{{.State.Pid}}}}' {web})")

    def restarted_and_serving() -> bool:
        restarts = int(on_scratch(f"docker inspect --format '{{{{.RestartCount}}}}' {web}"))
        assert restarts <= 1, restarts
        return restarts == 1 and visit(web_address_of(LANE), "GET", "/")[0] == 200

    wait_for(restarted_and_serving, seconds=60)


def stopped(parts: list[dict[str, Any]]) -> bool:
    return bool(parts) and all(part["state"] == "stopped" for part in parts)


BEGIN_POINTS: dict[str, str] = {
    "the web address shows the back soon page": "route",
    "the background service has stopped": "background_services",
    "the web part has stopped": "instances",
}
END_POINTS: dict[str, Callable[[], bool]] = {
    "the database runs again": lambda: not stopped(lane_view().data_sets[0]["databases"]),
    "the web part runs again": lambda: not stopped(lane_view().instances),
    "the web address is switched back": lambda: not shows_back_soon(web_address_of(LANE)),
}


@pytest.mark.parametrize("part", BEGIN_POINTS.values(), ids=BEGIN_POINTS.keys())
def test_beginning_maintenance_killed_at_this_point_is_finished_by_asking_again(ledger: LaneView, part: str) -> None:
    write_row("before the kill")
    address = web_address_of(LANE)
    if part == "route":
        hook, target = "after.proxy.edit", address
    elif part == "background_services":
        hook, target = "after.host.stop_part", ledger.background_services[0]["container"]
    else:
        hook, target = "before.host.stop_database", database_of(ledger.data_sets[0])
    with launchplane_held():
        hold(f"{hook}?only={target}")
        status, request = ask(f"/lanes/{PRODUCT}/{LANE}/maintenance/begin", {})
        assert status == 202, request
        wait_until_stopped_at(hook)
        if part == "route":
            wait_for(lambda: shows_back_soon(address), seconds=30)
        else:
            stopped_part = target if part == "background_services" else ledger.instances[0]["container"]
            assert on_scratch(f"docker inspect --format '{{{{.State.Running}}}}' {stopped_part}").strip() == "false"
        kill_held_launchplane()
    status, body = begin()
    assert (status, body["outcome"]) == (200, "in maintenance"), body
    assert states(lane_view()) == {"stopped"}
    assert shows_back_soon(web_address_of(LANE))
    assert end()[0] == 200
    assert rows_read() == ["before the kill"]


@pytest.mark.usefixtures("ledger")
@pytest.mark.parametrize("point", END_POINTS.values(), ids=END_POINTS.keys())
def test_ending_maintenance_killed_at_this_point_is_finished_by_asking_again(point: Callable[[], bool]) -> None:
    write_row("before the kill")
    assert begin()[0] == 200
    kill_once(end, point)
    status, body = end()
    assert (status, body["outcome"]) in {(200, "ended"), (200, "not in maintenance")}, body
    assert states(lane_view()) == {"running"}
    verdict = verdict_of(PRODUCT, LANE)
    assert (verdict["in_maintenance"], verdict["problems"], verdict["left_unfinished"]) == (False, [], [])
    assert rows_read() == ["before the kill"]


def test_a_stopped_proxy_makes_maintenance_unconfirmed_until_begin_restarts_it(
    site: str,
) -> None:
    begin(SITE, SITE_LANE)
    on_scratch("docker stop launchplane-proxy")
    try:
        verdict = verdict_of(SITE, SITE_LANE)
        [entry] = [each for each in read_running()["web_addresses"] if each["web_address"] == site]
    finally:
        status, body = begin(SITE, SITE_LANE)
    assert (verdict["condition"], verdict["in_maintenance"]) == ("unfinished", False)
    assert ["The proxy is not running" in said for said in (*verdict["left_unfinished"], entry["error"])] == [True, True]
    assert (status, body["outcome"], verdict_of(SITE, SITE_LANE)["condition"]) == (200, "in maintenance", "in maintenance")


def test_ending_maintenance_removes_a_login_no_container_holds_so_asking_again_answers_over_nothing_left(ledger: LaneView) -> None:
    [data_set] = ledger.data_sets
    own = environment_of(ledger.receiving()["container"])["PGUSER"]
    asked_of_server(database_of(data_set), "CREATE ROLE i_left_by_a_failed_start LOGIN IN ROLE app")
    assert begin()[0] == 200
    first, again = end(), end()
    assert [(status, body["outcome"]) for status, body in (first, again)] == [(200, "ended"), (200, "not in maintenance")]
    assert (logins_on(data_set), verdict_of(PRODUCT, LANE)["condition"]) == ([own], "good")


@pytest.mark.parametrize("point", ["after.proxy.edit", "after.container.remove", "after.host.delete_data_set"])
def test_retirement_recovers_the_gone_route_parts_and_pair_after_a_lost_reply(ledger: LaneView, point: str) -> None:
    [pair] = ledger.data_sets
    target = ledger.receiving()["container"]
    retired = {target, *(part["container"] for part in ledger.background_services)}
    with launchplane_held():
        if point == "after.container.remove":
            [web_id] = on_scratch(f"docker ps -q --filter 'name=^/{target}$'").split()
            hold(f"{point}?only={web_id}")
        else:
            hold(point)
        status, job = ask(f"/lanes/{PRODUCT}/{LANE}/retire", {"delete_data_set": pair["data_set"]})
        assert status == 202, job
        wait_until_stopped_at(point)
        if point == "after.host.delete_data_set":
            assert not lane_view().data_sets
        else:
            wait_for(lambda: visit(web_address_of(LANE), "GET", "/")[0] == 404, seconds=30)
        kill_held_launchplane()
        let_go()
        ended = request_ended(job["id"])
    assert ended["stands"] == "done", ended["error"]
    assert set(ended["answer"]["retired_containers"]) == retired
    if point == "after.container.remove":
        assert any("remove " in line for line in ended["answer"]["not_answered"])
    assert ended["answer"]["route_removed_to_container"] == target
    assert (ended["answer"]["deleted_data_set"], ended["answer"]["kept_data_sets"]) == (pair["data_set"], [])
    assert not lane_view().data_sets
    sys.stdout.write(
        f"{point}: route to {target} gone, {len(retired)} lane parts gone, {pair['data_set']} deleted, no sets remain.\n"
    )


def test_inventory_waits_for_route_delivery_and_stopped_writers_before_reporting_maintenance(ledger: LaneView) -> None:
    address = web_address_of(LANE)
    with launchplane_held():
        hold("proxy-delivery")
        hold("after.proxy.edit")
        status, job = ask(f"/lanes/{PRODUCT}/{LANE}/maintenance/begin", {})
        assert status == 202, job
        wait_until_stopped_at("after.proxy.edit")
        assert visit(address, "GET", "/")[0] == 200
        write_row("while entry was pending")
        before_load = verdict_of(PRODUCT, LANE)
        let_go("proxy-delivery")
        wait_for(lambda: shows_back_soon(address), seconds=30)
        database = database_of(ledger.data_sets[0])
        before = ids(database, "beats")
        wait_for(lambda: len(ids(database, "beats")) > len(before), seconds=10)
        before_stop = verdict_of(PRODUCT, LANE)
        let_go()
        assert request_ended(job["id"])["stands"] == "done"
    for observation in (before_load, before_stop):
        assert (observation["in_maintenance"], observation["in_maintenance_since"], observation["condition"]) == (
            False,
            None,
            "entering maintenance",
        )
    assert verdict_of(PRODUCT, LANE)["in_maintenance"] is True
    assert end()[0] == 200
    assert rows_read() == ["while entry was pending"]
    sys.stdout.write("Old route serving, then back soon with a live writer: both entering. All writers stopped: in maintenance.\n")
