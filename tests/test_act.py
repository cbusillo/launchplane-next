from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import chain, repeat
from threading import Event as Signal
from typing import Any, Final, cast
from unittest.mock import Mock, patch

import pytest
from docker.errors import APIError
from requests import Request, Response

from launchplane.act import MOST_STEPS, CouldNotPutBack, Lanes, RefreshWaiting, Stopped, Waiting
from launchplane.container_host import ContainerHost, Lane
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, NoAnswer
from launchplane.gate import Answer as GateAnswer
from launchplane.gate import GateError, Verdict
from launchplane.instance import (
    BACK_SOON,
    InstanceState,
    LaneBuild,
    LoadedRoute,
    OnHost,
    ProxySeen,
    RouteStatus,
    background_service_container_of,
)
from launchplane.judge import Condition, Work
from launchplane.product import Product, ProductError
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import Asked, Attempt, Event, Kept, Stands
from launchplane.steps import Command, MaintenanceOutcome, MoveResult, Outcome, Retire, RetireOutcome
from launchplane.telling import NOBODY, Witness
from launchplane.worker import UNANSWERED, Worker, previous_commands
from tests.pretend_host import (
    EARLIER,
    GENERATION,
    NOT_LAUNCHPLANES_ROUTE,
    SINCE,
    WEB_ADDRESS,
    WITH_DATA,
    LaunchplaneKilled,
    PretendHost,
    PretendProxy,
    lanes_on,
    numbered_names,
)

BUILD_A = LaneBuild(product="site", lane="testing", build="site:a")
BUILD_B = LaneBuild(product="site", lane="testing", build="site:b")
MOVE_B = Asked(product="site", lane="testing", work=Work.MOVE, build="site:b")


def lanes_serving(build: LaneBuild, container: str) -> tuple[Lanes, PretendProxy]:
    proxy = PretendProxy(PretendHost())
    proxy.host.place(build, container)
    proxy.route(WEB_ADDRESS, container)
    return Lanes(proxy.host, proxy, name_fresh=numbered_names()), proxy


def test_a_move_reads_again_after_each_step_and_switches_in_order() -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    result = lanes.move(BUILD_B, GENERATION, 1)
    new = result.container_receiving_visitors
    assert proxy.host.actions == [f"start {new}", f"check {new}/", f"route {new}", "retire a"]
    assert (result.outcome, list(proxy.host.instances)) == (Outcome.SWITCHED, [new])


def test_a_move_reads_what_is_serving_after_the_fetch_before_starting_a_candidate() -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    proxy.host.prepare_build = lambda target: proxy.host.place(target, "a")
    result = lanes.move(BUILD_B, GENERATION, 1)
    assert (result.outcome, result.container_receiving_visitors, proxy.host.actions) == (Outcome.UNCHANGED, "a", [])


def test_an_instance_that_stops_while_its_route_is_awaited_is_replaced() -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    proxy.host.place(BUILD_B, "b")
    proxy.written[WEB_ADDRESS] = "b"
    proxy.while_awaiting = lambda: proxy.host.place(BUILD_B, "b", InstanceState.STOPPED)
    result = lanes.move(BUILD_B, GENERATION, 1)
    assert result.outcome == Outcome.SWITCHED
    assert [(instance.container, instance.state) for instance in proxy.host.instances.values()] == [
        (result.container_receiving_visitors, InstanceState.RUNNING)
    ]
    assert proxy.written[WEB_ADDRESS] == result.container_receiving_visitors


def test_a_failed_check_is_answered_as_check_failed_with_the_log_and_the_instance_removed() -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    proxy.failing.add("site-testing-0")
    result = lanes.move(BUILD_B, GENERATION, 1)
    assert (result.outcome, result.container_receiving_visitors) == (Outcome.CHECK_FAILED, "a")
    assert result.error is not None
    assert "Connection refused" in result.error
    assert "site:b listening on :5678" in result.error
    assert proxy.host.actions == ["start site-testing-0", "check site-testing-0/", "retire site-testing-0"]
    assert proxy.written == {WEB_ADDRESS: "a"}


def test_a_move_to_the_serving_build_does_not_answer_success_over_a_web_address_the_status_call_finds_not_answering() -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    proxy.not_answering[WEB_ADDRESS] = "HTTP/1.1 500 Internal Server Error"
    [said_by_the_status_call] = [finding.sentence for judged in lanes.read_status().lanes for finding in judged.findings]
    with pytest.raises(Stopped) as stopped:
        lanes.move(BUILD_A, GENERATION, 1)
    assert said_by_the_status_call in str(stopped.value)
    assert proxy.host.actions == []


def test_the_first_move_starts_the_proxy_then_moves() -> None:
    proxy = PretendProxy(PretendHost(), running=False)
    result = Lanes(proxy.host, proxy, name_fresh=numbered_names()).move(BUILD_B, GENERATION, 1)
    assert proxy.host.actions[0] == "start proxy"
    assert result.outcome == Outcome.SWITCHED


@pytest.mark.parametrize("ask", ["fence", "abandon"])
def test_a_stopped_proxy_is_started_before_the_gate_is_asked_anything_for_a_move(ask: str) -> None:
    proxy = PretendProxy(PretendHost(), running=False)
    lanes = Lanes(proxy.host, proxy)
    asked = {
        "fence": lambda: lanes.fence("site", "testing", GENERATION, 1),
        "abandon": lambda: lanes.abandon("site", "testing", GENERATION),
    }
    asked[ask]()
    assert (proxy.host.actions, proxy.running) == (["start proxy"], True)


def test_a_proxy_that_never_runs_stops_the_move_with_an_error_not_a_loop() -> None:
    proxy = PretendProxy(PretendHost(), running=False, starts=False)
    with pytest.raises(GateError, match="not running"):
        Lanes(proxy.host, proxy).move(BUILD_B, GENERATION, 1)
    assert proxy.host.instances == {}


def test_retiring_removes_the_route_before_any_instance() -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    result = lanes.retire("site", "testing")
    assert proxy.host.actions == ["unroute", "retire a"]
    assert (result.outcome, result.route_removed_to_container) == (RetireOutcome.RETIRED, "a")


def test_a_retire_that_finishes_on_its_last_allowed_step_answers_retired_not_stopped() -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    for number in range(MOST_STEPS - 3):
        proxy.host.place(BUILD_A, f"b{number:02}")
    result = lanes.retire("site", "testing")
    assert len(proxy.host.actions) == MOST_STEPS - 1
    assert (result.outcome, proxy.host.instances) == (RetireOutcome.RETIRED, {})


def lane_brought_up_with_a() -> PretendProxy:
    proxy = PretendProxy(PretendHost())
    lanes_on(proxy).move(BUILD_A, EARLIER, 1)
    proxy.host.actions.clear()
    return proxy


def test_a_lane_with_data_is_brought_up_data_set_first_and_background_service_last() -> None:
    proxy = PretendProxy(PretendHost())
    result = lanes_on(proxy).move(BUILD_A, GENERATION, 1)
    new = proxy.written[WEB_ADDRESS]
    assert (result.outcome, result.data_set) == (Outcome.SWITCHED, "data-1")
    assert proxy.host.actions == [
        "network data-1",
        "volume data-1",
        "database data-1 on network-data-1 and volume-data-1 from postgres:18",
        "await database-data-1",
        f"start {new}",
        f"check {new}/health",
        f"route {new}",
        f"start background service {new} on network-data-1 with work",
        f"await background service {background_service_container_of(new)}",
    ]


def test_a_release_keeps_the_data_set_and_stops_the_old_background_service_before_the_new_one_starts() -> None:
    proxy = lane_brought_up_with_a()
    old = proxy.written[WEB_ADDRESS]
    result = lanes_on(proxy).move(BUILD_B, GENERATION, 1)
    new = proxy.written[WEB_ADDRESS]
    assert proxy.host.actions == [
        f"start {new}",
        f"check {new}/health",
        f"route {new}",
        f"retire {background_service_container_of(old)}",
        f"start background service {new} on network-data-1 with work",
        f"await background service {background_service_container_of(new)}",
        f"retire {old}",
    ]
    assert result.data_set == "data-1"
    assert proxy.host.most_background_services_running == 1


def test_retiring_a_lane_with_data_stops_its_background_service_first_and_keeps_the_data_set_unless_named() -> None:
    proxy = lane_brought_up_with_a()
    instance = proxy.written[WEB_ADDRESS]
    kept = lanes_on(proxy).retire("site", "testing")
    assert proxy.host.actions == ["unroute", f"retire {background_service_container_of(instance)}", f"retire {instance}"]
    assert (kept.deleted_data_set, kept.kept_data_sets) == (None, ["data-1"])
    deleted = lanes_on(proxy).retire("site", "testing", delete_data_set="data-1")
    assert (deleted.outcome, deleted.deleted_data_set, deleted.kept_data_sets) == (RetireOutcome.DELETED, "data-1", [])


NOT_LAUNCHPLANES: dict[str, Callable[[Lanes], object]] = {
    "a retire naming the data set": lambda lanes: lanes.retire("site", "testing", delete_data_set="data-1"),
    "beginning maintenance": lambda lanes: lanes.begin_maintenance("site", "testing"),
    "ending maintenance": lambda lanes: lanes.end_maintenance("site", "testing"),
}


@pytest.mark.parametrize("call", NOT_LAUNCHPLANES.values(), ids=NOT_LAUNCHPLANES.keys())
def test_a_routes_file_that_is_not_launchplanes_with_no_loaded_route_stops_the_call_and_the_instance_and_volume_survive(
    call: Callable[[Lanes], object],
) -> None:
    proxy = lane_brought_up_with_a()
    instance = proxy.written.pop(WEB_ADDRESS)
    proxy.loaded.clear()
    proxy.unread[WEB_ADDRESS] = NOT_LAUNCHPLANES_ROUTE
    proxy.host.actions.clear()
    with pytest.raises(Stopped, match="not the route Launchplane writes"):
        call(lanes_on(proxy))
    assert (proxy.host.actions, list(proxy.host.instances), proxy.host.data_sets["data-1"].volumes) == (
        [],
        [instance],
        ("volume-data-1",),
    )


TAKES_A_DATABASE_AWAY: dict[str, Callable[[Lanes], object]] = {
    "a retire naming the data set": lambda lanes: lanes.retire("site", "testing", delete_data_set="data-1"),
    "beginning maintenance": lambda lanes: lanes.begin_maintenance("site", "testing"),
}


@pytest.mark.parametrize("call", TAKES_A_DATABASE_AWAY.values(), ids=TAKES_A_DATABASE_AWAY.keys())
def test_no_database_is_stopped_or_removed_while_a_loaded_route_names_it(call: Callable[[Lanes], object]) -> None:
    proxy = lane_brought_up_with_a()
    proxy.route("elsewhere.site.test", "database-data-1")
    with pytest.raises(Waiting, match="The proxy sends the visitors of elsewhere"):
        call(lanes_on(proxy))
    [database] = proxy.host.data_sets["data-1"].databases
    assert database.state == InstanceState.RUNNING


def test_nothing_is_stopped_or_removed_while_the_proxy_has_two_routes_for_one_web_address() -> None:
    proxy = lane_brought_up_with_a()
    instance = proxy.written[WEB_ADDRESS]
    proxy.route_twice("elsewhere.site.test", "one", "another")
    with pytest.raises(Waiting, match=r"Where the proxy sends elsewhere\.site\.test has 2 answers"):
        lanes_on(proxy).retire("site", "testing")
    assert instance in proxy.host.instances


def test_a_login_left_by_a_call_killed_after_its_container_went_is_removed_by_the_next_move_and_the_next_retire() -> None:
    proxy = lane_brought_up_with_a()
    proxy.host.actions.clear()
    proxy.host.change_database("database-data-1", unheld_logins=("i_left",))
    moved = lanes_on(proxy).move(BUILD_A, GENERATION, 1)
    proxy.host.change_database("database-data-1", unheld_logins=("i_left_again",))
    retired = lanes_on(proxy).retire("site", "testing")
    assert (moved.data_set, proxy.host.actions[0], proxy.host.actions[-1]) == (
        "data-1",
        "remove logins from database-data-1",
        "remove logins from database-data-1",
    )
    assert (retired.kept_data_sets, [each.unheld_logins for each in proxy.host.data_sets["data-1"].databases]) == (["data-1"], [()])
    assert proxy.host.logins_sent[-2:] == ["remove i_left", "remove i_left_again"]


def test_naming_a_data_set_of_another_lane_deletes_nothing() -> None:
    proxy = lane_brought_up_with_a()
    result = lanes_on(proxy).retire("site", "other", delete_data_set="data-1")
    assert (result.outcome, result.deleted_data_set) == (RetireOutcome.UNCHANGED, None)
    assert list(proxy.host.data_sets) == ["data-1"]


def test_a_retry_after_a_crash_before_the_background_service_was_watched_watches_it() -> None:
    proxy = lane_brought_up_with_a()
    background_service = next(iter(proxy.host.background_services))
    proxy.host.background_services[background_service] = proxy.host.background_services[background_service].model_copy(
        update={"running_for_seconds": 0.5}
    )
    result = lanes_on(proxy).move(BUILD_A, GENERATION, 1)
    assert proxy.host.actions == [f"await background service {background_service}"]
    assert result.outcome == Outcome.UNCHANGED


def problems_by_lane(lanes: Lanes) -> dict[tuple[str, str], list[str]]:
    return {
        (judged.lane.product, judged.lane.lane): [finding.sentence for finding in judged.findings]
        for judged in lanes.read_status().lanes
    }


def test_every_lane_is_judged_for_the_status_call_even_one_whose_description_cannot_be_read() -> None:
    proxy = lane_brought_up_with_a()
    serving = proxy.written[WEB_ADDRESS]
    proxy.host.place(LaneBuild(product="broken", lane="testing", build="broken:a"), "broken-1")
    proxy.host.attach(serving, "bridge", quiet=False)

    def read_product(product: str) -> Product:
        if product == "broken":
            raise ProductError("The description of broken is not one Launchplane reads.")
        return WITH_DATA

    assert problems_by_lane(Lanes(proxy.host, proxy, read_product=read_product)) == {
        ("broken", "testing"): ["The description of broken is not one Launchplane reads.", "No instance receives visitors"],
        ("site", "testing"): [
            f"The instance {serving} is attached to bridge, which it must not be",
            f"The instance {serving} can reach out through bridge",
        ],
    }


def test_the_status_call_reads_every_lane_once_and_a_call_reads_only_its_own_lane() -> None:
    proxy = lane_brought_up_with_a()
    proxy.host.place(LaneBuild(product="broken", lane="other", build="broken:a"), "broken-1")
    proxy.host.lanes_read.clear()
    lanes_on(proxy).read_status()
    lanes_on(proxy).move(BUILD_A, GENERATION, 1)
    assert proxy.host.lanes_read == [None, ("site", "testing")]


def test_a_proxy_failure_is_told_only_once_the_containers_and_their_secrets_are_read() -> None:
    proxy = lane_brought_up_with_a()
    proxy_failed = Signal()
    seen: list[str] = []

    def fail_at_once() -> ProxySeen:
        proxy_failed.set()
        raise ProxyError("The proxy said password")

    def read_slowly(_lane: object) -> OnHost:
        assert proxy_failed.wait(timeout=5)
        seen.append("password")
        return OnHost([], [], [])

    with (
        patch.object(proxy, "read", side_effect=fail_at_once),
        patch.object(proxy.host, "read", side_effect=read_slowly),
        pytest.raises(ProxyError),
    ):
        lanes_on(proxy).read_status()
    assert seen == ["password"]


def test_ending_maintenance_on_a_lane_not_in_maintenance_reads_no_container_at_all() -> None:
    proxy = lane_brought_up_with_a()
    proxy.host.lanes_read.clear()
    result = lanes_on(proxy).end_maintenance("site", "testing")
    assert (result.outcome, proxy.host.lanes_read) == (MaintenanceOutcome.NOT_IN_MAINTENANCE, [])


def test_ending_maintenance_checks_the_loaded_route_after_a_stopped_proxy_restarts() -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    proxy.running = False
    result = lanes.end_maintenance("site", "testing")
    assert result.outcome is MaintenanceOutcome.NOT_IN_MAINTENANCE
    assert proxy.host.actions == ["start proxy"]
    assert proxy.read().route_of(WEB_ADDRESS).sends_visitors_to == "a"


def test_a_stopped_proxy_leaves_the_visitor_check_unread_before_retiring_a_part() -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    proxy.running = False
    with pytest.raises(Waiting, match="Loaded routes could not be read"):
        lanes.refuse_to_take_from_visitors(Retire("a"))


WORKING = Kept(
    **MOVE_B.model_dump(),
    id=1,
    generation=GENERATION,
    asked_by="the address 192.0.2.1",
    asked_at=SINCE,
    stands=Stands.WORKING,
    ended_at=None,
    answer=None,
    error=None,
    attempts=[],
    events=[],
)


def switch_worker(lanes: Lanes) -> tuple[Worker, Mock]:
    record = Mock()
    record.about_to.return_value = 1
    record.read.return_value = WORKING
    record.cancel_asked.return_value = False
    return Worker(record, lanes, Mock(secrets_seen=Mock(return_value=frozenset()))), record


def test_a_refused_exec_start_is_still_a_confirmed_refusal() -> None:
    client = Mock()
    client.api.exec_create.return_value = {"Id": "switch"}
    response = Response()
    response.status_code = 403
    response.request = Request("POST", "https://docker.example/exec/switch/start").prepare()
    client.api.exec_start.side_effect = APIError("Not allowed", response=response)
    host = ContainerHost(client, "fixture", restricted=True)
    with pytest.raises(ContainerHostRefused):
        TraefikProxy(host).switch(WEB_ADDRESS, GENERATION, 1, "b")


@pytest.mark.parametrize("lost", ["socket", "exit_code"])
def test_a_lost_docker_result_after_the_switch_is_reconciled_without_a_second_switch(lost: str) -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    worker, record = switch_worker(lanes)
    client = Mock()
    switch = proxy.switch
    transport = TraefikProxy(ContainerHost(client, "fixture", restricted=True))
    client.api.exec_create.return_value = {"Id": "switch"}
    if lost == "socket":
        client.api.exec_start.side_effect = ConnectionResetError
    else:
        response = Response()
        response.status_code = 404
        response.request = Request("GET", "https://docker.example/exec/switch/json").prepare()
        client.api.exec_inspect.side_effect = APIError("No such exec", response=response)

    def lose_reply(address: str, generation: str, attempt: int, candidate: str, port: int, **_options: object) -> GateAnswer:
        switch(address, generation, attempt, candidate, port)
        return transport.switch(address, generation, attempt, candidate, port)

    with patch.object(proxy, "switch", side_effect=lose_reply) as switched:
        by = worker.witness_of(WORKING, 1, lambda: True, again=False)
        worker.ended_or_left_open(WORKING, 1, by, again=False)
        record.end.assert_not_called()
        record.leave_open.assert_called_once()
        did, sent = record.about_to.call_args.args[1:]
        _, line, outcome, error = record.complete.call_args.args
        assert outcome.made is None and error
        first = Attempt(id=1, number=1, began_at=SINCE, ended_at=SINCE, ended="unfinished")
        event = Event(id=line, at=SINCE, attempt=1, did=did, action=sent, outcome=outcome, error=error)
        record.read.return_value = WORKING.model_copy(update={"events": [event], "attempts": [first]})
        by = worker.witness_of(WORKING, 2, lambda: True, again=True)
        worker.ended_or_left_open(WORKING, 2, by, again=True)
        switched.assert_called_once()
    assert any(reply.args[1] == event.id and reply.args[2].read_back_at for reply in record.complete.call_args_list)
    assert record.end.call_args.args[1] is Stands.DONE
    assert record.end.call_args.kwargs["decided"] is Verdict.COMMITTED
    assert event.action is not None and proxy.loaded_to(WEB_ADDRESS) == event.action.to


SILENT: Final = NoAnswer("Removing the earlier helper busy_name on tcp://server failed: Read timed out.")
TEN_MINUTES: Final = timedelta(minutes=10)


def silent_lanes(*, verdict: Verdict = Verdict.NONE, closed: bool = False, left: Exception | None = None) -> Mock:
    gate = Mock(return_value=Mock(verdict=verdict))
    clean_up = Mock(side_effect=left, return_value=[])
    return Mock(move=Mock(side_effect=SILENT), fence=gate, is_closed=Mock(return_value=closed), clean_up=clean_up)


def worked(lanes: Mock, *, silent_for: timedelta = TEN_MINUTES, **changed: object) -> Mock:
    request = WORKING.model_copy(update=changed)
    worker, record = switch_worker(lanes)
    record.read.return_value = request
    worker.silent_since[request.id] = datetime.now(UTC) - silent_for
    worker.ended_or_left_open(request, 2, worker.witness_of(request, 2, lambda: True, again=True), again=True)
    return record


@pytest.mark.parametrize("left", [None, SILENT])
def test_a_request_without_an_answer_for_ten_minutes_ends_and_names_what_is_left(left: Exception | None) -> None:
    lanes = silent_lanes(left=left)
    record = worked(lanes)
    record.leave_open.assert_not_called()
    _, stands, _, error = record.end.call_args.args
    assert stands is Stands.FAILED and f"{UNANSWERED} {SILENT}" in error
    assert error.endswith(f"What it made is left: {left}") is (left is not None)
    lanes.clean_up.assert_called_once()


@pytest.mark.parametrize(
    ("lanes", "changed"),
    [
        pytest.param(silent_lanes(), {"silent_for": timedelta(minutes=9)}, id="not yet ten minutes"),
        pytest.param(silent_lanes(closed=True), {}, id="the site is on back soon"),
        pytest.param(silent_lanes(verdict=Verdict.COMMITTED), {}, id="the switch happened"),
        pytest.param(silent_lanes(left=SILENT), {"lane": "production"}, id="a live site's clean-up is not done"),
        pytest.param(silent_lanes(verdict=Verdict.ABANDONED), {"lane": "production"}, id="a live site is not put back"),
    ],
)
def test_an_unanswered_request_stays_open_where_ending_it_could_leave_a_site_wrong(lanes: Mock, changed: dict[str, Any]) -> None:
    record = worked(lanes, **changed)
    record.end.assert_not_called()
    record.leave_open.assert_called_once()


def test_a_cancelled_request_ends_too_where_no_site_can_be_left_wrong() -> None:
    record = worked(silent_lanes(verdict=Verdict.ABANDONED))
    assert record.end.call_args.args[1] is Stands.FAILED
    assert record.end.call_args.kwargs["decided"] is Verdict.ABANDONED
    assert "It was cancelled, and what it made may be left." in record.end.call_args.args[3]


def test_a_silence_a_check_reports_as_its_own_wait_still_ends_it() -> None:
    lanes = silent_lanes()
    waiting = RefreshWaiting(str(SILENT), "Testing operator")
    waiting.__cause__ = SILENT
    lanes.refresh.side_effect = waiting
    assert UNANSWERED in worked(lanes, work=Work.CHECK).end.call_args.args[3]


def test_silence_is_counted_over_tries_and_from_the_start_again_after_any_other_end() -> None:
    worker, _ = switch_worker(Mock())
    assert not worker.has_gone_unanswered(1, SILENT)
    worker.silent_since[1] -= TEN_MINUTES
    assert worker.has_gone_unanswered(1, NoAnswer("Starting another_name on tcp://server failed: Read timed out."))
    assert not worker.has_gone_unanswered(1, None)
    assert not worker.has_gone_unanswered(1, SILENT)


def test_finished_work_is_not_called_failed_because_only_its_last_look_got_no_answer() -> None:
    lanes, _ = lanes_serving(BUILD_A, "a")
    with patch.object(lanes, "fence", side_effect=[SILENT, Mock(verdict=Verdict.NONE)]):
        record = worked(cast("Mock", lanes), build=BUILD_A.build)
    record.end.assert_not_called()
    record.leave_open.assert_called_once()


def test_a_live_sites_request_stays_open_while_its_clean_up_reports_something_left() -> None:
    lanes = silent_lanes()
    lanes.clean_up.return_value = ["The bot could not be started again."]
    worked(lanes, lane="production").end.assert_not_called()


def test_an_unanswered_request_stays_open_while_the_gate_gives_no_answer() -> None:
    lanes = silent_lanes()
    lanes.fence.side_effect = SILENT
    worked(lanes).end.assert_not_called()


def test_a_lane_is_closed_only_behind_the_back_soon_page() -> None:
    proxy = lane_in_maintenance()
    assert lanes_on(proxy).is_closed("site", "testing", GENERATION)
    proxy.written[WEB_ADDRESS] = "web"
    assert lanes_on(proxy).is_closed("site", "testing", GENERATION), "The proxy still sends visitors to the back soon page."
    assert not lanes_serving(BUILD_A, "a")[0].is_closed("site", "testing", GENERATION)


@pytest.mark.parametrize("persistent", [False, True])
def test_an_unknown_error_on_a_switched_lane_gets_one_fresh_read_even_after_an_earlier_attempt(persistent: bool) -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    worker, record = switch_worker(lanes)
    failure = RuntimeError("unexpected read failure")
    target = lanes.move(BUILD_B, GENERATION, 1).container_receiving_visitors
    replies = failure if persistent else chain([failure], repeat(proxy.read()))
    with patch.object(proxy, "read", side_effect=replies) as reading:
        by = worker.witness_of(WORKING, 2, lambda: True, again=True)
        worker.ended_or_left_open(WORKING, 2, by, again=True)
    record.leave_open.assert_not_called()
    record.end.assert_called_once()
    assert record.end.call_args.kwargs["decided"] is Verdict.COMMITTED
    _, stands, answer, error = record.end.call_args.args
    if persistent:
        assert reading.call_count == 2
        assert stands is Stands.FAILED and str(failure) in error
    else:
        assert stands is Stands.DONE and answer["container_receiving_visitors"] == target
    assert proxy.loaded_to(WEB_ADDRESS) == target


def closed_lanes(*moves: object, closed: bool = True) -> Mock:
    gate = Mock(return_value=Mock(verdict=Verdict.NONE))
    return Mock(move=Mock(side_effect=moves), fence=gate, is_closed=Mock(return_value=closed), clean_up=Mock(return_value=[]))


def tried(lanes: Mock, lane: str = "production") -> Mock:
    request = WORKING.model_copy(update={"lane": lane})
    worker, record = switch_worker(lanes)
    record.read.return_value = request
    worker.ended_or_left_open(request, 1, worker.witness_of(request, 1, lambda: True, again=False), again=False)
    return record


def test_a_live_site_an_unknown_error_left_closed_is_tried_once_more_at_once() -> None:
    back = MoveResult(
        product="site",
        lane="production",
        build="b",
        web_address="site.test",
        outcome=Outcome.NOT_UPDATED,
        container_receiving_visitors="a",
    )
    lanes = closed_lanes(KeyError("unheard of"), back)
    record = tried(lanes)
    assert lanes.move.call_count == 2
    record.leave_open.assert_not_called()
    assert record.end.call_args.args[1] is Stands.FAILED


def test_a_live_site_still_closed_after_the_second_try_frees_its_lane_for_a_fix() -> None:
    lanes = closed_lanes(KeyError("first"), KeyError("second"))
    record = tried(lanes)
    record.leave_open.assert_not_called()
    lanes.clean_up.assert_called_once()
    assert (record.end.call_args.args[1], lanes.move.call_count) == (Stands.FAILED, 2)


def test_a_site_that_cannot_be_read_gets_no_second_try() -> None:
    lanes = closed_lanes(KeyError("first"))
    lanes.is_closed.side_effect = KeyError("the same again")
    tried(lanes).end.assert_called_once()
    lanes.move.assert_called_once()


def test_a_switched_release_gets_no_third_try() -> None:
    lanes = closed_lanes(KeyError("first"), KeyError("second"))
    lanes.fence.return_value.verdict = Verdict.COMMITTED
    assert tried(lanes).end.call_args.kwargs["decided"] is Verdict.COMMITTED
    assert lanes.move.call_count == 2


@pytest.mark.parametrize(("lane", "closed"), [("production", False), ("testing", True)], ids=["open site", "testing site"])
def test_an_unknown_error_still_ends_a_request_that_leaves_no_live_site_closed(lane: str, closed: bool) -> None:
    lanes = closed_lanes(KeyError("unheard of"), closed=closed)
    tried(lanes, lane).end.assert_called_once()
    lanes.move.assert_called_once()


def test_rechecking_a_switch_keeps_the_changes_from_both_passes_in_order() -> None:
    lanes, proxy = lanes_serving(BUILD_A, "a")
    worker, record = switch_worker(lanes)
    attempt = Attempt(id=1, number=1, began_at=SINCE, ended_at=None, ended=None)
    kept = WORKING.model_copy(update={"attempts": [attempt], "events": []})
    record.read.return_value = kept
    read = proxy.read
    fence = proxy.gate.fence

    def lose_read() -> ProxySeen:
        if not kept.events and proxy.gate.of(GENERATION).committed:
            _, did, sent = record.about_to.call_args.args
            _, _, outcome, error = record.complete.call_args.args
            kept.events.append(Event(id=1, at=SINCE, attempt=1, did=did, action=sent, outcome=outcome, error=error))
            raise RuntimeError("unexpected failure after the switch")
        return read()

    def stop_after_fence(address: str, generation: str, number: int) -> GateAnswer:
        verdict = fence(address, generation, number)
        proxy.running = False
        return verdict

    def note(number: int, did: str, error: str | None) -> None:
        if kept.events:
            kept.events.append(Event(id=len(kept.events) + 1, at=SINCE, attempt=number, did=did, error=error))

    record.note.side_effect = note
    with patch.object(proxy, "read", side_effect=lose_read), patch.object(proxy.gate, "fence", side_effect=stop_after_fence):
        by = worker.witness_of(WORKING, 1, lambda: True, again=False)
        worker.ended_or_left_open(WORKING, 1, by, again=False)
    _, stands, answer, _ = record.end.call_args.args
    assert stands is Stands.DONE
    assert len(kept.events) >= 2
    assert answer["did"][:2] == [event.did for event in kept.events[:2]]


def test_a_request_taken_up_or_ended_while_the_host_is_read_is_at_work_on_what_was_read() -> None:
    proxy = PretendProxy(PretendHost())
    proxy.host.place(BUILD_A, "a")
    for before, after in (({("site", "testing"): Work.MOVE}, []), ({}, [WORKING])):
        lanes = Lanes(proxy.host, proxy, read_working=dict(before).copy, read_unfinished=list(after).copy)
        assert [judged.work for judged in lanes.read_status().lanes] == [Work.MOVE]


def web_addresses_read(proxy: PretendProxy) -> dict[str, tuple[str | None, bool | None, str | None]]:
    status = Lanes(proxy.host, proxy).read_status()
    return {entry.web_address: (entry.sends_to_container, entry.answers, entry.error) for entry in status.web_addresses}


def test_only_a_web_address_the_running_proxy_sends_to_a_product_is_asked_and_what_it_answered_is_in_the_reading() -> None:
    _, proxy = lanes_serving(BUILD_A, "a")
    proxy.host.place(LaneBuild(product="site", lane="routed-nowhere", build="site:a"), "nowhere-1")
    proxy.route("maintenance.site.test", BACK_SOON)
    proxy.not_answering[WEB_ADDRESS] = "502 Bad Gateway"
    answers = web_addresses_read(proxy)
    assert proxy.asked == [(WEB_ADDRESS, "/")]
    assert answers[WEB_ADDRESS] == ("a", False, f"{WEB_ADDRESS} does not answer with success: 502 Bad Gateway")
    assert answers["maintenance.site.test"] == (BACK_SOON, False, None)
    assert answers["routed-nowhere.site.test"] == (None, False, "The proxy sends routed-nowhere.site.test to no instance.")
    proxy.running = False
    assert web_addresses_read(proxy)[WEB_ADDRESS] == (None, False, f"The proxy is not running, so {WEB_ADDRESS} answers nothing.")
    assert proxy.asked == [(WEB_ADDRESS, "/")]


def state_of(proxy: PretendProxy) -> dict[str, object]:
    host = proxy.host
    return {
        "route": (proxy.loaded.get(WEB_ADDRESS), proxy.written.get(WEB_ADDRESS)),
        "instances": {name: instance.state for name, instance in host.instances.items()},
        "background services": {name: running.state for name, running in host.background_services.items()},
        "databases": {each.container: each.state for found in host.data_sets.values() for each in found.databases},
    }


def lane_in_maintenance() -> PretendProxy:
    proxy = lane_brought_up_with_a()
    lanes_on(proxy).begin_maintenance("site", "testing")
    proxy.host.actions.clear()
    return proxy


def test_a_lane_goes_into_maintenance_route_first_then_background_service_web_part_and_database_last() -> None:
    proxy = lane_brought_up_with_a()
    web = proxy.written[WEB_ADDRESS]
    result = lanes_on(proxy).begin_maintenance("site", "testing")
    assert proxy.host.actions == [
        "show back soon",
        f"stop {background_service_container_of(web)}",
        f"stop {web}",
        "stop database database-data-1",
    ]
    assert (result.outcome, result.in_maintenance, result.since) == (MaintenanceOutcome.IN_MAINTENANCE, True, SINCE)
    assert set(proxy.host.instances) == {web}
    assert list(proxy.host.data_sets) == ["data-1"]


def test_a_database_that_had_to_be_killed_is_answered_so_every_time_and_never_as_in_maintenance_cleanly() -> None:
    proxy = lane_brought_up_with_a()
    proxy.host.databases_that_must_be_killed.add("database-data-1")
    answers = [lanes_on(proxy).begin_maintenance("site", "testing") for _ in range(2)]
    assert [answer.outcome for answer in answers] == [MaintenanceOutcome.DATABASE_KILLED] * 2
    assert "exited with code 137" in (answers[0].error or "")


def test_a_lane_comes_out_of_maintenance_database_first_and_its_web_address_switches_back_last() -> None:
    proxy = lane_in_maintenance()
    [web] = proxy.host.instances
    result = lanes_on(proxy).end_maintenance("site", "testing")
    assert proxy.host.actions == [
        "start database database-data-1",
        "await database-data-1",
        f"start {web}",
        f"check {web}/health",
        f"start {background_service_container_of(web)}",
        f"await background service {background_service_container_of(web)}",
        f"route {web}",
    ]
    assert (result.outcome, result.in_maintenance) == (MaintenanceOutcome.ENDED, False)
    assert lanes_on(proxy).move(BUILD_A, GENERATION, 1).outcome == Outcome.UNCHANGED


def test_ending_maintenance_removes_a_login_no_container_holds_before_the_lane_comes_back_so_asking_again_hides_nothing() -> None:
    proxy = lane_in_maintenance()
    proxy.host.logins_left_in["database-data-1"] = ("i_left_by_a_failed_start",)
    result = lanes_on(proxy).end_maintenance("site", "testing")
    again = lanes_on(proxy).end_maintenance("site", "testing")
    assert (result.outcome, again.outcome) == (MaintenanceOutcome.ENDED, MaintenanceOutcome.NOT_IN_MAINTENANCE)
    assert proxy.host.actions[-2:] == ["remove logins from database-data-1", f"route {proxy.written[WEB_ADDRESS]}"]
    assert [judged.findings for judged in lanes_on(proxy).read_status().lanes] == [()]


def test_ending_maintenance_on_a_lane_that_is_not_in_it_answers_from_the_mark_alone_with_nothing_else_readable() -> None:
    proxy = lane_brought_up_with_a()

    def unreadable(lane: Lane | None = None) -> OnHost:
        raise ContainerHostError(f"Listing the containers of {lane} on test failed: timed out")

    def no_description(product: str) -> Product:
        raise ProductError(f"The description of {product} is not one Launchplane reads.")

    proxy.host.read = unreadable
    result = Lanes(proxy.host, proxy, read_product=no_description).end_maintenance("site", "testing")
    assert (result.outcome, result.in_maintenance, proxy.host.actions) == (MaintenanceOutcome.NOT_IN_MAINTENANCE, False, [])


def test_a_web_part_that_fails_its_check_coming_out_leaves_everything_stopped_behind_the_back_soon_page() -> None:
    proxy = lane_in_maintenance()
    stopped = state_of(proxy)
    [web] = proxy.host.instances
    proxy.failing.add(web)
    result = lanes_on(proxy).end_maintenance("site", "testing")
    assert (result.outcome, result.in_maintenance) == (MaintenanceOutcome.WEB_PART_FAILED, True)
    assert "Connection refused" in (result.error or "")
    assert state_of(proxy) == stopped
    assert proxy.host.actions[-2:] == [f"stop {web}", "stop database database-data-1"]


def test_a_failed_check_whose_log_cannot_be_read_still_leaves_everything_stopped_and_is_answered() -> None:
    proxy = lane_in_maintenance()
    stopped = state_of(proxy)
    [web] = proxy.host.instances
    proxy.failing.add(web)

    def unreadable(container: str) -> str:
        raise ContainerHostError(f"Reading the log of {container} on test failed: timed out")

    proxy.host.read_log_tail = unreadable
    result = lanes_on(proxy).end_maintenance("site", "testing")
    assert (result.outcome, result.in_maintenance) == (MaintenanceOutcome.WEB_PART_FAILED, True)
    assert "Connection refused Its log could not be read" in (result.error or "")
    assert state_of(proxy) == stopped


def test_a_background_service_that_does_not_stay_up_coming_out_leaves_everything_stopped_behind_the_back_soon_page() -> None:
    proxy = lane_in_maintenance()
    stopped = state_of(proxy)
    proxy.host.background_services_that_stop.add(BUILD_A.build)
    result = lanes_on(proxy).end_maintenance("site", "testing")
    assert (result.outcome, result.in_maintenance) == (MaintenanceOutcome.BACKGROUND_SERVICE_FAILED, True)
    assert state_of(proxy) == stopped


def test_a_lane_whose_background_service_is_gone_comes_out_of_maintenance_with_a_new_one() -> None:
    proxy = lane_in_maintenance()
    [web] = proxy.host.instances
    proxy.host.instances[web] = proxy.host.instances[web].model_copy(
        update={"settings_revision": WITH_DATA.settings_revision_for("testing")}
    )
    proxy.host.background_services.clear()
    assert lanes_on(proxy).end_maintenance("site", "testing").outcome is MaintenanceOutcome.ENDED
    [made] = proxy.host.background_services.values()
    assert (made.instance, made.build, made.state) == (web, BUILD_A.build, InstanceState.RUNNING)
    assert proxy.written[WEB_ADDRESS] == web


def test_a_web_part_that_will_not_start_coming_out_leaves_everything_stopped_and_says_why() -> None:
    proxy = lane_in_maintenance()
    stopped = state_of(proxy)
    proxy.host.parts_that_will_not_start.update(proxy.host.instances)
    result = lanes_on(proxy).end_maintenance("site", "testing")
    assert (result.outcome, result.in_maintenance) == (MaintenanceOutcome.WEB_PART_FAILED, True)
    assert "no such image" in (result.error or "")
    assert state_of(proxy) == stopped


def killed_then_asked_again(start: Callable[[], PretendProxy], call: Callable[[Lanes], object], after: int) -> dict[str, object]:
    proxy = start()
    proxy.host.killed_after = len(proxy.host.actions) + after
    with pytest.raises(LaunchplaneKilled):
        call(lanes_on(proxy))
    proxy.host.killed_after = None
    call(lanes_on(proxy))
    return state_of(proxy)


@pytest.mark.parametrize("after", range(1, 5))
def test_beginning_maintenance_killed_after_any_action_is_finished_by_the_same_call(after: int) -> None:
    def begin(lanes: Lanes) -> object:
        return lanes.begin_maintenance("site", "testing")

    assert killed_then_asked_again(lane_brought_up_with_a, begin, after) == state_of(lane_in_maintenance())


@pytest.mark.parametrize("after", range(1, 8))
def test_ending_maintenance_killed_after_any_action_is_finished_by_the_same_call(after: int) -> None:
    def end(lanes: Lanes) -> object:
        return lanes.end_maintenance("site", "testing")

    brought_back = lane_in_maintenance()
    end(lanes_on(brought_back))
    assert killed_then_asked_again(lane_in_maintenance, end, after) == state_of(brought_back)


def test_changing_only_the_alias_does_not_skip_the_production_switch() -> None:
    build = BUILD_A.model_copy(update={"lane": "production", "public_host": "shop.example.org"})
    proxy = PretendProxy(PretendHost())
    lanes = Lanes(proxy.host, proxy, lambda _: Product(), numbered_names())
    first = lanes.move(build, EARLIER, 1)
    proxy.production_alias = "staff.example.net"
    second = lanes.move(build, GENERATION, 1)
    assert second.outcome == Outcome.SWITCHED
    assert second.container_receiving_visitors != first.container_receiving_visitors


def test_changing_a_port_on_the_same_build_rechecks_and_switches_the_backend() -> None:
    product = Product(port=3000)
    proxy = PretendProxy(PretendHost())
    lanes = Lanes(proxy.host, proxy, lambda _: product, numbered_names())
    first = lanes.move(BUILD_A, EARLIER, 1)
    assert proxy.read().route_of(WEB_ADDRESS).loaded == LoadedRoute(
        first.container_receiving_visitors or "", RouteStatus.ENABLED, port=3000
    )
    product = Product(port=8080)
    second = lanes.move(BUILD_A, GENERATION, 2)
    assert second.outcome == Outcome.SWITCHED and second.container_receiving_visitors != first.container_receiving_visitors
    assert proxy.read().route_of(WEB_ADDRESS).loaded == LoadedRoute(
        second.container_receiving_visitors or "", RouteStatus.ENABLED, port=8080
    )


def test_a_bot_is_checked_only_after_its_lanes_previous_copy_stops_and_other_lanes_keep_running() -> None:
    _, proxy = lanes_serving(BUILD_A, "a")
    lanes = lanes_on(proxy, Product(single_instance=True, health_path="/health"))
    proxy.host.place(BUILD_A.model_copy(update={"lane": "production"}), "production")
    proxy.host.place(BUILD_B.model_copy(update={"product": "other"}), "other")

    def only_testing(container: str) -> None:
        assert proxy.host.instances["a"].state is InstanceState.STOPPED
        assert proxy.host.instances[container].state is InstanceState.RUNNING

    proxy.while_checking = only_testing
    result = lanes.move(BUILD_B, GENERATION, 1)
    assert result.outcome == Outcome.SWITCHED
    assert proxy.host.instances["other"].state is proxy.host.instances["production"].state is InstanceState.RUNNING
    assert f"check {result.container_receiving_visitors}/health" in proxy.host.actions
    assert WEB_ADDRESS in proxy.private


def test_maintenance_does_not_expose_a_private_bot_when_closing_or_reopening() -> None:
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, Product(single_instance=True, health_path="/health"))
    lanes.move(BUILD_A, GENERATION, 1)
    lanes.begin_maintenance("site", "testing")
    assert WEB_ADDRESS in proxy.private
    lanes.end_maintenance("site", "testing")
    assert WEB_ADDRESS in proxy.private


def test_a_same_build_move_repairs_an_exposed_bot_route() -> None:
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, Product(single_instance=True, health_path="/health"))
    first = lanes.move(BUILD_A, EARLIER, 1)
    proxy.private.clear()
    proxy.route(WEB_ADDRESS, first.container_receiving_visitors or "")
    assert lanes.read_status().lanes[0].condition != Condition.GOOD
    lanes.move(BUILD_A, GENERATION, 1)
    assert WEB_ADDRESS in proxy.private


def test_unconfirmed_stop_blocks_the_next_connection() -> None:
    _, proxy = lanes_serving(BUILD_A, "a")
    lanes = lanes_on(proxy, Product(single_instance=True, health_path="/health"))
    proxy.host.stop_part = lambda container, by=NOBODY: None
    with pytest.raises(Stopped, match="Could not confirm that a stopped"):
        lanes.move(BUILD_B, GENERATION, 1)
    assert list(proxy.host.instances) == ["a"]


def test_failed_heartbeat_rechecks_the_previous_writer_after_discarding_the_candidate() -> None:
    _, proxy = lanes_serving(BUILD_A, "a")
    lanes = lanes_on(proxy, Product(single_instance=True, health_path="/health"))
    proxy.failing.add("site-testing-0")
    result = lanes.move(BUILD_B, GENERATION, 1)
    assert result.outcome == Outcome.CHECK_FAILED
    assert result.error and "Connection refused" in result.error
    assert proxy.host.instances["a"].state is InstanceState.RUNNING
    assert proxy.host.actions[-2:] == ["start a", "check a/health"]


def test_a_second_failed_heartbeat_stops_recovery_on_current_state() -> None:
    _, proxy = lanes_serving(BUILD_A, "a")
    lanes = lanes_on(proxy, Product(single_instance=True, health_path="/health"))
    proxy.while_checking = proxy.failing.add
    with pytest.raises(Stopped, match="Connection refused"):
        lanes.move(BUILD_B, GENERATION, 1)
    assert all(part.state is InstanceState.STOPPED for part in proxy.host.instances.values())


def retry_after_stopping(*parts: str) -> Witness:
    events = [Mock(command=Command(verb="stop", container=name), is_own=True) for name in parts]
    return Witness(generation=GENERATION, attempt=2, previous_commands=previous_commands(Mock(events=events)))


def test_a_retry_never_restarts_an_earlier_bot_that_already_failed_its_heartbeat_in_this_request() -> None:
    _, proxy = lanes_serving(BUILD_A, "a")
    lanes = lanes_on(proxy, Product(single_instance=True, health_path="/health"))
    proxy.failing.add("site-testing-0")
    retry = retry_after_stopping("a")
    retry.failed_bot_restarts = frozenset({"a"})
    with pytest.raises(Stopped, match="earlier restart"):
        lanes.move(BUILD_B, GENERATION, 2, retry)
    assert "start a" not in proxy.host.actions
    assert proxy.host.instances["a"].state is InstanceState.STOPPED


def test_recovery_checks_the_earlier_bot_at_its_own_accepted_heartbeat() -> None:
    _, proxy = lanes_serving(BUILD_A, "a")
    earlier = Product(single_instance=True, health_path="/health")
    lanes = lanes_on(proxy, earlier.model_copy(update={"health_path": "/v2/health"}))
    proxy.failing.add("site-testing-0")
    result = lanes.move_with_backup(BUILD_B, GENERATION, 1, NOBODY, original=earlier)
    assert result.outcome == Outcome.CHECK_FAILED
    assert proxy.host.actions[-2:] == ["start a", "check a/health"]


def interrupted_bot_move(interruption: Exception) -> PretendProxy:
    _, proxy = lanes_serving(BUILD_A, "a")
    lanes = lanes_on(proxy, Product(single_instance=True, health_path="/health"))

    def interrupted(container: str) -> None:
        if container != "a":
            raise interruption

    proxy.while_checking = interrupted
    with pytest.raises(type(interruption)):
        lanes.move(BUILD_B, GENERATION, 1)
    proxy.while_checking = lambda _container: None
    return proxy


@pytest.mark.parametrize(
    "interruption",
    [
        Waiting("Releases are held."),
        ContainerHostError("Docker timed out."),
        GateError("No answer."),
        CouldNotPutBack("Docker refused to remove the candidate."),
    ],
)
def test_an_unswitched_bot_candidate_is_stopped_and_the_earlier_bot_resumes_when_the_move_stops_early(
    interruption: Exception,
) -> None:
    proxy = interrupted_bot_move(interruption)
    assert proxy.host.instances["a"].state is InstanceState.RUNNING
    assert proxy.host.instances["site-testing-0"].state is InstanceState.STOPPED
    assert proxy.host.actions[-3:] == ["stop site-testing-0", "start a", "check a/health"]


def test_a_switch_still_on_its_way_cannot_land_on_a_candidate_stopped_by_an_early_return() -> None:
    proxy = interrupted_bot_move(Waiting("Releases are held."))
    late = proxy.gate.switch(WEB_ADDRESS, GENERATION, 1, "site-testing-0")
    assert late.verdict is not Verdict.COMMITTED
    assert proxy.written.get(WEB_ADDRESS) != "site-testing-0"


def test_a_retry_after_an_early_return_recovers_the_earlier_bot_not_its_own_stopped_candidate() -> None:
    proxy = interrupted_bot_move(Waiting("Releases are held."))
    lanes = lanes_on(proxy, Product(single_instance=True, health_path="/health"))

    def fails_unless_earlier(container: str) -> None:
        if container != "a":
            proxy.failing.add(container)

    proxy.while_checking = fails_unless_earlier
    retry = retry_after_stopping("a", "site-testing-0")
    result = lanes.move(BUILD_B, GENERATION, 2, retry)
    assert result.outcome == Outcome.CHECK_FAILED
    assert proxy.host.instances["a"].state is InstanceState.RUNNING
    assert proxy.host.actions[-2:] == ["start a", "check a/health"]


def test_a_bot_candidate_the_gate_switched_to_keeps_running_when_the_move_stops_after_the_switch() -> None:
    from launchplane.gate import Verdict
    from launchplane.proxy import ProxyError

    _, proxy = lanes_serving(BUILD_A, "a")
    lanes = lanes_on(proxy, Product(single_instance=True, health_path="/health"))

    def after_the_switch() -> None:
        if proxy.gate.verdict(WEB_ADDRESS, GENERATION).verdict is Verdict.COMMITTED:
            raise ProxyError("The proxy stopped answering.")

    proxy.while_awaiting = after_the_switch
    with pytest.raises(ProxyError):
        lanes.move(BUILD_B, GENERATION, 1)
    assert proxy.host.instances["site-testing-0"].state is InstanceState.RUNNING
    assert proxy.host.instances["a"].state is InstanceState.STOPPED


def production_bot_release() -> tuple[Lanes, PretendProxy]:
    bot = Product(single_instance=True, health_path="/health")
    proxy = PretendProxy(PretendHost())
    proxy.host.place(BUILD_A.model_copy(update={"run": bot.run}), "testing")
    return Lanes(proxy.host, proxy, lambda _: bot, numbered_names()), proxy


PRODUCTION_B = BUILD_B.model_copy(update={"lane": "production"})


def test_a_production_bot_that_fails_its_heartbeat_is_removed_and_testing_keeps_running() -> None:
    lanes, proxy = production_bot_release()
    proxy.failing.add("site-production-0")
    result = lanes.move(PRODUCTION_B, GENERATION, 1)
    assert result.outcome == Outcome.CHECK_FAILED
    assert proxy.host.instances["testing"].state is InstanceState.RUNNING
    assert "site-production-0" not in proxy.host.instances


def test_a_testing_bot_moves_while_the_production_bot_keeps_running() -> None:
    proxy = PretendProxy(PretendHost())
    bot = Product(single_instance=True, health_path="/health")
    lanes = lanes_on(proxy, bot)
    proxy.host.place(BUILD_A.model_copy(update={"lane": "production", "run": bot.run}), "production")
    result = lanes.move(BUILD_B, GENERATION, 1)
    assert result.outcome == Outcome.SWITCHED
    assert proxy.host.instances["production"].state == InstanceState.RUNNING
    assert "stop production" not in proxy.host.actions


BRIDGED_BOT = Product.model_validate({"single_instance": True, "health_path": "/health", "bridge": ["192.0.2.7"]})
BOT_RELEASE = BUILD_B.model_copy(update={"lane": "production", "run": BRIDGED_BOT.run})


def test_a_bridge_declared_on_a_product_that_is_not_a_bot_is_refused_instead_of_silently_staying_closed() -> None:
    with pytest.raises(ValueError, match="Only a single-instance product"):
        Product.model_validate({"bridge": ["192.0.2.7"]})
    assert Product.model_validate({**BRIDGED_BOT.model_dump(), "bridge": ["192.0.2.7"]}).bridge_sources == ("192.0.2.7",)


@pytest.mark.parametrize("source", ["192.0.2.0/24", "2001:db8::7"])
def test_a_bridge_names_exact_ipv4_callers_because_docker_hands_ipv6_and_ranges_its_gateway(source: str) -> None:
    with pytest.raises(ValueError, match="bridge"):
        Product.model_validate({**BRIDGED_BOT.model_dump(), "bridge": [source]})


def test_a_second_bot_declaring_bridge_on_one_host_is_refused_before_anything_starts() -> None:
    proxy = PretendProxy(PretendHost())
    proxy.bridges["production.other.test"] = ("192.0.2.8",)
    proxy.written["production.other.test"] = "other-bot"
    lanes = lanes_on(proxy, BRIDGED_BOT)
    with pytest.raises(Stopped, match="Only one bot on a host"):
        lanes.move(BOT_RELEASE, GENERATION, 1)
    assert not proxy.host.instances


def test_a_bridged_release_waits_for_the_host_operator_while_the_proxy_has_no_bridge_port() -> None:
    from launchplane.act import RefreshWaiting

    proxy = PretendProxy(PretendHost())
    proxy.bridge_listener = False
    lanes = lanes_on(proxy, BRIDGED_BOT)
    with pytest.raises(RefreshWaiting, match="port 8787") as waiting:
        lanes.move(BOT_RELEASE, GENERATION, 1)
    assert waiting.value.actor == "Host operator"
    assert not proxy.host.instances
    proxy.bridge_listener = True
    assert lanes.move(BOT_RELEASE, GENERATION, 1).outcome == Outcome.SWITCHED


def test_a_stopped_proxy_is_started_before_its_bridge_listener_is_judged() -> None:
    from launchplane.act import RefreshWaiting

    proxy = PretendProxy(PretendHost(), running=False)
    proxy.bridge_listener = False
    with pytest.raises(RefreshWaiting, match="port 8787"):
        lanes_on(proxy, BRIDGED_BOT).move(BOT_RELEASE, GENERATION, 1)
    assert proxy.running and not proxy.host.instances


def test_a_bridge_the_proxy_loaded_from_a_file_launchplane_cannot_read_still_owns_the_port() -> None:
    proxy = PretendProxy(PretendHost())
    proxy.loaded["production.other.test"] = LoadedRoute("other-bot", RouteStatus.ENABLED, private=True, bridge=RouteStatus.ENABLED)
    with pytest.raises(Stopped, match="Only one bot on a host"):
        lanes_on(proxy, BRIDGED_BOT).move(BOT_RELEASE, GENERATION, 1)
    assert not proxy.host.instances


def test_a_bridge_the_proxy_never_opened_reads_wrong_without_blocking_a_release_that_drops_it() -> None:
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, BRIDGED_BOT)
    lanes.move(BOT_RELEASE, EARLIER, 1)
    proxy.bridge_listener = False
    proxy.await_route("production.site.test", proxy.written["production.site.test"], port=BRIDGED_BOT.port, private=True)
    [lane] = lanes.read_status().lanes
    assert lane.condition is not Condition.GOOD

    def unbridged(_product: str) -> Product:
        return Product(single_instance=True, health_path="/health")

    lanes.read_product = unbridged
    released = lanes.move(BOT_RELEASE.model_copy(update={"build": "site:c"}), GENERATION, 1)
    assert released.outcome == Outcome.SWITCHED
