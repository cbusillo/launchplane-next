from collections.abc import Callable
from typing import Any, NoReturn

import pytest

from launchplane.act import Lanes
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.gate import Answer as GateAnswer
from launchplane.instance import BACK_SOON, DataSetUse, InstanceState, LaneBuild, LoadedRoute, OnHost, RouteStatus, Verdict
from launchplane.judge import Work
from launchplane.record import Asked, Record, RecordError, Request, Stands
from launchplane.telling import NOBODY, Witness
from launchplane.worker import Worker
from tests.given_secrets import NO_SECRETS
from tests.pretend_host import (
    EARLIER,
    WEB_ADDRESS,
    WITH_DATA,
    LaunchplaneKilled,
    PretendGate,
    PretendHost,
    PretendProxy,
    numbered_names,
)
from tests.pretend_record import PretendRecord, begun
from tests.test_act import lane_brought_up_with_a, lane_in_maintenance, lanes_on
from tests.test_worker import CALLER, MOVE_B, delete_every_event, kept_of, killed_while_checking, serving_a

BY_HAND = "a call from the address 192.0.2.7"
MOVE_C = Asked(product="site", lane="testing", work=Work.MOVE, build="site:c")
RETIRE = Asked(product="site", lane="testing", work=Work.RETIRE)
BEGIN = Asked(product="site", lane="testing", work=Work.BEGIN_MAINTENANCE)
END = Asked(product="site", lane="testing", work=Work.END_MAINTENANCE)
TO_BUILD_B = LaneBuild(product="site", lane="testing", build="site:b")
NEW = "site-testing-0"
REMOVED_NEW = [f"stop {NEW}", f"remove {NEW}"]
NO_VERDICT = GateAnswer(Verdict.NONE)


# What a test gives the pretend proxy to call at the moment the cancel is to arrive.
def cancelling(record: Record, request: int) -> Callable[..., None]:
    def cancel(*_at: object) -> None:
        record.cancel(request, BY_HAND)

    return cancel


def put_back_by(request: Request) -> list[str]:
    assert request.answer is not None
    return request.answer["put_back"]


# As a request stands when Launchplane has stopped just after taking it up: working, with nothing done.
def taken_up_and_left(record: Record, asked: Asked) -> int:
    request = record.write(asked, CALLER, None)
    assert record.take_up(request.id) is not None
    return request.id


def test_a_request_that_waits_ends_as_cancelled_with_nothing_done(record: Record) -> None:
    worker, _, proxy = serving_a(record)
    request = record.write(MOVE_B, CALLER, None)
    cancelled = record.cancel(request.id, BY_HAND)
    assert cancelled is not None
    assert (cancelled.stands, put_back_by(cancelled), cancelled.cancel_asked_by) == (Stands.CANCELLED, [], BY_HAND)
    assert (worker.work_next(), proxy.host.actions, kept_of(record, request.id).attempts) == (False, [], [])


def test_a_move_cancelled_before_the_switch_removes_the_instance_it_started_and_visitors_stay_where_they_were(
    record: Record,
) -> None:
    worker, _, proxy = serving_a(record)
    request = record.write(MOVE_B, CALLER, None)
    proxy.while_checking = cancelling(record, request.id)
    assert worker.work_next() is True
    kept = kept_of(record, request.id)
    assert (kept.stands, put_back_by(kept), kept.cancel_asked_by, kept.error) == (
        Stands.CANCELLED,
        REMOVED_NEW,
        BY_HAND,
        None,
    )
    assert (proxy.written, list(proxy.host.instances)) == ({WEB_ADDRESS: "a"}, ["a"])
    assert ([each.ended for each in kept.attempts], kept.events[-1].did) == (["cancelled"], f"remove {NEW}, to put the lane back")


def test_a_move_cancelled_after_the_switch_is_finished_as_asked_and_says_the_cancel_came_too_late(record: Record) -> None:
    worker, _, proxy = serving_a(record)
    request = record.write(MOVE_B, CALLER, None)
    proxy.while_awaiting = cancelling(record, request.id)
    assert worker.work_next() is True
    kept = kept_of(record, request.id)
    assert kept.answer is not None and kept.cancel_refused is not None
    assert (kept.stands, kept.answer["outcome"], proxy.written, list(proxy.host.instances)) == (
        Stands.DONE,
        "switched",
        {WEB_ADDRESS: NEW},
        [NEW],
    )
    assert "already renamed for this release" in kept.cancel_refused and "finished as asked" in kept.cancel_refused


@pytest.mark.parametrize("events_deleted", [False, True], ids=["with its events", "with every event deleted"])
def test_after_a_restart_a_request_that_was_being_cancelled_is_put_back_from_what_the_host_shows_whatever_the_events_say(
    record: Record, events_deleted: bool
) -> None:
    worker, lanes, proxy = serving_a(record)
    request = killed_while_checking(record, lanes, proxy)
    record.cancel(request, BY_HAND)
    if events_deleted:
        delete_every_event(record, request)
    assert worker.work_next() is True
    kept = kept_of(record, request)
    assert (kept.stands, [each.ended for each in kept.attempts]) == (Stands.CANCELLED, ["interrupted", "cancelled"])
    assert (proxy.host.actions, put_back_by(kept), proxy.written) == (
        [f"retire {NEW}"],
        REMOVED_NEW,
        {WEB_ADDRESS: "a"},
    )


def test_a_move_killed_just_after_the_switch_is_too_late_to_cancel_though_no_event_says_it_switched(record: Record) -> None:
    worker, lanes, proxy = serving_a(record)
    request = taken_up_and_left(record, MOVE_B)
    proxy.host.killed_after = len(["start", "check", "route"])
    with pytest.raises(LaunchplaneKilled):
        lanes.move(TO_BUILD_B, kept_of(record, request).generation, 1)
    proxy.host.killed_after = None
    record.cancel(request, BY_HAND)
    assert worker.work_next() is True
    kept = kept_of(record, request)
    assert kept.cancel_refused is not None and "already renamed for this release" in kept.cancel_refused
    assert (kept.stands, kept.answer and kept.answer["outcome"], list(proxy.host.instances)) == (Stands.DONE, "switched", [NEW])


def test_asking_for_what_a_request_being_cancelled_asks_writes_a_new_request_and_does_not_answer_with_that_one(
    record: Record,
) -> None:
    being_cancelled = taken_up_and_left(record, MOVE_B)
    record.cancel(being_cancelled, BY_HAND)
    assert record.write(MOVE_B, CALLER, None).id != being_cancelled


def test_cancelling_a_request_that_has_ended_changes_nothing_of_it(record: Record) -> None:
    request = record.write(MOVE_B, CALLER, None)
    record.end(begun(record, request.id), Stands.DONE, {"outcome": "switched"}, None)
    before = kept_of(record, request.id)
    record.cancel(request.id, BY_HAND)
    assert (kept_of(record, request.id), record.cancel(999, BY_HAND)) == (before, None)


def test_a_retire_cancelled_before_its_route_is_removed_changes_nothing(record: Record) -> None:
    worker, _, proxy = serving_a(record)
    request = taken_up_and_left(record, RETIRE)
    record.cancel(request, BY_HAND)
    assert worker.work_next() is True
    kept = kept_of(record, request)
    assert (kept.stands, put_back_by(kept), proxy.host.actions, proxy.written) == (
        Stands.CANCELLED,
        [],
        [],
        {WEB_ADDRESS: "a"},
    )


def test_a_retire_cancelled_once_its_route_is_gone_is_finished_as_asked_and_says_it_cannot_be_put_back(record: Record) -> None:
    worker, _, proxy = serving_a(record)
    request = record.write(RETIRE, CALLER, None)
    proxy.while_awaiting = cancelling(record, request.id)
    assert worker.work_next() is True
    kept = kept_of(record, request.id)
    assert kept.cancel_refused is not None and "has no route" in kept.cancel_refused
    assert (kept.stands, proxy.host.actions, proxy.host.instances) == (Stands.DONE, ["unroute", "retire a"], {})


def test_beginning_maintenance_cancelled_before_the_back_soon_page_shows_changes_nothing(record: Record) -> None:
    worker, _, proxy = serving_a(record)
    request = taken_up_and_left(record, BEGIN)
    record.cancel(request, BY_HAND)
    assert worker.work_next() is True
    assert (kept_of(record, request).stands, proxy.host.actions, proxy.written) == (Stands.CANCELLED, [], {WEB_ADDRESS: "a"})


def test_beginning_maintenance_cancelled_once_the_back_soon_page_shows_is_finished_as_asked_and_says_how_to_come_back(
    record: Record,
) -> None:
    worker, _, proxy = serving_a(record)
    request = record.write(BEGIN, CALLER, None)
    proxy.while_awaiting = cancelling(record, request.id)
    assert worker.work_next() is True
    kept = kept_of(record, request.id)
    assert kept.cancel_refused is not None and "/lanes/site/testing/maintenance/end" in kept.cancel_refused
    assert (kept.stands, proxy.host.actions, proxy.written) == (Stands.DONE, ["show back soon", "stop a"], {WEB_ADDRESS: BACK_SOON})


def test_ending_maintenance_cancelled_before_the_switch_back_stops_again_what_it_started(record: Record) -> None:
    worker, lanes, proxy = serving_a(record)
    lanes.begin_maintenance("site", "testing")
    proxy.host.actions.clear()
    request = record.write(END, CALLER, None)
    proxy.while_checking = cancelling(record, request.id)
    assert worker.work_next() is True
    kept = kept_of(record, request.id)
    assert (kept.stands, put_back_by(kept), proxy.host.actions) == (
        Stands.CANCELLED,
        ["stop a"],
        ["start a", "check a/", "stop a"],
    )
    assert (proxy.written, proxy.host.instances["a"].state) == ({WEB_ADDRESS: BACK_SOON}, InstanceState.STOPPED)


def test_ending_maintenance_cancelled_after_the_switch_back_is_finished_as_asked(record: Record) -> None:
    worker, lanes, proxy = serving_a(record)
    lanes.begin_maintenance("site", "testing")
    request = record.write(END, CALLER, None)
    proxy.while_awaiting = cancelling(record, request.id)
    assert worker.work_next() is True
    kept = kept_of(record, request.id)
    assert kept.cancel_refused is not None and "already sends its visitors to a" in kept.cancel_refused
    assert (kept.stands, proxy.written) == (Stands.DONE, {WEB_ADDRESS: "a"})


def test_a_move_in_a_lane_in_maintenance_that_is_cancelled_leaves_the_lanes_stopped_instance_of_that_build(record: Record) -> None:
    worker, lanes, proxy = serving_a(record)
    lanes.begin_maintenance("site", "testing")
    request = taken_up_and_left(record, Asked(product="site", lane="testing", work=Work.MOVE, build="site:a"))
    record.cancel(request, BY_HAND)
    assert worker.work_next() is True
    assert (kept_of(record, request).stands, list(proxy.host.instances)) == (Stands.CANCELLED, ["a"])


def test_a_cancelled_first_move_keeps_the_data_set_it_made_names_it_and_is_still_a_clean_cancel(record: Record) -> None:
    proxy = PretendProxy(PretendHost())
    lanes = Lanes(proxy.host, proxy, read_product=lambda _product: WITH_DATA, name_fresh=numbered_names())
    request = record.write(MOVE_B, CALLER, None)
    proxy.while_checking = cancelling(record, request.id)
    assert Worker(record, lanes, NO_SECRETS).work_next() is True
    kept = kept_of(record, request.id)
    deleted = [action for action in proxy.host.actions if action.startswith("delete")]
    assert kept.answer is not None
    assert (kept.stands, proxy.host.instances, deleted) == (Stands.CANCELLED, {}, [])
    assert (kept.answer["data_sets_kept"], "No instance receives visitors" in kept.answer["findings"]) == (
        list(proxy.host.data_sets),
        True,
    )


def test_cancelling_never_removes_the_instance_the_proxy_still_sends_visitors_to_though_the_routes_file_names_another(
    record: Record,
) -> None:
    worker, _, proxy = serving_a(record)
    proxy.host.place(TO_BUILD_B, "b")
    proxy.written[WEB_ADDRESS] = "b"
    request = taken_up_and_left(record, Asked(product="site", lane="testing", work=Work.MOVE, build="site:a"))
    record.cancel(request, BY_HAND)
    assert worker.work_next() is True
    kept = kept_of(record, request)
    assert kept.answer is not None and kept.answer["findings"] == [
        f"The proxy has not loaded the routes file of {WEB_ADDRESS}: the file sends it to b and the proxy to a",
        "The instance b runs beside the active one",
    ]
    assert (kept.stands, sorted(proxy.host.instances), proxy.loaded[WEB_ADDRESS]) == (
        Stands.CANCELLED,
        ["a", "b"],
        LoadedRoute("a", RouteStatus.ENABLED),
    )


def test_cancelling_a_move_leaves_an_instance_of_its_build_that_an_earlier_request_started(record: Record) -> None:
    worker, lanes, proxy = serving_a(record)
    request = killed_while_checking(record, lanes, proxy)
    proxy.host.instances[NEW] = proxy.host.instances[NEW].model_copy(update={"generation": EARLIER})
    record.cancel(request, BY_HAND)
    assert worker.work_next() is True
    assert (kept_of(record, request).stands, sorted(proxy.host.instances), proxy.host.actions) == (Stands.CANCELLED, ["a", NEW], [])


def test_a_move_to_the_serving_build_cancelled_before_it_changed_anything_is_not_too_late_and_changes_nothing(
    record: Record,
) -> None:
    proxy = lane_brought_up_with_a()
    [missing] = proxy.host.background_services
    del proxy.host.background_services[missing]
    proxy.host.actions.clear()
    request = taken_up_and_left(record, Asked(product="site", lane="testing", work=Work.MOVE, build="site:a"))
    record.cancel(request, BY_HAND)
    assert Worker(record, lanes_on(proxy), NO_SECRETS).work_next() is True
    kept = kept_of(record, request)
    assert (kept.stands, kept.cancel_refused, proxy.host.actions, proxy.host.background_services) == (Stands.CANCELLED, None, [], {})


def test_a_background_service_the_cancelled_request_started_is_retired_and_the_instance_it_did_not_make_stays(
    record: Record,
) -> None:
    proxy = lane_brought_up_with_a()
    [missing] = proxy.host.background_services
    del proxy.host.background_services[missing]
    proxy.host.actions.clear()
    request = record.write(Asked(product="site", lane="testing", work=Work.MOVE, build="site:a"), CALLER, None)
    await_background_service = proxy.host.await_background_service

    def cancel_while_it_is_watched(container: str, steady_seconds: float) -> None:
        record.cancel(request.id, BY_HAND)
        await_background_service(container, steady_seconds)

    proxy.host.await_background_service = cancel_while_it_is_watched
    assert Worker(record, lanes_on(proxy), NO_SECRETS).work_next() is True
    kept = kept_of(record, request.id)
    assert (kept.stands, put_back_by(kept), proxy.host.background_services, len(proxy.host.instances)) == (
        Stands.CANCELLED,
        [f"stop {missing}", f"remove {missing}"],
        {},
        1,
    )


def test_a_release_whose_new_background_service_does_not_stay_up_stays_working_and_says_why_since_it_is_switched(
    record: Record,
) -> None:
    proxy = lane_brought_up_with_a()
    proxy.host.background_services_that_stop.add("site:b")
    start = proxy.host.start_background_service

    def start_one_that_stops_at_once(
        target: LaneBuild,
        instance: str,
        use: DataSetUse | None,
        command: list[str],
        generation: str | None = None,
        by: Witness = NOBODY,
    ) -> None:
        start(target, instance, use, command, generation, by)
        proxy.host.change_part(f"{instance}-background-service", InstanceState.RESTARTING)

    proxy.host.start_background_service = start_one_that_stops_at_once
    asked = record.write(MOVE_B, CALLER, None)
    assert Worker(record, lanes_on(proxy), NO_SECRETS).work_next() is True
    kept = kept_of(record, asked.id)
    started = [action for action in proxy.host.actions if action.startswith("start background service")]
    assert kept.error is not None and "The background service did not stay up" in kept.error
    assert (kept.stands, kept.answer, len(started), proxy.written[WEB_ADDRESS] != "a") == (Stands.WORKING, None, 1, True)


def test_a_cancel_that_killed_a_database_while_stopping_it_again_still_fails_when_another_attempt_ends_it(
    record: Record,
) -> None:
    proxy = lane_in_maintenance()
    lanes = lanes_on(proxy)
    proxy.host.databases_that_must_be_killed.add("database-data-1")
    request = record.write(END, CALLER, None)
    proxy.while_checking = cancelling(record, request.id)
    end = record.end

    def launchplane_is_killed_once(
        attempt: int, stands: Stands, answer: dict[str, Any] | None, error: str | None, *, decided: Verdict | None = None
    ) -> NoReturn:
        record.end = end
        raise LaunchplaneKilled(attempt, stands, answer, error, decided)

    record.end = launchplane_is_killed_once
    worker = Worker(record, lanes, NO_SECRETS)
    with pytest.raises(LaunchplaneKilled):
        worker.work_next()
    proxy.host.actions.clear()
    assert Worker(record, lanes, NO_SECRETS).work_next() is True
    kept = kept_of(record, request.id)
    assert kept.error is not None and "exited with code 137" in kept.error
    assert (kept.stands, [each.ended for each in kept.attempts], proxy.host.actions) == (
        Stands.FAILED,
        ["interrupted", "failed"],
        [],
    )


def test_no_cancel_removes_the_instance_the_proxy_sends_visitors_to_though_its_route_names_no_request(record: Record) -> None:
    worker, _, proxy = serving_a(record)
    request = taken_up_and_left(record, MOVE_B)
    proxy.host.place(TO_BUILD_B, "switched-to", generation=kept_of(record, request).generation)
    proxy.route(WEB_ADDRESS, "switched-to")
    record.cancel(request, BY_HAND)
    assert worker.work_next() is True
    kept = kept_of(record, request)
    assert kept.error is not None and f"the proxy of {WEB_ADDRESS} names its instance switched-to" in kept.error
    assert (kept.stands, "switched-to" in proxy.host.instances, proxy.host.actions) == (Stands.WORKING, True, [])


def test_what_was_put_back_is_told_from_every_attempt_when_the_record_was_lost_after_the_first_removed_it() -> None:
    record = PretendRecord()
    worker, _, proxy = serving_a(record)
    request = record.write(MOVE_B, CALLER, None)
    proxy.while_checking = cancelling(record, request.id)
    end = record.end

    def lose_the_record_once(
        attempt: int, stands: Stands, answer: dict[str, Any] | None, error: str | None, *, decided: Verdict | None = None
    ) -> NoReturn:
        record.end = end
        raise RecordError(
            "Launchplane's record could not be reached while writing how a request ended: "
            f"{attempt} {stands} {answer} {error} {decided}"
        )

    record.end = lose_the_record_once
    with pytest.raises(RecordError):
        worker.work_next()
    assert worker.work_next() is True
    kept = kept_of(record, request.id)
    assert (kept.stands, [each.ended for each in kept.attempts], put_back_by(kept)) == (
        Stands.CANCELLED,
        ["interrupted", "cancelled"],
        REMOVED_NEW,
    )


def test_ending_maintenance_cancelled_over_a_database_that_had_to_be_killed_does_not_end_as_cancelled_and_says_why(
    record: Record,
) -> None:
    proxy = lane_in_maintenance()
    proxy.host.databases_that_must_be_killed.add("database-data-1")
    request = record.write(END, CALLER, None)
    proxy.while_checking = cancelling(record, request.id)
    assert Worker(record, lanes_on(proxy), NO_SECRETS).work_next() is True
    kept = kept_of(record, request.id)
    assert kept.error is not None and "left a part not as it must be" in kept.error and "exited with code 137" in kept.error
    assert (kept.stands, proxy.written) == (Stands.FAILED, {WEB_ADDRESS: BACK_SOON})


def test_a_retire_cancelled_before_it_deleted_the_named_data_set_keeps_it_and_finishes_the_rest_as_asked(record: Record) -> None:
    proxy = lane_brought_up_with_a()
    proxy.host.actions.clear()
    request = record.write(Asked(product="site", lane="testing", work=Work.RETIRE, delete_data_set="data-1"), CALLER, None)
    proxy.while_awaiting = cancelling(record, request.id)
    assert Worker(record, lanes_on(proxy), NO_SECRETS).work_next() is True
    kept = kept_of(record, request.id)
    assert kept.answer is not None and kept.cancel_refused is not None
    assert "Remaining parts of the named data set data-1:" in kept.cancel_refused
    assert "database-data-1" in kept.cancel_refused
    assert (kept.stands, kept.answer["outcome"], kept.answer["kept_data_sets"], kept.answer["deleted_data_set"]) == (
        Stands.DONE,
        "retired",
        ["data-1"],
        None,
    )
    assert (list(proxy.host.data_sets), proxy.host.instances) == (["data-1"], {})


CANCEL_ON_RECORD = {
    "not yet carried to the gate": (None, "the gate has not been asked yet, and its worker carries the cancel there."),
    "with a gate that gives no answer": (
        "The routes folder could not be read",
        "the gate could not be asked whether that came in time.",
    ),
}


def test_a_cancel_recorded_while_the_host_is_read_for_the_switch_is_seen_before_the_switch_is_decided(record: Record) -> None:
    worker, _, proxy = serving_a(record)
    request = record.write(MOVE_B, CALLER, None)
    read, cancelled = proxy.host.read, list[bool]()

    def read_while_a_cancel_is_recorded(lane: tuple[str, str] | None = None) -> OnHost:
        on_host = read(lane)
        if proxy.host.actions[-1:] == [f"check {NEW}/"] and not cancelled:
            cancelled.append(True)
            record.cancel(request.id, BY_HAND)
        return on_host

    proxy.host.read = read_while_a_cancel_is_recorded
    assert worker.work_next() is True
    kept = kept_of(record, request.id)
    assert (kept.stands, proxy.written, list(proxy.host.instances)) == (Stands.CANCELLED, {WEB_ADDRESS: "a"}, ["a"])


def test_a_proxy_that_does_not_load_a_renamed_route_leaves_the_release_working_however_long_and_it_is_finished_once_it_loads(
    record: Record,
) -> None:
    worker, _, proxy = serving_a(record)
    request = record.write(MOVE_B, CALLER, None)
    proxy.holds_delivery = True
    assert [worker.work_next() for _ in range(6)] == [True] * 6
    held = kept_of(record, request.id)
    assert held.error is not None and "did not load the routes file" in held.error
    assert (
        held.stands,
        {each.ended for each in held.attempts},
        proxy.loaded_to(WEB_ADDRESS),
        sorted(proxy.host.instances),
    ) == (
        Stands.WORKING,
        {"unfinished"},
        "a",
        ["a", NEW],
    )
    proxy.holds_delivery = False
    assert (worker.work_next(), worker.work_next()) == (True, False)
    kept = kept_of(record, request.id)
    assert kept.answer is not None
    assert (kept.stands, kept.answer["outcome"], list(proxy.host.instances)) == (Stands.DONE, "switched", [NEW])


def test_ending_maintenance_on_a_lane_already_out_ends_as_it_would_have_over_a_cancel_recorded_just_before(
    record: Record,
) -> None:
    worker, _, proxy = serving_a(record)
    request = record.write(END, CALLER, None)
    end = record.end

    def end_just_after_a_cancel(
        attempt: int, stands: Stands, answer: dict[str, Any] | None, error: str | None, *, decided: Verdict | None = None
    ) -> bool:
        record.cancel(request.id, BY_HAND)
        return end(attempt, stands, answer, error, decided=decided)

    record.end = end_just_after_a_cancel
    assert worker.work_next() is True
    kept = kept_of(record, request.id)
    assert (kept.stands, kept.cancel_asked_by, kept.cancel_refused, proxy.host.actions) == (Stands.DONE, BY_HAND, None, [])


def test_a_left_over_candidate_whose_rename_lands_while_recovery_is_cleaning_it_up_is_kept_and_its_release_finished(
    record: Record,
) -> None:
    worker, lanes, proxy = serving_a(record)
    request = killed_while_checking(record, lanes, proxy)
    discard = proxy.gate.discard

    def the_rename_sent_before_the_kill_lands_first(web_address: str, generation: str, attempt: int, candidate: str) -> GateAnswer:
        if proxy.written[web_address] == "a":
            proxy.gate.switch(web_address, generation, 0, NEW)
            proxy.loaded[web_address] = LoadedRoute(NEW, RouteStatus.ENABLED)
        return discard(web_address, generation, attempt, candidate)

    proxy.gate.discard = the_rename_sent_before_the_kill_lands_first
    assert worker.work_next() is True
    kept = kept_of(record, request)
    assert kept.answer is not None
    assert (kept.stands, kept.answer["outcome"], proxy.written, list(proxy.host.instances)) == (
        Stands.DONE,
        "switched",
        {WEB_ADDRESS: NEW},
        [NEW],
    )


def test_a_switch_whose_reply_is_lost_is_asked_of_the_gate_and_the_release_is_finished_as_switched_with_one_rename(
    record: Record,
) -> None:
    worker, _, proxy = serving_a(record)
    request = record.write(MOVE_B, CALLER, None)
    switch, lost = proxy.switch, list[bool]()

    def switch_and_lose_the_reply(web_address: str, generation: str, attempt: int, candidate: str, port: int = 80) -> GateAnswer:
        answer = switch(web_address, generation, attempt, candidate, port)
        if not lost:
            lost.append(True)
            raise ContainerHostError("Running flock in launchplane-proxy on test failed: the connection was lost")
        return answer

    proxy.switch = switch_and_lose_the_reply
    while worker.work_next():
        pass
    kept = kept_of(record, request.id)
    assert kept.answer is not None
    assert (kept.stands, kept.answer["outcome"], [each.ended for each in kept.attempts], list(proxy.host.instances)) == (
        Stands.DONE,
        "switched",
        ["unfinished", "done"],
        [NEW],
    )
    assert [action for action in proxy.host.actions if action.startswith("route")] == [f"route {NEW}"]


def test_a_cancel_on_record_with_a_host_that_cannot_be_read_wins_at_the_gate_and_nothing_is_ended_until_the_host_reads(
    record: Record,
) -> None:
    worker, lanes, proxy = serving_a(record)
    request = killed_while_checking(record, lanes, proxy)
    read, readings = proxy.host.read, list[int]()

    def unreadable(lane: tuple[str, str] | None = None) -> OnHost:
        readings.append(1)
        raise ContainerHostError(f"Listing the containers of {lane} on test failed: connection refused")

    proxy.host.read = unreadable
    record.cancel(request, BY_HAND)
    assert [worker.work_next() for _ in range(6)] == [True] * 6
    during = kept_of(record, request)
    assert during.error is not None and "connection refused" in during.error
    assert (during.stands, len(readings) <= 12, sorted(proxy.host.instances)) == (Stands.WORKING, True, ["a", NEW])
    proxy.host.read = read
    assert (worker.work_next(), worker.work_next()) == (True, False)
    assert (kept_of(record, request).stands, list(proxy.host.instances)) == (Stands.CANCELLED, ["a"])


DECIDED_AT_THE_GATE: dict[str, tuple[Callable[[PretendGate, str], object], Stands, list[str]]] = {
    "committed is finished": (lambda gate, generation: gate.switch(WEB_ADDRESS, generation, 1, NEW), Stands.DONE, [NEW]),
    "a cancel that won is put back": (lambda gate, generation: gate.abandon(WEB_ADDRESS, generation), Stands.CANCELLED, ["a"]),
}
DECIDED = pytest.mark.parametrize(("decide", "stands", "instances"), DECIDED_AT_THE_GATE.values(), ids=DECIDED_AT_THE_GATE.keys())


def test_a_call_to_the_host_that_got_no_answer_before_the_switch_leaves_the_move_working_and_it_is_finished_when_it_does(
    record: Record,
) -> None:
    worker, _, proxy = serving_a(record)
    switch, lost = proxy.switch, [True]

    def switch_whose_reply_is_lost_once(
        web_address: str, generation: str, attempt: int, candidate: str, port: int = 80
    ) -> GateAnswer:
        if lost.pop() if lost else False:
            raise ContainerHostError("Running flock in the proxy on test failed: timed out")
        return switch(web_address, generation, attempt, candidate, port)

    proxy.switch = switch_whose_reply_is_lost_once
    request = record.write(MOVE_B, CALLER, None)
    assert worker.work_next() is True
    during = kept_of(record, request.id)
    assert (during.stands, [each.ended for each in during.attempts]) == (Stands.WORKING, ["unfinished"])
    while worker.work_next():
        pass
    kept = kept_of(record, request.id)
    assert (kept.stands, [each.ended for each in kept.attempts], len(proxy.host.instances)) == (
        Stands.DONE,
        ["unfinished", "done"],
        1,
    )


def refusing(what: str) -> Callable[..., NoReturn]:
    def refuse(*_given: object) -> NoReturn:
        raise ContainerHostRefused(f"{what} on test was refused: 409 Conflict")

    return refuse


def test_a_move_the_host_refuses_before_the_switch_ends_failed_only_once_its_candidate_is_removed(record: Record) -> None:
    worker, _, proxy = serving_a(record)
    proxy.switch = refusing("The switch")
    request = record.write(MOVE_B, CALLER, None)
    assert (worker.work_next(), worker.work_next()) == (True, False)
    kept = kept_of(record, request.id)
    assert (kept.stands, list(proxy.host.instances), proxy.gate.of(request.generation).fenced) == (Stands.FAILED, ["a"], 1)


def test_a_move_that_failed_before_the_switch_and_whose_candidate_cannot_be_removed_stays_working(record: Record) -> None:
    worker, _, proxy = serving_a(record)
    proxy.switch = refusing("The switch")
    proxy.host.retire_instance = refusing("Stopping and removing the candidate")
    request = record.write(MOVE_B, CALLER, None)
    assert worker.work_next() is True
    kept = kept_of(record, request.id)
    assert kept.error is not None and "could not be removed" in kept.error
    assert (kept.stands, sorted(proxy.host.instances)) == (Stands.WORKING, ["a", NEW])


def test_a_move_that_failed_with_a_cancel_on_record_the_gate_had_not_decided_ends_cancelled_and_never_failed(
    record: Record,
) -> None:
    worker, _, proxy = serving_a(record)
    request = record.write(MOVE_B, CALLER, None)
    abandon, refused = proxy.gate.abandon, [True]

    def abandon_refused_once(web_address: str, generation: str) -> GateAnswer:
        if refused.pop() if refused else False:
            raise ContainerHostRefused("Running flock in the proxy on test was refused: 409 Conflict")
        return abandon(web_address, generation)

    proxy.gate.abandon = abandon_refused_once

    def cancel_while_checking(_container: str) -> None:
        record.cancel(request.id, BY_HAND)

    proxy.while_checking = cancel_while_checking
    while worker.work_next():
        pass
    kept = kept_of(record, request.id)
    assert (kept.stands, kept.cancel_refused, list(proxy.host.instances)) == (Stands.CANCELLED, None, ["a"])


def test_a_refused_listing_after_a_same_build_repair_leaves_its_background_service_running(record: Record) -> None:
    proxy = lane_brought_up_with_a()
    host = proxy.host
    host.background_services.clear()
    read = host.read

    def read_after_repair(lane: tuple[str, str] | None = None) -> OnHost:
        if host.background_services:
            host.read = read
            raise ContainerHostRefused("Listing the containers was refused")
        return read(lane)

    host.read = read_after_repair
    worker = Worker(record, lanes_on(proxy), NO_SECRETS)
    request = record.write(MOVE_B.model_copy(update={"build": "site:a"}), CALLER, None)
    assert worker.work_next() and kept_of(record, request.id).stands is Stands.WORKING
    [service] = host.background_services.values()
    assert (service.generation, service.state) == (request.generation, InstanceState.RUNNING)
    assert worker.work_next() and kept_of(record, request.id).stands is Stands.DONE
