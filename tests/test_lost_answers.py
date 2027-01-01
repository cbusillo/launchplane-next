"""Loses one answer at a time through a whole production release, so a new call can't leave a live site closed."""

from collections.abc import Callable, Iterator
from functools import partial
from typing import Any
from unittest.mock import DEFAULT, Mock

import pytest
from requests.exceptions import ReadTimeout

from launchplane import act
from launchplane.act import MOST_STORAGE_READS, PUBLIC_REREADS, NeedsOperator, RefreshWaiting, ReleaseWriteCheck, Stopped, Waiting
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import (
    BACK_SOON,
    DataSet,
    InstanceState,
    LaneBuild,
    OnHost,
    PageFailure,
    PageState,
    Unread,
    web_address_of,
)
from launchplane.product import BackgroundService, Database, Product
from launchplane.proxy import CheckFailed
from launchplane.steps import MoveResult, Outcome, OverlayStep
from launchplane.storage import DATA
from launchplane.telling import Witness
from launchplane.worker import Worker
from tests.odoo_product import BUILD_A, BUILD_B, TK
from tests.pretend_host import EARLIER, GENERATION, PretendHost, PretendProxy, lanes_on
from tests.test_act import WORKING
from tests.test_updating import (
    CONTROL_PRODUCT,
    ControlRelease,
    first_database_release_target,
    mount_release_overlays,
    rehearsal_data,
    serving,
)

type Release = tuple[PretendProxy, str, str, Callable[[int], MoveResult]]
type Start = Callable[..., Release]

UNREAD = "Read timed out. (read timeout=5)"
MOST_ATTEMPTS = 6
# What only this pretend host has, or reads from its own memory.
NOT_CALLS = {"loaded_to", "installed"}


def by(number: int) -> Witness:
    return Witness(generation=GENERATION, attempt=number, wait_for_read=lambda: None)


def product_release(monkeypatch: pytest.MonkeyPatch, *, worker: bool) -> Release:
    product = TK.model_copy(update={"background_service": BackgroundService(command=["work"]) if worker else None})
    settings = {"lane": "production", "settings_revision": product.settings_revision}
    lanes, proxy, old = serving(BUILD_A.model_copy(update=settings), product=product)
    lanes.read_product = Mock(return_value=product)
    lanes.release_start = Mock(return_value=None)
    original = proxy.host.instances[old] = proxy.host.instances[old].model_copy(
        update={"settings_revision": product.settings_revision}
    )
    mount_release_overlays(monkeypatch, proxy)
    target = BUILD_B.model_copy(update=settings)
    writes = ReleaseWriteCheck(lambda _: None, lambda _: None)

    def go(number: int) -> MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            number,
            by(number),
            backup=(11, Mock()),
            check_host_backup=Mock(),
            original=product,
            original_instance=original,
            writes=writes,
        )

    return proxy, web_address_of(target.product, target.lane), old, go


def control_release(monkeypatch: pytest.MonkeyPatch, *, worker: bool) -> Release:
    control = ControlRelease(monkeypatch, writer=worker)

    def disarm(_database: str, *, fenced_attempt: int | None = None) -> None:
        assert fenced_attempt is None or control.receipt is None or control.receipt.attempt == fenced_attempt
        control.receipt = None

    control.barrier.disarm.side_effect = disarm

    def go(number: int) -> MoveResult:
        return control.lanes.move_with_backup(
            control.target,
            GENERATION,
            number,
            by(number),
            backup=(11, Mock()),
            check_host_backup=Mock(),
            original=control.product,
            original_instance=control.earlier,
            control_permission=control.lanes.release_start,
        )

    return control.proxy, web_address_of(CONTROL_PRODUCT, "production"), control.old, go


# As a real server's: the containers are listed, and nothing is known of what is on the disk.
def unread(found: DataSet) -> DataSet:
    nothing = {"storage_ready": False, "storage_error": UNREAD, "overlay_state": None, "testing_copy": False}
    return found.model_copy(update=nothing)


def fail_storage_read(
    monkeypatch: pytest.MonkeyPatch, proxy: PretendProxy, number: int, *, times: int = 1, only: str | None = None
) -> list[str]:
    read, inspect, calls = proxy.host.read_for_move, proxy.host.inspect_data, list[str]()

    def is_lost(name: str) -> bool:
        calls.append(name)
        return number <= len(calls) < number + times

    def read_for_move(lane: tuple[str, str] | str) -> OnHost:
        found = read(lane)
        if is_lost("read_for_move"):
            found.data_sets[:] = [unread(each) if only in (None, each.data_set) else each for each in found.data_sets]
        return found

    def inspect_data(found: DataSet) -> DataSet:
        seen = inspect(found)
        return unread(seen) if is_lost("inspect_data") and only in (None, found.data_set) else seen

    monkeypatch.setattr(proxy.host, "read_for_move", read_for_move)
    monkeypatch.setattr(proxy.host, "inspect_data", inspect_data)
    return calls


def lose_answer(monkeypatch: pytest.MonkeyPatch, proxy: PretendProxy, number: int, *, worked: bool) -> list[str]:
    calls = list[str]()
    inside = False

    def counted(call: Callable[..., Any], called: str, *args: object, **how: object) -> object:
        nonlocal inside
        if inside:
            return call(*args, **how)
        calls.append(called)
        lost = len(calls) == number
        inside = True
        try:
            answer = call(*args, **how) if worked or not lost else None
        finally:
            inside = False
        if lost:
            why = f"{called}: {UNREAD}"
            raise ContainerHostError(why)
        return answer

    for part, kind in ((proxy.host, PretendHost), (proxy, PretendProxy)):
        for name in vars(kind):
            real = getattr(part, name)
            if callable(real) and not name.startswith("_") and name not in NOT_CALLS:
                monkeypatch.setattr(part, name, partial(counted, real, name))
    return calls


# A wait is taken up again by itself. A stop is the end of a request, and leaves a person to find a way on.
def ends(go: Callable[[int], MoveResult]) -> Outcome:
    for number in range(1, MOST_ATTEMPTS + 1):
        try:
            return go(number).outcome
        except NeedsOperator:
            raise
        except Waiting, ContainerHostError:
            continue
    return pytest.fail(f"The release did not end in {MOST_ATTEMPTS} attempts.")


def sweep(start: Start, fail: Callable[..., list[str]], *, worker: bool, may_return: bool) -> None:
    number, total = 0, 1
    while number <= total:
        with pytest.MonkeyPatch.context() as patch:
            proxy, address, old, go = start(patch, worker=worker)
            own_data = proxy.host.instances[old].data_set
            calls = fail(patch, proxy, number)
            where = f"call {number} of {total}"
            try:
                outcome = ends(go)
            except Stopped as error:
                pytest.fail(f"{where} ({calls[number - 1]}) ended the release: {error}")
        total = total if number else len(calls)
        returned = may_return and outcome is Outcome.NOT_UPDATED
        assert outcome is Outcome.SWITCHED or returned, where
        serves = proxy.loaded_to(address)
        assert (serves == old) == returned, where
        assert serves in proxy.host.instances, where
        assert proxy.host.instances[str(serves)].data_set == own_data, f"{where}: the site runs on a copy"
        workers = [each.generation for each in proxy.host.background_services.values() if each.state is InstanceState.RUNNING]
        assert not worker or workers == [proxy.host.instances[str(serves)].generation], where
        number += 1
    assert total > 1


@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("start", [product_release, control_release])
def test_a_release_switches_whichever_storage_read_fails_once(start: Start, *, worker: bool) -> None:
    sweep(start, fail_storage_read, worker=worker, may_return=False)


@pytest.mark.parametrize("worked", [False, True])
@pytest.mark.parametrize("start", [product_release, control_release])
def test_a_release_leaves_a_working_site_whichever_answer_is_lost(start: Start, *, worked: bool) -> None:
    sweep(start, partial(lose_answer, worked=worked), worker=True, may_return=True)


# The pretend host answers with Launchplane's own errors. The real storage check meets the Docker library's.
def ask_a_slow_docker(monkeypatch: pytest.MonkeyPatch, proxy: PretendProxy, number: int, *, call: str) -> list[str]:
    docker = Mock()
    docker.api.containers.return_value = []
    docker.api.volumes.return_value = {"Volumes": []}
    host = ContainerHost(docker, "test", storage_root=str(DATA))
    take, calls = proxy.host.overlay_step, list[str]()

    def overlay_step(step: OverlayStep) -> None:
        calls.append(step.operation)
        getattr(docker.api, call).side_effect = ReadTimeout(UNREAD) if len(calls) == number else None
        host.require_idle_storage(step.destination, ())
        take(step)

    monkeypatch.setattr(proxy.host, "overlay_step", overlay_step)
    return calls


@pytest.mark.parametrize("call", ["containers", "volumes"])
@pytest.mark.parametrize("start", [product_release, control_release])
def test_a_release_leaves_a_working_site_whichever_storage_check_docker_answers_too_late(start: Start, call: str) -> None:
    sweep(start, partial(ask_a_slow_docker, call=call), worker=True, may_return=True)


# The worker of a product's release, with everything but the move itself asked of the same pretend host.
def worked_by(proxy: PretendProxy, go: Callable[[int], MoveResult]) -> Mock:
    lanes, record = Mock(wraps=lanes_on(proxy, TK)), Mock()
    asked = WORKING.model_copy(update={"product": BUILD_B.product, "lane": "production", "build": BUILD_B.build})
    record.read.return_value, record.cancel_asked.return_value = asked, False

    def move(_target: LaneBuild, _generation: str, attempt: int, _by: Witness) -> MoveResult:
        return go(attempt)

    lanes.move.side_effect = move
    worker = Worker(record, lanes, Mock(secrets_seen=Mock(return_value=frozenset())))
    worker.ended_or_left_open(asked, 1, worker.witness_of(asked, 1, lambda: True, again=False), again=False)
    return record


@pytest.mark.parametrize("operation", ["seal", "merge"])
def test_one_unknown_error_behind_back_soon_does_not_leave_the_site_closed(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    proxy, address, _, go = product_release(monkeypatch, worker=True)
    take, left = proxy.host.overlay_step, [KeyError("unheard of")]

    def overlay_step(step: OverlayStep) -> None:
        if step.operation == operation and left:
            raise left.pop()
        take(step)

    monkeypatch.setattr(proxy.host, "overlay_step", overlay_step)
    worked_by(proxy, go).end.assert_called_once()
    assert not left
    assert proxy.loaded_to(address) in proxy.host.instances


def test_a_control_release_stopped_after_its_database_opened_goes_on_when_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy, address, old, go = control_release(monkeypatch, worker=True)
    refused = [Stopped("The worker's settings are wrong."), DEFAULT]
    start = Mock(side_effect=refused, wraps=proxy.host.start_background_service)
    monkeypatch.setattr(proxy.host, "start_background_service", start)
    with pytest.raises(NeedsOperator, match="settings are wrong"):
        go(1)
    assert proxy.loaded_to(address) not in (BACK_SOON, old)

    assert go(2).outcome is Outcome.SWITCHED


@pytest.mark.parametrize("start", [product_release, control_release])
def test_a_storage_that_stays_unread_ends_the_attempt_with_its_reason_and_the_next_goes_on(
    monkeypatch: pytest.MonkeyPatch, start: Start
) -> None:
    proxy, address, old, go = start(monkeypatch, worker=True)
    fail_storage_read(monkeypatch, proxy, 1, times=MOST_STORAGE_READS + 1)
    with pytest.raises(RefreshWaiting, match="could not be read: Read timed out") as waiting:
        go(1)
    assert waiting.value.actor == "Launchplane"
    assert proxy.loaded_to(address) == old

    assert go(2).outcome is Outcome.SWITCHED


def first_release(_monkeypatch: pytest.MonkeyPatch, *, worker: bool) -> Release:
    assert not worker
    proxy = PretendProxy(PretendHost())
    proxy.host.unopened_generations.add(GENERATION)
    product = Product(database=Database(image="postgres:18"))
    lanes, target = lanes_on(proxy, product), first_database_release_target(product)
    writes = ReleaseWriteCheck(lambda _: None, lambda _: None)

    def go(number: int) -> MoveResult:
        return lanes.move_with_backup(
            target, GENERATION, number, by(number), backup=(11, Mock()), first_production=True, writes=writes
        )

    return proxy, web_address_of(target.product, target.lane), "", go


@pytest.mark.parametrize("times", [1, 100])
@pytest.mark.parametrize("only", ["earlier", "offline"])
@pytest.mark.parametrize("start", [first_release, product_release])
def test_an_unread_leftover_is_never_deleted_and_never_keeps_a_site_closed(start: Start, only: str, times: int) -> None:
    number, total = 0, 1
    while number <= total:
        with pytest.MonkeyPatch.context() as patch:
            proxy, address, _old, go = start(patch, worker=False)
            product, lane = address.split(".")[1::-1]
            kept = rehearsal_data(LaneBuild(product=product, lane=lane, build=""), "with copy")
            proxy.host.data_sets.update(kept)
            calls = fail_storage_read(patch, proxy, number, only=only, times=times if number else 0)
            where = f"call {number} of {total}"
            try:
                outcome = ends(go)
            except Stopped:
                outcome = None
        total = total if number else len(calls)
        assert kept.keys() <= proxy.host.data_sets.keys(), f"{where} deleted kept data"
        # A first release takes what stays unread for data of a site, and stops before it has changed anything.
        assert outcome is Outcome.SWITCHED or (start is first_release and times > 1 and address not in proxy.loaded), where
        number += 1


@pytest.mark.parametrize(("times", "named"), [(1, False), (100, True)])
def test_a_release_reads_unread_logins_again_then_ends_and_names_them(
    monkeypatch: pytest.MonkeyPatch, *, times: int, named: bool
) -> None:
    proxy, address, old, go = product_release(monkeypatch, worker=True)
    read, left = proxy.host.read_for_move, times

    def without_logins(pair: DataSet) -> DataSet:
        unknown = {one.container: Unread(asked=f"The logins of {one.container}", why=UNREAD) for one in pair.databases}
        databases = tuple(one.model_copy(update={"unheld_logins": unknown[one.container]}) for one in pair.databases)
        return pair.model_copy(update={"databases": databases})

    def read_for_move(lane: tuple[str, str] | str) -> OnHost:
        nonlocal left
        found = read(lane)
        if proxy.loaded_to(address) in (None, old, BACK_SOON) or old in proxy.host.instances or not left:
            return found
        left -= 1
        found.data_sets[:] = [without_logins(each) for each in found.data_sets]
        return found

    monkeypatch.setattr(proxy.host, "read_for_move", read_for_move)
    result = go(1)
    assert result.outcome is Outcome.SWITCHED
    assert left < times
    servers = [database.container for pair in proxy.host.data_sets.values() for database in pair.databases]
    assert [any(server in line for server in servers) for line in result.logins_not_read] == [True] * named


def test_a_release_never_says_done_while_the_live_site_runs_on_an_unmerged_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    def without_the_gate[Decide](decide: Decide, _generation: str) -> Decide:
        return decide

    monkeypatch.setattr(act, "once_storage_is_read", without_the_gate)
    said: list[str] = []
    for number in range(1, 45):
        with pytest.MonkeyPatch.context() as patch:
            proxy, address, old, go = product_release(patch, worker=False)
            own_data = proxy.host.instances[old].data_set
            fail_storage_read(patch, proxy, number)
            try:
                outcome = ends(go)
            except Stopped as error:
                said.append(str(error))
                continue
        serves = proxy.loaded_to(address)
        assert outcome is not Outcome.SWITCHED or proxy.host.instances[str(serves)].data_set == own_data
    assert any("a copy that was never merged into its own data" in each for each in said)


def test_a_control_release_whose_public_check_fails_once_its_database_is_open_can_be_checked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control = ControlRelease(monkeypatch, writer=True)

    def goes_down_once_open(database: str, *, returning: bool) -> None:
        control.reopen(database, returning=returning)
        control.failed = True

    control.barrier.reopen_database.side_effect = goes_down_once_open
    with pytest.raises(NeedsOperator, match=r"can't come back\. HTTP 503"):
        control.release()
    assert control.serving not in (BACK_SOON, control.old)
    control.barrier.open_door.assert_not_called()

    control.failed = False
    assert control.release(attempt=2).outcome is Outcome.SWITCHED


def bot_release(_monkeypatch: pytest.MonkeyPatch, *, worker: bool) -> Release:
    assert not worker
    proxy = PretendProxy(PretendHost())
    product = Product(health_path="/health", single_instance=True)
    lanes = lanes_on(proxy, product)
    settings = {"lane": "production", "published": False, "settings_revision": product.settings_revision}
    earlier = BUILD_A.model_copy(update={**settings, "run": product.run})
    old = str(lanes.move(earlier, EARLIER, 1).container_receiving_visitors)
    target, original = earlier.model_copy(update={"build": "bot:two"}), proxy.host.instances[old]

    def go(number: int) -> MoveResult:
        return lanes.move_with_backup(
            target, GENERATION, number, by(number), backup=(11, Mock()), original=product, original_instance=original
        )

    return proxy, web_address_of(target.product, target.lane), old, go


# Counts only the checks of the new site once visitors reach it.
def fail_new_site(monkeypatch: pytest.MonkeyPatch, proxy: PretendProxy, old: str, number: int, times: int) -> list[str]:
    page, heartbeat, calls = proxy.why_web_address_fails, proxy.heartbeat, list[str]()

    def is_wrong(container: str) -> bool:
        if container in (old, BACK_SOON):
            return False
        calls.append(container)
        return number <= len(calls) < number + times

    def why_web_address_fails(web_address: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        failure = page(web_address, container, port, health_path)
        return PageFailure(PageState.DOWN, "HTTP 502") if is_wrong(container) else failure

    def beat(container: str, path: str, port: int, *, wait: bool) -> None:
        heartbeat(container, path, port, wait=wait)
        if not wait and is_wrong(container):
            why = "No recent heartbeat."
            raise CheckFailed(why)

    monkeypatch.setattr(proxy, "why_web_address_fails", why_web_address_fails)
    monkeypatch.setattr(proxy, "heartbeat", beat)
    monkeypatch.setattr("launchplane.act.time.sleep", Mock())
    return calls


@pytest.mark.parametrize("times", [1, 2])
@pytest.mark.parametrize(
    ("start", "worker"), [(product_release, False), (product_release, True), (control_release, True), (bot_release, False)]
)
def test_one_wrong_answer_from_the_new_site_never_sends_a_release_back(start: Start, *, worker: bool, times: int) -> None:
    number, total, outcomes = 0, 1, set[Outcome]()
    while number <= total:
        with pytest.MonkeyPatch.context() as patch:
            proxy, address, old, go = start(patch, worker=worker)
            calls = fail_new_site(patch, proxy, old, number, times if number else 0)
            where = f"answer {number} of {total}"
            try:
                outcome = ends(go)
            except NeedsOperator:
                assert start is control_release and times > 1, where
                outcome = ends(go)
        total = total if number else len(calls)
        assert outcome is Outcome.SWITCHED or times > 1, where
        serves = str(proxy.loaded_to(address))
        assert (serves == old) == (outcome is not Outcome.SWITCHED), where
        workers = [each.instance for each in proxy.host.background_services.values() if each.state is InstanceState.RUNNING]
        assert not worker or start is control_release or workers == [serves], where
        outcomes.add(outcome)
        number += 1
    assert (Outcome.PUBLIC_CHECK_FAILED in outcomes) == (times > 1)


# A page that could not be read for a while says nothing about the outage after it.
@pytest.mark.parametrize("unread", [0, PUBLIC_REREADS])
def test_a_new_site_that_stays_broken_goes_back_while_the_earlier_one_is_there(unread: int) -> None:
    returned = 0
    for good in range(20):
        with pytest.MonkeyPatch.context() as patch:
            proxy, address, old, go = product_release(patch, worker=True)
            page, answers = proxy.why_web_address_fails, iter([PageState.UNREAD] * unread + [None] * good)
            broken: list[str] = []

            def answered(
                web_address: str,
                container: str,
                port: int = 80,
                health_path: str = "/",
                page: Callable[..., PageFailure | None] = page,
                answers: Iterator[PageState | None] = answers,
                old: str = old,
                broken: list[str] = broken,
            ) -> PageFailure | None:
                failure = page(web_address, container, port, health_path)
                if container in (old, BACK_SOON) or failure:
                    return failure
                state = next(answers, PageState.DOWN)
                if state is PageState.DOWN:
                    broken.append(container)
                return PageFailure(state, "HTTP 502") if state else None

            patch.setattr(proxy, "why_web_address_fails", answered)
            patch.setattr("launchplane.act.time.sleep", Mock())
            try:
                outcome = ends(go)
            except NeedsOperator:
                assert old not in proxy.host.instances, f"stayed open on a broken site after {good} good answers"
                continue
        assert (outcome is Outcome.PUBLIC_CHECK_FAILED) == bool(broken), f"after {good} good answers"
        if broken:
            [worker] = proxy.host.background_services.values()
            assert (proxy.loaded_to(address), worker.instance, worker.state) == (old, old, InstanceState.RUNNING)
            returned += 1
    assert returned
