from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from launchplane.act import Lanes, ReleaseWriteCheck, Stopped
from launchplane.container_host import ContainerHost, data_set_labels
from launchplane.data_set import FIRST_SET_UP_SCRIPT, SET_UP_COMPLETE, SET_UP_PATH, SET_UP_SCRIPT
from launchplane.docker_answers import GENERATION_LABEL, PART_LABEL, CommandResult, ContainerHostError, ContainerHostRefused
from launchplane.instance import SITE_LANE_VARIABLE, InstanceState, LaneBuild, new_generation, web_address_of
from launchplane.judge import Work
from launchplane.odoo import FILES_FOUND
from launchplane.product import Product
from launchplane.record import Event, Kept, Request, Stands
from launchplane.steps import Initialize, Outcome
from launchplane.telling import NOBODY, Witness
from launchplane.worker import Worker
from tests.bed_odoo import ADMIN_PASSWORD
from tests.given_secrets import GivenSecrets
from tests.odoo_product import TK, first_start_product
from tests.pretend_host import D1, EARLIER, GENERATION, SINCE, Given, lanes_on
from tests.recorded_git_host import RUN
from tests.recording_docker import RecordingContainer, RecordingDocker
from tests.test_container_host import given_to, read
from tests.test_odoo_kind import BUILD_A, D1_WITH_FILES, OLD_WITH_FILES, SERVING


@pytest.mark.parametrize("product", [first_start_product(), TK, Product()], ids=["opt-in", "legacy", "website"])
def test_only_an_opted_in_first_move_initializes_before_web_and_repeats_leave_it_alone(product: Product) -> None:
    proxy = Given().proxy()
    lanes = lanes_on(proxy, product)
    result = lanes.move(BUILD_A, GENERATION, 1)
    actions = proxy.host.actions
    starts = [action for action in actions if action.startswith("initialize ")]
    assert starts == ([f"initialize {result.data_set}"] if product.odoo and product.odoo.first_start else [])
    if starts:
        assert actions.index(starts[0]) < actions.index(f"start {result.container_receiving_visitors}")
    actions.clear()
    lanes.read_status()
    assert lanes.move(BUILD_A, EARLIER, 1).container_receiving_visitors == result.container_receiving_visitors
    assert not actions


def test_the_first_install_gets_the_lane_before_it_creates_site_content(monkeypatch: pytest.MonkeyPatch) -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "bed")
    monkeypatch.setattr(host, "run_in", Mock(return_value=CommandResult(0, "")))
    monkeypatch.setattr(host, "started_at", Mock())
    host.logins.make = Mock(return_value={})
    step = Initialize(BUILD_A, D1_WITH_FILES, ("install",))
    host.run_initializer(step, "install", "database", Witness(cancel_asked=lambda: True))
    assert given_to(docker, "install")[SITE_LANE_VARIABLE] == "testing"


def test_factory_password_is_gone_when_the_completion_row_commits() -> None:
    odoo = first_start_product().odoo
    assert odoo is not None
    transaction = odoo.initialize("one")[-1].split("<<'ODOO'\n")[1].removesuffix("ODOO\n")
    env = MagicMock()
    factory = SimpleNamespace(password=ADMIN_PASSWORD)
    parameters = Mock()
    env.ref.return_value = factory
    env.__getitem__.side_effect = {"ir.config_parameter": parameters}.__getitem__

    def commit() -> None:
        assert factory.password != ADMIN_PASSWORD
        parameters.set_str.assert_called_once_with("launchplane.first_start", "one")

    env.cr.commit.side_effect = commit
    exec(transaction, {"env": env})  # noqa: S102 run the transaction against the recording cursor
    env.cr.commit.assert_called_once()
    env.ref.assert_called_with("base.user_admin")


@pytest.mark.parametrize("state", ["running", "exited"])
@pytest.mark.parametrize("committed", [True, False])
@pytest.mark.parametrize("cancel", [True, False])
def test_an_interrupted_writer_never_rejoins_and_only_its_commit_keeps_the_pair(
    state: str, committed: bool, cancel: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    writer = RecordingContainer("old", data_set_labels("site", "testing", "d1") | {PART_LABEL: "initializer"}, [], {}, status=state)
    monkeypatch.setattr(host, "find_container", Mock(return_value=writer))
    monkeypatch.setattr(host, "await_database", Mock())
    host.logins.read_logins = Mock(return_value=[])

    def read_commit(_database: str, _command: list[str]) -> CommandResult:
        assert writer.status == "exited"
        return CommandResult(0, "t" if committed else "f")

    monkeypatch.setattr(host, "run_in", read_commit)
    start, aside = Mock(), Mock()
    monkeypatch.setattr(host, "run_initializer", start)
    monkeypatch.setattr(host, "set_aside", aside)
    step = Initialize(BUILD_A, D1, () if cancel else ("install",))
    host.initialize(step, Witness(cancel_asked=lambda: cancel))
    start.assert_not_called()
    assert aside.call_args_list == ([] if committed else [call(step, unfinished=True)])
    assert writer.removed


@pytest.mark.parametrize("committed", [True, False])
def test_a_known_initializer_error_is_reported_only_when_its_transaction_did_not_commit(
    committed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    monkeypatch.setattr(host, "await_database", Mock())
    host.logins.read_logins = Mock(return_value=[])
    responses = iter([False, committed])
    monkeypatch.setattr(host, "first_start_committed", Mock(side_effect=responses))
    install, aside = Mock(return_value="initialization refused"), Mock()
    monkeypatch.setattr(host, "run_initializer", install)
    monkeypatch.setattr(host, "set_aside", aside)
    step = Initialize(BUILD_A, D1, ("install",))
    if committed:
        host.initialize(step, NOBODY)
        aside.assert_not_called()
    else:
        with pytest.raises(ContainerHostRefused, match="initialization refused"):
            host.initialize(step, NOBODY)
        aside.assert_called_once_with(step, unfinished=False)
    install.assert_called_once()


@pytest.mark.parametrize(
    ("code", "out_of_memory", "restarted", "said"),
    [
        (255, False, False, "no.such.model"),
        (137, True, False, "ran out of memory"),
        (137, False, False, None),
        (255, False, True, None),
    ],
    ids=["broken module", "out of memory", "killed from outside", "database restarted"],
)
def test_only_an_install_that_ended_by_itself_counts_as_failed(
    *, code: int, out_of_memory: bool, restarted: bool, said: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    writer = Mock(status="exited", attrs={"State": {"OOMKilled": out_of_memory}})
    writer.wait.return_value = {"StatusCode": code}
    writer.logs.return_value = b"KeyError: 'no.such.model'"
    monkeypatch.setattr(host, "run_in", Mock(return_value=CommandResult(0, "")))
    monkeypatch.setattr(host, "run_part", Mock(return_value=writer))
    monkeypatch.setattr(host, "started_at", Mock(side_effect=["before", "after" if restarted else "before"]))
    refusal = host.run_initializer(Initialize(BUILD_A, D1_WITH_FILES, ("install",)), "install", "database", NOBODY)
    assert (refusal is None) if said is None else (said in (refusal or ""))


@pytest.mark.parametrize("code", [None, FILES_FOUND, 255, 137], ids=["database not empty", "files not empty", "failed", "killed"])
def test_only_a_pair_the_install_ran_in_may_be_deleted_later(code: int | None, monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    writer = None if code is None else Mock(attrs={"State": {"ExitCode": code}})
    monkeypatch.setattr(host, "find_container", Mock(side_effect=[None, writer, writer]))
    monkeypatch.setattr(host, "retire_container", Mock())
    monkeypatch.setattr(host, "await_database", Mock())
    monkeypatch.setattr(host, "first_start_committed", Mock(return_value=False))
    monkeypatch.setattr(host, "run_initializer", Mock(return_value=None))
    host.logins.read_logins = Mock(return_value=[])
    aside = Mock()
    monkeypatch.setattr(host, "mark_set_aside", aside)
    host.initialize(Initialize(BUILD_A, D1, ("install",)), NOBODY)
    assert aside.call_args.kwargs == {"unfinished": code in (255, 137)}


@pytest.mark.parametrize("refused", [True, False], ids=["failed", "interrupted"])
def test_a_first_install_that_never_finishes_stops_and_keeps_one_broken_pair(
    *, refused: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = Given().proxy()
    lanes = lanes_on(proxy, first_start_product())
    initialize = proxy.host.initialize

    def fail(step: Initialize, by: Witness) -> None:
        initialize(replace(step, command=()), by)
        if refused:
            raise ContainerHostRefused("module installation refused")

    with monkeypatch.context() as patch:
        patch.setattr(proxy.host, "initialize", fail)
        for generation in (EARLIER, GENERATION):
            ended = work_first_start(lanes, generation)
            assert ended.stands is Stands.FAILED
            assert ("installation refused" if refused else "interrupted 3 times") in (ended.error or "")
            assert len([found for found in proxy.host.data_sets.values() if found.set_aside]) == 1
    assert work_first_start(lanes, "3" * 32).stands is Stands.DONE
    assert not [found for found in proxy.host.data_sets.values() if found.set_aside]


def test_an_unreadable_completion_row_neither_starts_a_writer_nor_sets_the_pair_aside(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    monkeypatch.setattr(host, "await_database", Mock())
    monkeypatch.setattr(host, "run_in", Mock(return_value=CommandResult(1, "connection lost")))
    install, aside = Mock(), Mock()
    monkeypatch.setattr(host, "run_initializer", install)
    monkeypatch.setattr(host, "set_aside", aside)
    with pytest.raises(ContainerHostError, match="connection lost"):
        host.initialize(Initialize(BUILD_A, D1, ("install",)), NOBODY)
    install.assert_not_called()
    aside.assert_not_called()


def test_a_refused_first_start_leaves_the_lane_without_web_or_a_route(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = Given().proxy()
    monkeypatch.setattr(proxy.host, "initialize", Mock(side_effect=ContainerHostRefused("module installation refused")))
    with pytest.raises(ContainerHostRefused, match="installation refused"):
        lanes_on(proxy, first_start_product()).move(BUILD_A, GENERATION, 1)
    assert proxy.host.instances == {} and proxy.written == {}


def test_conflicting_first_start_labels_cannot_turn_an_existing_volume_into_a_virgin_pair() -> None:
    pair = f"first-{GENERATION}-1"
    labels = data_set_labels("site", "testing", pair)
    database = {"Name": "database", "Labels": labels | {GENERATION_LABEL: GENERATION}}
    files = {"Name": "files", "Labels": labels | {PART_LABEL: "files"}}
    with pytest.raises(ContainerHostError, match="labels"):
        read([], volumes=[database, files])


def test_naming_a_set_aside_pair_for_deletion_keeps_the_serving_route_and_both_pairs() -> None:
    aside = D1.model_copy(update={"data_set": "old", "set_aside": "marker"})
    proxy = Given((OLD_WITH_FILES,), SERVING, data_sets=(D1_WITH_FILES, aside)).proxy()
    with pytest.raises(Stopped, match="set aside"):
        lanes_on(proxy).retire(aside.product, "testing", aside.data_set)
    assert proxy.host.actions == []
    assert proxy.host.data_sets == {D1_WITH_FILES.data_set: D1_WITH_FILES, aside.data_set: aside}
    assert list(proxy.host.instances) == [OLD_WITH_FILES.container]


def work_first_start(
    lanes: Lanes, generation: str, *, work: Work = Work.MOVE, cancel_asked: Callable[[], bool] = lambda: False
) -> Request:
    request = Request(
        id=1,
        product=BUILD_A.product,
        lane=BUILD_A.lane,
        work=work,
        build=BUILD_A.build if work is Work.MOVE else None,
        run=RUN if work is Work.MOVE else None,
        generation=generation,
        asked_by="fixture",
        asked_at=SINCE,
        stands=Stands.WORKING,
        ended_at=None,
        answer=None,
        error=None,
        cancel_asked_at=None,
        cancel_asked_by=None,
    )
    record = Mock()
    kept = Kept(**request.model_dump(), attempts=[], events=[])
    record.read.return_value = kept
    record.end.return_value = True

    def note(attempt: int, did: str, error: str | None) -> None:
        kept.events.append(Event(id=len(kept.events) + 1, at=SINCE, attempt=attempt, did=did, error=error))

    record.note.side_effect = note

    def asked(_request_id: int) -> bool:
        return cancel_asked()

    record.cancel_asked.side_effect = asked
    worker = Worker(record, lanes, GivenSecrets())
    witness = worker.witness_of(request, 1, lambda: True, again=False)
    assert worker.ended_or_left_open(request, 1, witness, False)
    record.end.assert_called_once()
    _, stands, answer, error = record.end.call_args.args
    return request.model_copy(update={"stands": stands, "answer": answer, "error": error})


def test_fresh_ask_after_volume_refusal_initializes_the_repaired_pair_before_web(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = Given().proxy()
    lanes = lanes_on(proxy, first_start_product())
    with monkeypatch.context() as patch:
        patch.setattr(proxy.host, "create_data_set_volume", Mock(side_effect=ContainerHostRefused("volume creation refused")))
        refused = work_first_start(lanes, EARLIER)
    assert refused.stands is Stands.FAILED and refused.answer is None and "volume creation refused" in (refused.error or "")
    [partial] = lanes.read_status().reading.parts.data_sets
    assert not partial.volumes and not partial.databases
    result = work_first_start(lanes, GENERATION)
    assert result.stands is Stands.DONE and result.answer
    assert result.answer["outcome"] == Outcome.SWITCHED and result.answer["data_set"] == partial.data_set
    assert proxy.host.actions.index(f"initialize {partial.data_set}") < proxy.host.actions.index(
        f"start {result.answer['container_receiving_visitors']}"
    )


def test_a_listening_postgres_that_confirms_app_is_missing_sets_the_pair_aside(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    monkeypatch.setattr(host, "await_database", Mock())
    host.logins.read_logins = Mock(return_value=[])
    monkeypatch.setattr(host, "run_in", Mock(return_value=CommandResult(0, "missing")))
    install, aside = Mock(), Mock()
    monkeypatch.setattr(host, "run_initializer", install)
    monkeypatch.setattr(host, "set_aside", aside)
    step = Initialize(BUILD_A, D1, ("install",))
    host.initialize(step, NOBODY)
    aside.assert_called_once_with(step, unfinished=False)
    install.assert_not_called()


@pytest.mark.parametrize("setup", ["before-version", "interrupted", "completed", "legacy"])
def test_only_a_proven_incomplete_postgres_setup_sets_aside_an_unreadable_pair(setup: str, monkeypatch: pytest.MonkeyPatch) -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "bed")
    database = D1.databases[0].model_copy(update={"state": InstanceState.RESTARTING, "accepts_connections": None})
    directory = "/var/lib/postgresql/18/docker"
    files = {} if setup == "before-version" else {f"{directory}/PG_VERSION": b"18\n"}
    files[str(SET_UP_PATH)] = (SET_UP_SCRIPT if setup == "legacy" else FIRST_SET_UP_SCRIPT).encode()
    if setup == "completed":
        files[f"{directory}/{SET_UP_COMPLETE}"] = b""
    server = RecordingContainer(database.container, {}, [f"PGDATA={directory}"], files, status="restarting")
    docker.containers.by_name[database.container] = server
    found = D1.model_copy(update={"databases": (database,), "first_start_generation": GENERATION})
    await_database = Mock(side_effect=ContainerHostError("no connection"))
    aside = Mock()
    monkeypatch.setattr(host, "await_database", await_database)
    monkeypatch.setattr(host, "set_aside", aside)
    step = Initialize(BUILD_A, found, ("install",), unopened=True)
    original = files.copy()
    if setup != "completed":
        host.initialize(step, NOBODY)
        assert server.status == "exited"
        aside.assert_called_once_with(step)
        await_database.assert_not_called()
    else:
        with pytest.raises(ContainerHostError, match="no connection"):
            host.initialize(step, NOBODY)
        assert server.status == "restarting"
        aside.assert_not_called()
    assert server.files == original and not server.removed


def test_a_routed_first_start_with_a_restarting_database_is_not_replaced() -> None:
    database = D1_WITH_FILES.databases[0].model_copy(update={"state": InstanceState.RESTARTING, "accepts_connections": None})
    found = D1_WITH_FILES.model_copy(update={"databases": (database,), "first_start_generation": EARLIER})
    proxy = Given((OLD_WITH_FILES,), SERVING, data_sets=(found,)).proxy()
    with pytest.raises(Stopped, match="is restarting"):
        lanes_on(proxy, first_start_product()).move(BUILD_A, GENERATION, 1)
    assert proxy.written and proxy.host.data_sets == {found.data_set: found}
    assert all("initialize" not in action for action in proxy.host.actions)


@pytest.mark.parametrize("history", ["record", "gate"])
def test_a_previously_served_first_start_is_not_replaced_after_retirement(history: str, monkeypatch: pytest.MonkeyPatch) -> None:
    database = D1_WITH_FILES.databases[0].model_copy(update={"state": InstanceState.RESTARTING, "accepts_connections": None})
    found = D1_WITH_FILES.model_copy(update={"databases": (database,), "first_start_generation": EARLIER})
    proxy = Given(data_sets=(found,)).proxy()
    lanes = lanes_on(proxy, first_start_product())
    if history == "record":
        monkeypatch.setattr(lanes, "first_start_recorded", Mock(return_value=True))
    else:
        proxy.gate.switch("testing.site.test", EARLIER, 1, OLD_WITH_FILES.container)
        proxy.written.clear()
        proxy.loaded.clear()
        proxy.host.actions.clear()
    with pytest.raises(Stopped, match="initialized or served before"):
        lanes.move(BUILD_A, GENERATION, 1)
    assert proxy.host.data_sets == {found.data_set: found}
    assert all("initialize" not in action for action in proxy.host.actions)


def test_a_later_move_removes_an_unheld_initializer_login_from_a_set_aside_pair() -> None:
    login = "i_interrupted"
    database = D1.databases[0].model_copy(update={"unheld_logins": (login,)})
    aside = D1.model_copy(update={"set_aside": "marker", "databases": (database,), "first_start_generation": EARLIER})
    proxy = Given(data_sets=(aside,)).proxy()
    lanes_on(proxy, first_start_product()).move(BUILD_A, GENERATION, 1)
    assert proxy.host.unheld_logins(database.container) == []


def test_lost_reply_to_setting_a_pair_aside_cannot_leave_its_initializer_login_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    witness = Witness(cancel_asked=lambda: True)
    enabled = {"i_other"}

    def uncommitted(_database: str, _pair: str, login: str) -> bool:
        enabled.add(login)
        return False

    def read_logins(_database: str) -> list[str]:
        return list(enabled)

    def remove(_database: str, logins: list[str], _by: Witness) -> None:
        enabled.difference_update(logins)

    monkeypatch.setattr(host, "await_database", Mock())
    monkeypatch.setattr(host, "first_start_committed", uncommitted)
    host.logins.read_logins = Mock(side_effect=read_logins)
    host.logins.remove = Mock(side_effect=remove)
    monkeypatch.setattr(host, "set_aside", Mock(side_effect=ContainerHostError("reply lost")))
    with pytest.raises(ContainerHostError, match="reply lost"):
        host.initialize(Initialize(BUILD_A, D1, ()), witness)
    assert enabled == {"i_other"}


@pytest.mark.parametrize("retry", [False, True], ids=["first-move", "retry"])
def test_cancel_before_postgres_reports_the_pair_it_set_aside(retry: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = Given().proxy()
    lanes = lanes_on(proxy, first_start_product())
    pair: str | None = None
    if retry:
        with monkeypatch.context() as patch:
            patch.setattr(proxy.host, "create_data_set_volume", Mock(side_effect=ContainerHostRefused("volume refused")))
            refused = work_first_start(lanes, EARLIER)
        assert refused.stands is Stands.FAILED and refused.answer is None
        [original] = lanes.read_status().reading.parts.data_sets
        pair = original.data_set

    def cancel_after_volume() -> bool:
        nonlocal pair
        pairs = lanes.read_status().reading.parts.data_sets
        if not pairs:
            return False
        [partial] = pairs
        if not partial.volumes:
            return False
        assert pair in (None, partial.data_set) and not partial.initializer and not partial.databases
        pair = partial.data_set
        return True

    cancelled = work_first_start(lanes, GENERATION, cancel_asked=cancel_after_volume)
    assert cancelled.stands is Stands.CANCELLED and cancelled.answer
    [kept] = lanes.read_status().reading.parts.data_sets
    assert kept.data_set == pair and kept.set_aside and kept.volumes and not kept.databases
    assert any(kept.data_set in line and "set aside" in line for line in cancelled.answer["put_back"])
    moved = work_first_start(lanes, new_generation())
    assert moved.stands is Stands.DONE and moved.answer
    assert moved.answer["outcome"] == Outcome.SWITCHED and moved.answer["data_set"] != pair


def test_retire_keeping_partial_volumes_never_initializes_them_on_a_later_move(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = Given().proxy()
    lanes = lanes_on(proxy, first_start_product())
    with monkeypatch.context() as patch:
        patch.setattr(proxy.host, "create_database", Mock(side_effect=ContainerHostRefused("database refused")))
        refused = work_first_start(lanes, EARLIER)
    assert refused.stands is Stands.FAILED and refused.answer is None
    [original] = lanes.read_status().reading.parts.data_sets
    assert original.volumes and original.files and not original.databases
    retired = work_first_start(lanes, GENERATION, work=Work.RETIRE)
    assert retired.stands is Stands.DONE and retired.answer
    assert retired.answer["kept_data_sets"] == [original.data_set]
    [kept] = lanes.read_status().reading.parts.data_sets
    assert kept.data_set == original.data_set and kept.set_aside
    moved = work_first_start(lanes, new_generation())
    kept = proxy.host.data_sets[original.data_set]
    assert moved.stands is Stands.DONE and moved.answer
    assert moved.answer["outcome"] == Outcome.SWITCHED and moved.answer["data_set"] != original.data_set
    assert kept.set_aside and not kept.commit_seen
    assert f"initialize {original.data_set}" not in proxy.host.actions
    assert (kept.volumes, kept.files) == (original.volumes, original.files)


@pytest.mark.parametrize("sized", [False, True], ids=["unsized", "sized"])
@pytest.mark.parametrize("lane", ["testing", "production"])
def test_first_move_starts_odoo_http_workers_and_routes_websockets(lane: str, sized: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = Given().proxy()
    product = first_start_product()
    if sized:
        product = product.with_lane_size({"sizing": {"cpu_millis": 4000, "memory_mib": 4096}})
    lanes = lanes_on(proxy, product)
    target = BUILD_A.model_copy(update={"lane": lane})
    start = Mock(wraps=proxy.host.start_instance)
    monkeypatch.setattr(proxy.host, "start_instance", start)
    moved = lanes.move(target, GENERATION, 1)
    [started, *_] = start.call_args.args
    assert isinstance(started, LaneBuild)
    workers = [int(value.split("=")[1]) for value in started.run.command if value.startswith("--workers=")]
    assert len(workers) == 1 and workers[0] > 0
    assert bool(started.run.limit) == sized
    assert moved.outcome == Outcome.SWITCHED
    assert moved.container_receiving_visitors in proxy.events_for
    assert f"check {moved.container_receiving_visitors}/websocket/health" in proxy.host.actions


def test_same_build_production_move_replaces_a_threaded_odoo_instance() -> None:
    proxy = Given().proxy()
    product = first_start_product()
    lanes = lanes_on(proxy, product)
    target = BUILD_A.model_copy(update={"lane": "production", "settings_revision": product.settings_revision})
    original = lanes.move(target, EARLIER, 1).container_receiving_visitors
    assert original
    proxy.host.instances[original] = proxy.host.instances[original].model_copy(update={"events": False})
    proxy.events_for.remove(original)

    verify_backup = Mock()
    moved = lanes.move_with_backup(
        target,
        GENERATION,
        1,
        Witness(generation=GENERATION, attempt=1),
        backup=(1, lambda _: None),
        check_host_backup=verify_backup,
        writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
    )
    assert moved.outcome == Outcome.SWITCHED and moved.container_receiving_visitors != original
    verify_backup.assert_called()
    assert f"check {moved.container_receiving_visitors}/websocket/health" in proxy.host.actions


@pytest.mark.parametrize("same_request", [False, True])
def test_first_production_leaves_a_failed_odoo_pair_and_starts_fresh(same_request: bool) -> None:
    proxy = Given().proxy()
    proxy.host.unopened_generations.add(GENERATION)
    product = first_start_product()
    lanes = lanes_on(proxy, product)
    target = BUILD_A.model_copy(update={"lane": "production", "settings_revision": product.settings_revision})
    old_generation = GENERATION if same_request else EARLIER
    old = D1.model_copy(
        update={
            "lane": target.lane,
            "generation": old_generation,
            "first_start_generation": old_generation,
            "set_aside": "marker",
        }
    )
    proxy.host.data_sets[old.data_set] = old
    witness = Witness(generation=GENERATION, attempt=1)
    writes = ReleaseWriteCheck(lambda _: None, lambda _: None)
    if same_request:
        address = web_address_of(target.product, target.lane)
        proxy.not_answering[address] = "The production page refused the check."
        refused = lanes.move_with_backup(
            target, GENERATION, 1, witness, backup=(1, lambda _: None), first_production=True, writes=writes
        )
        assert refused.outcome == Outcome.PUBLIC_CHECK_FAILED and address not in proxy.loaded
        proxy.not_answering.clear()
    else:
        proxy.host.data_sets[old.data_set] = old.model_copy(update={"set_aside": None})
        with pytest.raises(Stopped):
            lanes.move_with_backup(target, GENERATION, 1, witness, backup=(1, lambda _: None), first_production=True, writes=writes)
        proxy.host.data_sets[old.data_set] = old
    new = new_generation()
    moved = lanes.move_with_backup(
        target,
        new,
        2,
        Witness(generation=new, attempt=2),
        backup=(1, lambda _: None),
        first_production=True,
        writes=writes,
    )
    assert moved.outcome == Outcome.SWITCHED and moved.data_set != old.data_set
    assert proxy.host.data_sets[old.data_set] == old


@pytest.mark.parametrize("files", [False, True], ids=["database-volume", "both-volumes"])
def test_resolving_a_partial_pair_without_postgres_marks_its_original_volumes_aside(files: bool) -> None:
    pair = f"first-{GENERATION}-1"
    labels = data_set_labels(BUILD_A.product, BUILD_A.lane, pair) | {GENERATION_LABEL: GENERATION}
    volumes = [{"Name": "database-volume", "Labels": labels}]
    if files:
        volumes.append({"Name": "files-volume", "Labels": labels | {PART_LABEL: "files"}})
    [original] = read([], volumes=volumes).data_sets
    client = MagicMock()
    host = ContainerHost(client, "bed")
    host.find_container = Mock(return_value=None)

    def create_marker(name: str, **options: dict[str, str]) -> SimpleNamespace:
        volumes.append({"Name": name, "Labels": options["labels"]})
        return SimpleNamespace(attrs={"Labels": options["labels"]})

    client.volumes.create.side_effect = create_marker
    host.initialize(Initialize(BUILD_A, original, ()), NOBODY)
    [kept] = read([], volumes=volumes).data_sets
    assert kept.data_set == original.data_set and kept.set_aside
    assert (kept.volumes, kept.files) == (original.volumes, original.files)
    assert not kept.databases and not kept.initializer
    client.containers.create.assert_not_called()


def test_existing_app_without_its_access_rules_sets_aside_the_uncommitted_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "bed")
    monkeypatch.setattr(host, "await_database", Mock())
    monkeypatch.setattr(host, "first_start_committed", Mock(return_value=False))
    monkeypatch.setattr(host, "run_in", Mock(return_value=CommandResult(0, "")))
    monkeypatch.setattr(host, "started_at", Mock())
    host.logins.read = Mock(return_value=[])
    host.logins.read_logins = Mock(return_value=[])
    aside = Mock()
    monkeypatch.setattr(host, "set_aside", aside)
    step = Initialize(BUILD_A, D1_WITH_FILES, ("install",))
    host.initialize(step, NOBODY)
    aside.assert_called_once_with(step, unfinished=False)
