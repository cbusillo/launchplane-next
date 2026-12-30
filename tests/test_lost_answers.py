"""Loses one answer at a time through a whole production release, so a new call can't leave a live site closed."""

from collections.abc import Callable
from functools import partial
from typing import Any
from unittest.mock import DEFAULT, Mock

import pytest

from launchplane import plan
from launchplane.act import NeedsOperator, ReleaseWriteCheck, Stopped, Waiting
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import BACK_SOON, DataSet, OnHost, web_address_of
from launchplane.judge import Finding, Kind, Shown
from launchplane.product import BackgroundService
from launchplane.steps import MoveResult, Outcome, Reread
from launchplane.telling import Witness
from tests.odoo_product import BUILD_A, BUILD_B, TK
from tests.pretend_host import GENERATION, PretendHost, PretendProxy
from tests.test_updating import CONTROL_PRODUCT, ControlRelease, mount_release_overlays, serving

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


def fail_storage_read(monkeypatch: pytest.MonkeyPatch, proxy: PretendProxy, number: int) -> list[str]:
    read, calls = proxy.host.read_for_move, list[str]()

    def read_for_move(lane: tuple[str, str] | str) -> OnHost:
        found = read(lane)
        calls.append("read_for_move")
        if len(calls) == number:
            unread = {"storage_ready": False, "storage_error": UNREAD}
            found.data_sets[:] = [each.model_copy(update=unread) for each in found.data_sets]
        return found

    monkeypatch.setattr(proxy.host, "read_for_move", read_for_move)
    return calls


def lose_answer(monkeypatch: pytest.MonkeyPatch, proxy: PretendProxy, number: int, *, worked: bool) -> list[str]:
    calls = list[str]()
    inside = False

    def counted(real: Callable[..., Any], name: str, *args: object, **how: object) -> object:
        nonlocal inside
        if inside:
            return real(*args, **how)
        calls.append(name)
        lost = len(calls) == number
        inside = True
        try:
            answer = real(*args, **how) if worked or not lost else None
        finally:
            inside = False
        if lost:
            raise ContainerHostError(f"{name}: {UNREAD}")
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
    raise AssertionError(f"The release did not end in {MOST_ATTEMPTS} attempts.")


def sweep(start: Start, fail: Callable[..., list[str]], *, worker: bool, may_return: bool) -> None:
    number, total = 0, 1
    while number <= total:
        with pytest.MonkeyPatch.context() as patch:
            proxy, address, old, go = start(patch, worker=worker)
            calls = fail(patch, proxy, number)
            where = f"call {number} of {total}"
            try:
                outcome = ends(go)
            except Stopped as error:
                pytest.fail(f"{where} ({calls[number - 1]}) ended the release: {error}")
        total = total if number else len(calls)
        returned = may_return and outcome is Outcome.NOT_UPDATED
        assert outcome is Outcome.SWITCHED or returned, where
        assert (proxy.loaded_to(address) == old) == returned, where
        assert proxy.loaded_to(address) != BACK_SOON, where
        assert not worker or proxy.host.background_services, where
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


def test_a_control_release_stopped_after_its_database_opened_goes_on_when_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy, address, old, go = control_release(monkeypatch, worker=True)
    refused = [Stopped("The worker's settings are wrong."), DEFAULT]
    start = Mock(side_effect=refused, wraps=proxy.host.start_background_service)
    monkeypatch.setattr(proxy.host, "start_background_service", start)
    with pytest.raises(NeedsOperator, match="settings are wrong"):
        go(1)
    assert proxy.loaded_to(address) not in (BACK_SOON, old)

    assert go(2).outcome is Outcome.SWITCHED


def test_only_an_unread_storage_is_asked_again_and_a_wrong_one_still_stops() -> None:
    found = DataSet.model_construct(data_set="data-1", storage_error=UNREAD)
    unread = Finding(subject="data-1", kind=Kind.UNREAD, sentence="It could not be read.", shown=Shown.UNREAD)
    wrong = Finding(subject="data-1", kind=Kind.DOUBLED, sentence="It has two databases.", shown=Shown.WRONG)
    assert isinstance(plan.read_storage_again(found, [unread]), Reread)
    assert plan.read_storage_again(found, [unread, wrong]) is None
    assert plan.read_storage_again(found.model_copy(update={"storage_error": None}), [wrong]) is None
