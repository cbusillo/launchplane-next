from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from launchplane.act import Cancelled, Lanes, Stopped, Waiting
from launchplane.container_host import ContainerHost
from launchplane.copying import Copying, decide
from launchplane.docker_answers import ContainerHostRefused
from launchplane.instance import BACK_SOON, DataSet, InstanceState, Reading, Verdict
from launchplane.judge import Condition, Work, judge
from launchplane.page import cards
from launchplane.plan import lane_data_set
from launchplane.product import Database, Product
from launchplane.proxy import ProxyError
from launchplane.record import Asked, Record, Stands
from launchplane.steps import CloneDataSet, CopyOutcome, GiveUp, StopPart
from launchplane.storage import Storage
from launchplane.telling import Witness
from launchplane.worker import Worker
from tests.given_secrets import NO_SECRETS
from tests.odoo_product import BUILD_A, TK
from tests.pretend_host import (
    EARLIER,
    GENERATION,
    SINCE,
    WEB_ADDRESS,
    Given,
    LaunchplaneKilled,
    PretendHost,
    PretendProxy,
    data_set_named,
    lane_instance,
    lanes_on,
    numbered_names,
    on_data,
)
from tests.recording_docker import as_docker_client
from tests.test_container_host import container
from tests.test_worker import CALLER, kept_of

RUNNING, STOPPED = InstanceState.RUNNING, InstanceState.STOPPED
DATABASE = "database-data-1"
SOURCE = ("volume-data-1", "files-data-1")
WITH_A_DATABASE = Product(database=Database(image="postgres:18"))


def first(number: int = 1, **more: Any) -> Witness:  # noqa: ANN401 whatever a witness takes
    return Witness(generation=GENERATION, attempt=number, **more)


# One lane of the Odoo kind, serving: a database volume and a files volume, one instance, no background service.
def serving() -> tuple[Lanes, PretendProxy, str]:
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, TK)
    lanes.move(BUILD_A, EARLIER, 1)
    proxy.host.actions.clear()
    return lanes, proxy, proxy.written[WEB_ADDRESS]


def copy_on(proxy: PretendProxy) -> DataSet:
    [copy] = [each for each in proxy.host.data_sets.values() if each.copy_of is not None]
    return copy


def frozen(web: str) -> list[str]:
    return ["show back soon", f"stop {web}", f"stop database {DATABASE}"]


def brought_back(web: str) -> list[str]:
    return [f"start database {DATABASE}", f"await {DATABASE}", f"start {web}", f"check {web}/web/login", f"route {web}"]


def test_a_whole_copy_is_made_of_both_stopped_volumes_and_visitors_return_to_the_same_instance_with_no_release() -> None:
    lanes, proxy, web = serving()
    result = lanes.copy("site", "testing", GENERATION, first())
    copy = copy_on(proxy)
    made = [f"volume {copy.data_set}", f"files {copy.data_set}"]
    assert proxy.host.actions == [*made, *frozen(web), f"clone data-1 to {copy.data_set}", *brought_back(web)]
    assert (result.outcome, result.container_receiving_visitors, result.data_set, result.copied_to, result.error) == (
        CopyOutcome.COPIED,
        web,
        "data-1",
        copy.data_set,
        None,
    )
    assert (copy.is_whole_copy, copy.networks, copy.databases) == (True, (), ())
    assert (proxy.loaded_to(WEB_ADDRESS), proxy.gate.verdict(WEB_ADDRESS, GENERATION).verdict) == (web, Verdict.NONE)
    assert [each.condition for each in lanes.read_status().lanes] == [Condition.GOOD]


def test_a_back_soon_route_the_proxy_has_not_loaded_stops_nothing_and_copies_nothing() -> None:
    lanes, proxy, _ = serving()
    proxy.holds_delivery = True
    with pytest.raises(ProxyError, match="did not load"):
        lanes.copy("site", "testing", GENERATION, first())
    assert proxy.host.actions[2:] == ["show back soon"]


def frozen_by_this_request(given: Given) -> Copying:
    proxy = given.proxy()
    proxy.edited[WEB_ADDRESS] = (BACK_SOON, f"{BACK_SOON} {GENERATION} 1")
    reading = Reading(SINCE, proxy.read(), proxy.host.read()).lane("site", "testing")
    return Copying(judge(reading, WITH_A_DATABASE, Work.COPY), WITH_A_DATABASE, GENERATION, "fresh", ())


def lane_web(state: InstanceState) -> Any:  # noqa: ANN401 a part of a given lane
    return on_data(lane_instance("web", "b", state), "d1")


def copy_of_d1(**more: object) -> DataSet:
    made = DataSet(product="site", lane="testing", data_set="d2", networks=(), volumes=("volume-d2",), databases=())
    return made.model_copy(update={"generation": GENERATION, "copy_of": "d1"} | more)


IN_MAINTENANCE = (BACK_SOON, BACK_SOON)


def test_a_writer_that_still_runs_is_stopped_before_anything_is_copied() -> None:
    given = Given((lane_web(RUNNING),), IN_MAINTENANCE, data_sets=(data_set_named("d1"), copy_of_d1()))
    assert decide(frozen_by_this_request(given)) == StopPart("web")


def test_a_database_server_that_did_not_stop_cleanly_is_never_copied() -> None:
    given = Given((lane_web(STOPPED),), IN_MAINTENANCE, data_sets=(data_set_named("d1", STOPPED, exit_code=137), copy_of_d1()))
    step = decide(frozen_by_this_request(given))
    assert isinstance(step, GiveUp) and "did not stop cleanly: it exited with code 137" in step.why


def test_one_clone_uses_the_stopped_source_named_by_the_request() -> None:
    given = Given((lane_web(STOPPED),), IN_MAINTENANCE, data_sets=(data_set_named("d1", STOPPED), copy_of_d1()))
    assert decide(frozen_by_this_request(given)) == CloneDataSet("site", "testing", "d1", "d2", GENERATION, ("volume-d1",))


def test_a_copy_whose_volume_is_a_volume_of_what_it_copies_is_given_up_before_anything_is_written() -> None:
    given = Given(
        (lane_web(STOPPED),), IN_MAINTENANCE, data_sets=(data_set_named("d1", STOPPED), copy_of_d1(volumes=("volume-d1",)))
    )
    step = decide(frozen_by_this_request(given))
    assert isinstance(step, GiveUp) and "do not have distinct matching volumes" in step.why


def test_a_lane_starts_on_its_own_data_set_and_never_on_a_copy_or_on_what_was_left_of_one() -> None:
    lane = Given(data_sets=(data_set_named("d1"), copy_of_d1())).reading()
    only_a_copy = Given(data_sets=(copy_of_d1(),)).reading()
    assert (lane_data_set(lane, "fresh"), lane_data_set(only_a_copy, "fresh")) == ("d1", "fresh")


def test_an_unclean_stop_gives_the_copy_up_and_the_lane_comes_back_with_nothing_copied() -> None:
    lanes, proxy, web_part = serving()
    proxy.host.databases_that_must_be_killed = {DATABASE}
    result = lanes.copy("site", "testing", GENERATION, first())
    assert proxy.host.actions[2:] == [*frozen(web_part), *brought_back(web_part)]
    assert (result.outcome, proxy.loaded_to(WEB_ADDRESS), copy_on(proxy).is_whole_copy) == (CopyOutcome.NOT_COPIED, web_part, False)
    assert "did not stop cleanly" in (result.error or "")


def test_a_refused_clone_is_never_whole_and_the_lane_comes_back() -> None:
    lanes, proxy, web_part = serving()
    proxy.host.copies_refused = {"data-21"}
    result = lanes.copy("site", "testing", GENERATION, first())
    assert proxy.host.actions[-5:] == brought_back(web_part)
    assert (result.outcome, copy_on(proxy).is_whole_copy) == (CopyOutcome.NOT_COPIED, False)
    assert "no space left" in (result.error or "")


def test_a_kill_after_both_volumes_were_copied_still_ends_as_copied_from_what_the_host_shows() -> None:
    lanes, proxy, web_part = serving()
    proxy.host.killed_after = 6
    with pytest.raises(LaunchplaneKilled):
        lanes.copy("site", "testing", GENERATION, first())
    proxy.host.killed_after = None
    proxy.host.actions.clear()
    result = lanes.copy("site", "testing", GENERATION, first(2))
    assert (result.outcome, proxy.host.actions) == (CopyOutcome.COPIED, brought_back(web_part))


def test_a_cancel_during_the_copy_brings_the_same_instance_back_and_keeps_what_was_copied() -> None:
    lanes, proxy, web_part = serving()

    def asked_once_a_volume_is_copied() -> bool:
        return any(each.startswith("clone ") for each in proxy.host.actions)

    with pytest.raises(Cancelled) as cancelled:
        lanes.copy("site", "testing", GENERATION, first(cancel_asked=asked_once_a_volume_is_copied))
    assert proxy.host.actions[-5:] == brought_back(web_part)
    assert (cancelled.value.put_back.data_sets_kept, copy_on(proxy).is_whole_copy) == (["data-21"], True)
    assert proxy.loaded_to(WEB_ADDRESS) == web_part


def test_a_lane_another_request_put_in_maintenance_is_left_as_it_is() -> None:
    lanes, proxy, _ = serving()
    lanes.begin_maintenance("site", "testing")
    proxy.host.actions.clear()
    with pytest.raises(Stopped, match="this request did not put it there"):
        lanes.copy("site", "testing", GENERATION, first())
    assert (proxy.host.actions, proxy.written[WEB_ADDRESS]) == ([], BACK_SOON)


def test_while_the_instance_fails_its_check_the_back_soon_page_stays_and_the_request_waits_to_try_again() -> None:
    lanes, proxy, web_part = serving()
    proxy.failing = {web_part}
    with pytest.raises(Waiting, match="could not be brought back yet"):
        lanes.copy("site", "testing", GENERATION, first())
    assert (proxy.written[WEB_ADDRESS], proxy.host.is_in(web_part, STOPPED)) == (BACK_SOON, True)
    proxy.failing.clear()
    result = lanes.copy("site", "testing", GENERATION, first(2))
    assert (result.outcome, proxy.loaded_to(WEB_ADDRESS)) == (CopyOutcome.COPIED, web_part)


@pytest.mark.parametrize(
    "mount",
    [
        {"Name": "files", "Source": "/var/lib/docker/volumes/files/_data"},
        {"Source": "/srv/launchplane/data/d1/database"},
        {"Name": "other-volume", "Source": "/var/lib/docker/volumes/other-volume/_data"},
    ],
)
def test_an_unlabelled_writer_on_either_volume_or_its_backing_directory_refuses_the_entire_snapshot(mount: dict[str, str]) -> None:
    writer: dict[str, object] = container("other-writer", "web", [], [mount | {"Destination": "/data"}]) | {
        "Labels": dict[str, str]()
    }
    alias = {"Name": "other-volume", "Driver": "local", "Options": {"device": "/srv/launchplane/data/d1/files"}}

    def running(**_options: object) -> list[dict[str, object]]:
        return [writer]

    api = SimpleNamespace(containers=running, volumes=lambda: {"Volumes": [alias | {"Labels": None}]})
    host = ContainerHost(as_docker_client(SimpleNamespace(api=api, containers=SimpleNamespace(list=Mock(return_value=[])))), "test")
    host.storage = Storage("pool/guest", lambda *_: "")
    copy = CloneDataSet("shop", "testing", "d1", "d2", GENERATION, ("database", "files"))
    with pytest.raises(ContainerHostRefused, match="other-writer holds a mount"):
        host.clone_data_set(copy)


def worked(record: Record, refused: set[str]) -> tuple[Any, Lanes]:
    proxy = PretendProxy(PretendHost())
    lanes = Lanes(
        proxy.host, proxy, lambda _product: TK, numbered_names(), read_unfinished=record.unfinished, read_ended=record.ended_lately
    )
    lanes.move(BUILD_A, EARLIER, 1)
    proxy.host.copies_refused = refused
    request = record.write(Asked(product="site", lane="testing", work=Work.COPY), CALLER, None)
    assert Worker(record, lanes, NO_SECRETS).work_next()
    return kept_of(record, request.id), lanes


def test_a_copy_asked_for_is_worked_as_a_request_and_ends_done_with_where_the_copy_is(record: Record) -> None:
    kept, lanes = worked(record, set())
    assert (kept.stands, kept.answer and kept.answer["outcome"], kept.answer and kept.answer["copied_to"]) == (
        Stands.DONE,
        "copied",
        "data-21",
    )
    rows = [row for card in cards(lanes.read_status()) for row in card.rows if row.name == "Data set"]
    assert (
        "".join(piece.text for piece in rows[0].value)
        == "data-21 is a whole copy of data-1, kept offline: no instance is started on it"
    )


def test_a_copy_that_was_not_finished_ends_its_request_as_failed_with_why_and_the_page_says_what_was_left(record: Record) -> None:
    kept, lanes = worked(record, {"data-21"})
    assert (kept.stands, kept.answer and kept.answer["outcome"]) == (Stands.FAILED, "not copied")
    assert "no space left" in (kept.error or "")
    assert "What was copied is kept, and no instance is started on it." in (kept.error or "")
    rows = [row for card in cards(lanes.read_status()) for row in card.rows if row.name == "Data set"]
    assert "is a copy, not whole, of data-1" in "".join(piece.text for piece in rows[0].value)


def test_a_data_set_is_not_deleted_while_a_copy_of_it_is_on_the_host_and_goes_once_the_copy_has() -> None:
    lanes, proxy, _ = serving()
    copied_to = lanes.copy("site", "testing", GENERATION, first()).copied_to
    proxy.host.actions.clear()
    with pytest.raises(Stopped, match=f"The data set data-1 has the copy {copied_to}.* Delete the copy first, by name"):
        lanes.retire("site", "testing", "data-1")
    assert not [each for each in proxy.host.actions if each.startswith("delete")]
    lanes.retire("site", "testing", copied_to)
    lanes.retire("site", "testing", "data-1")
    assert (proxy.host.actions[-2:], proxy.host.data_sets) == ([f"delete {copied_to}", "delete data-1"], {})


def test_a_start_docker_refuses_once_while_the_lane_is_brought_back_keeps_the_request_working_until_the_lane_serves(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = PretendProxy(PretendHost())
    lanes = Lanes(proxy.host, proxy, lambda _product: TK, numbered_names(), read_unfinished=record.unfinished)
    lanes.move(BUILD_A, EARLIER, 1)
    web_part, start = proxy.written[WEB_ADDRESS], proxy.host.start_database
    refusals = iter(["500 Server Error: Internal Server Error"])

    def refused_once(database: str) -> None:
        if (refusal := next(refusals, None)) is not None:
            raise ContainerHostRefused(f"Starting the database {database} was refused: {refusal}")
        start(database)

    monkeypatch.setattr(proxy.host, "start_database", refused_once)
    request = record.write(Asked(product="site", lane="testing", work=Work.COPY), CALLER, None)
    worker = Worker(record, lanes, NO_SECRETS)
    assert worker.work_next()
    waiting = kept_of(record, request.id)
    assert (waiting.stands, proxy.written[WEB_ADDRESS]) == (Stands.WORKING, BACK_SOON)
    assert "was refused: 500 Server Error" in (waiting.error or "") and "tried again until it is back" in (waiting.error or "")
    assert worker.work_next()
    ended = kept_of(record, request.id)
    assert (ended.stands, ended.answer and ended.answer["outcome"], proxy.loaded_to(WEB_ADDRESS)) == (
        Stands.DONE,
        "copied",
        web_part,
    )


def test_a_refusal_before_the_back_soon_page_shows_fails_the_request_with_the_lane_still_serving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes, proxy, web_part = serving()

    def refuse(*_volume: object) -> None:
        raise ContainerHostRefused("Making the database volume was refused: no space left on device")

    monkeypatch.setattr(proxy.host, "create_data_set_volume", refuse)
    with pytest.raises(ContainerHostRefused, match="no space left"):
        lanes.copy("site", "testing", GENERATION, first())
    assert (proxy.host.actions, proxy.loaded_to(WEB_ADDRESS)) == ([], web_part)


def test_retry_after_traffic_returns_keeps_serving_when_the_clones_files_volume_is_missing() -> None:
    lanes, proxy, web = serving()
    result = lanes.copy("site", "testing", GENERATION, first())
    copy = copy_on(proxy)
    proxy.host.change_data_set("site", "testing", copy.data_set, files=())
    proxy.host.actions.clear()
    retry = lanes.copy("site", "testing", GENERATION, first(2))
    assert (retry.outcome, retry.copied_to, retry.container_receiving_visitors) == (CopyOutcome.NOT_COPIED, result.copied_to, web)
    assert not proxy.host.actions
