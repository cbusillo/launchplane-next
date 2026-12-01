import os
from collections.abc import Iterator
from functools import partial
from typing import Any
from uuid import uuid4

import pytest

from launchplane.proxy import PROXY_NAME, instance_url, route_file_of, route_text
from tests.bed import (
    ask,
    describe_bed_product,
    kill_launchplane,
    move_lane,
    needs_test_bed,
    odoo_shell,
    on_scratch,
    read_running,
    register_bed_website,
    request_ended,
    request_loop,
    retire,
    server_answering,
    wait_for,
)
from tests.website_builds import WEBSITE_A, WEBSITE_B

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]

PRODUCT = "odoo-bed-site" if os.getenv("LAUNCHPLANE_CONTROL_CONTAINER") else "test-bed-site"
LANE = "testing"
NAME = f"{LANE}.{PRODUCT}.test"
BUILD_A = WEBSITE_A
BUILD_B = WEBSITE_B
BUILD_C = "hashicorp/http-echo:1.0"
ANSWER_A = "nginx/1.30.6"
ANSWER_B = "nginx/1.31.8"
VISIT = partial(server_answering, NAME)


def write_route_without_launchplane_keeping_every_loaded_route(copy_name: str) -> None:
    written = route_file_of(NAME)
    staged = f"{written}.next"
    on_scratch(f"docker exec -i {PROXY_NAME} sh -c 'cat > {staged} && mv {staged} {written}'", given=route_text(NAME, copy_name))


def lane_copies() -> dict[str, dict[str, Any]]:
    return {copy["build"]: copy for copy in read_running()["instances"] if (copy["product"], copy["lane"]) == (PRODUCT, LANE)}


def lane_name_answer() -> dict[str, Any]:
    return next(entry for entry in read_running()["web_addresses"] if entry["web_address"] == NAME)


def serving_builds() -> list[str]:
    return [build for build, copy in lane_copies().items() if copy["receives_visitors_for"] == NAME]


# Of this lane: another lane of the product on the same build must not pass for it.
def copy_of_build_b_is_on_scratch() -> bool:
    of_the_lane = f"--filter label=launchplane.product={PRODUCT} --filter label=launchplane.lane={LANE}"
    return bool(on_scratch(f"docker ps --quiet {of_the_lane} --filter label=launchplane.build={BUILD_B}"))


def copy_of_build_b_answers_the_proxy() -> bool:
    container = lane_copies()[BUILD_B]["container"]
    return on_scratch(f"docker exec {PROXY_NAME} wget -q -O /dev/null -T 2 {instance_url(container)}/ && echo yes || true") != ""


def leave_candidate_b_on_scratch() -> None:
    name = f"{PRODUCT}-{LANE}-{uuid4().hex[:12]}"
    on_scratch(
        f"docker run -d --name {name} --network launchplane-lanes --restart unless-stopped "
        f"--label launchplane.product={PRODUCT} --label launchplane.lane={LANE} --label launchplane.build={BUILD_B} {BUILD_B}"
    )


def move(build: str, product: str = PRODUCT, lane: str = LANE) -> tuple[int, dict[str, Any]]:
    return move_lane(product, lane, build)


def ensure_lane_serves_a() -> None:
    status, body = move(BUILD_A)
    assert status == 200, body


@pytest.fixture(scope="module", autouse=True)
def websites() -> None:
    for product in (PRODUCT, "test-bed-x-y", "test-bed-x"):
        register_bed_website(product)


@pytest.fixture
def lane_serving_a() -> Iterator[None]:
    ensure_lane_serves_a()
    yield
    ensure_lane_serves_a()


@pytest.mark.usefixtures("lane_serving_a")
def test_moving_to_a_new_build_switches_the_name_without_failing_a_request() -> None:
    with request_loop(VISIT) as loop:
        status, body = move(BUILD_B)
    assert (status, body["outcome"]) == (200, "switched"), body
    assert loop.failures == []
    assert loop.answers_in_order() == [ANSWER_A, ANSWER_B]
    assert list(lane_copies()) == [BUILD_B]
    assert serving_builds() == [BUILD_B]


@pytest.mark.usefixtures("lane_serving_a")
def test_a_serving_copy_stopped_by_hand_shows_stopped_and_its_name_answers_nothing() -> None:
    assert lane_name_answer()["answers"] is True
    copy_name = lane_copies()[BUILD_A]["container"]
    on_scratch(f"docker stop --time 1 {copy_name}")
    assert lane_copies()[BUILD_A]["state"] == "stopped"
    entry = lane_name_answer()
    assert (entry["answers"], entry["sends_to_container"]) == (False, copy_name)
    assert "502" in entry["error"]


@pytest.mark.usefixtures("lane_serving_a")
def test_asking_for_a_finished_move_again_changes_nothing() -> None:
    move(BUILD_B)
    before = lane_copies()
    status, body = move(BUILD_B)
    assert (status, body["outcome"]) == (200, "unchanged"), body
    assert lane_copies() == before


@pytest.mark.usefixtures("lane_serving_a")
def test_a_build_that_fails_its_check_switches_nothing_and_leaves_no_copy() -> None:
    with request_loop(VISIT) as loop:
        status, body = move(BUILD_C)
    assert (status, body["outcome"]) == (422, "check failed"), body
    assert "Connection refused" in body["error"]
    assert loop.failures == []
    assert loop.answers_in_order() == [ANSWER_A]
    assert list(lane_copies()) == [BUILD_A]


@pytest.mark.usefixtures("lane_serving_a")
def test_a_move_killed_before_the_switch_is_taken_up_again_and_finished_with_nobody_asking() -> None:
    with request_loop(VISIT) as loop:
        status, asked = ask(f"/lanes/{PRODUCT}/{LANE}/move", {"build": BUILD_B})
        assert status == 202, asked
        wait_for(copy_of_build_b_is_on_scratch, seconds=30)
        kill_launchplane()
        request = request_ended(asked["id"])
    assert (request["stands"], request["answer"]["outcome"]) == ("done", "switched"), request
    assert [attempt["ended"] for attempt in request["attempts"]] == ["interrupted", "done"]
    assert loop.failures == []
    assert loop.answers_in_order() == [ANSWER_A, ANSWER_B]
    assert list(lane_copies()) == [BUILD_B]


@pytest.mark.usefixtures("lane_serving_a")
def test_an_unrouted_candidate_left_on_the_host_can_be_finished_by_asking_for_its_build() -> None:
    with request_loop(VISIT) as loop:
        leave_candidate_b_on_scratch()
        assert sorted(lane_copies()) == [BUILD_A, BUILD_B]
        assert serving_builds() == [BUILD_A]
        status, body = move(BUILD_B)
    assert (status, body["outcome"]) == (200, "switched"), body
    assert loop.failures == []
    assert loop.answers_in_order() == [ANSWER_A, ANSWER_B]
    assert list(lane_copies()) == [BUILD_B]


@pytest.mark.usefixtures("lane_serving_a")
def test_asking_for_the_serving_build_removes_a_leftover_candidate_without_interrupting_visitors() -> None:
    with request_loop(VISIT) as loop:
        leave_candidate_b_on_scratch()
        status, body = move(BUILD_A)
    assert (status, body["outcome"], [each.split()[0] for each in body["did"]]) == (200, "repaired", ["stop", "remove"]), body
    assert loop.failures == []
    assert loop.answers_in_order() == [ANSWER_A]
    assert list(lane_copies()) == [BUILD_A]


@pytest.mark.usefixtures("lane_serving_a")
def test_a_route_written_but_not_yet_loaded_when_launchplane_asks_is_waited_for_not_deleted() -> None:
    with request_loop(VISIT) as loop:
        leave_candidate_b_on_scratch()
        wait_for(copy_of_build_b_answers_the_proxy, seconds=30)
        write_route_without_launchplane_keeping_every_loaded_route(lane_copies()[BUILD_B]["container"])
        status, body = move(BUILD_A)
    assert (status, body["outcome"]) == (200, "switched"), body
    assert loop.failures == []
    assert list(lane_copies()) == [BUILD_A]
    assert serving_builds() == [BUILD_A]


def test_two_lanes_whose_product_and_lane_join_to_the_same_text_each_keep_their_own_copy() -> None:
    lanes = [("test-bed-x-y", "z"), ("test-bed-x", "y-z")]
    try:
        for product, lane in lanes:
            status, body = move(BUILD_A, product, lane)
            assert (status, body["outcome"]) == (200, "switched"), body
        instances = read_running()["instances"]
        serving_copies = {(copy["product"], copy["lane"]): copy["receives_visitors_for"] for copy in instances}
        assert {lane: serving_copies.get(lane) for lane in lanes} == {
            (product, lane): f"{lane}.{product}.test" for product, lane in lanes
        }
    finally:
        for product, lane in lanes:
            status, body = retire(product, lane)
            assert status == 200, body


@pytest.mark.skipif(not os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"), reason="needs product descriptions in Odoo")
@pytest.mark.usefixtures("lane_serving_a")
def test_a_malformed_product_description_keeps_the_other_lanes_host_status_visible() -> None:
    peer = "odoo-bed-description"
    register_bed_website(peer)
    try:
        assert move(BUILD_A, peer, LANE)[0] == 200
        lookup = f'product = env["launchplane.product"].search([("name", "=", {peer!r})])'
        corrupt = """from json import dumps
env.cr.execute("UPDATE launchplane_product SET description = %s::jsonb WHERE id = %s",
               (dumps({"health_path": "missing-slash"}), product.id))
env.cr.commit()
"""
        odoo_shell("\n".join((lookup, corrupt)))
        running = read_running()
        lanes = {(row["product"], row["lane"]): row for row in running["lanes"]}
        assert any("description" in problem for problem in lanes[peer, LANE]["problems"])
        assert lanes[PRODUCT, LANE]["condition"] == "good"
        assert VISIT() == ANSWER_A
    finally:
        describe_bed_product(peer, {})
        assert retire(peer, LANE)[0] == 200
