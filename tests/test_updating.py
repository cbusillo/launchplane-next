import subprocess
import sys
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from json import loads
from pathlib import Path
from typing import Any, NamedTuple, cast
from unittest.mock import MagicMock, Mock, call, patch

import pytest
from docker.errors import APIError

from launchplane import act, control_handoff, refreshing, steps, updating
from launchplane.act import (
    Cancelled,
    HostBackupWaiting,
    Lanes,
    NeedsOperator,
    RefreshWaiting,
    ReleaseRecoveryWaiting,
    ReleaseWriteCheck,
    Stopped,
    Waiting,
    private_check_failure,
)
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost
from launchplane.control_barrier import BarrierReceipt, BarrierUnproven, DoorNotOpen
from launchplane.control_handoff import ControlHandoff, PendingControlMove
from launchplane.control_move import ControlBackup, ControlBackupState, ControlResult, move_control_release
from launchplane.control_move import ControlRelease as HostControlRelease
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.control_release import save_control_file
from launchplane.data_set import login_of
from launchplane.docker_answers import CommandResult, ContainerHostError, ContainerHostRefused, RollbackAddonsMissing
from launchplane.gate import Answer as GateAnswer
from launchplane.gate import GateAddressTaken
from launchplane.guest_backup import OTHER_BACKUP, GuestBackupUnavailable
from launchplane.host_backup import BackupRefusal
from launchplane.instance import (
    BACK_SOON,
    DataSet,
    DataSetUse,
    InstanceState,
    LaneBuild,
    LaneReading,
    LaneRoute,
    LoadedRoute,
    OldSite,
    PageFailure,
    PageState,
    RunningInstance,
    Verdict,
    WrittenRoute,
    live_network,
    web_address_of,
)
from launchplane.judge import Condition, Work
from launchplane.legacy_import import LEGACY_SOURCE
from launchplane.odoo import DestinationCheck, Odoo, ProductionJobs
from launchplane.overlay_copy import FolderRead
from launchplane.plan import FreshNames, Move, lane_data_set
from launchplane.product import BackgroundService, Database, DestinationChecks, Product, WebsiteDestinationCheck
from launchplane.proxy import CheckFailed, ProxySeen, kind_check_failure
from launchplane.record import RELEASE_HELD, RELEASE_HOLD_CHANGED, Event, Kept, Reply, Stands
from launchplane.sizing import MIB, Limit, WebSize
from launchplane.steps import CloneDataSet, Outcome, Stop, Update
from launchplane.storage import snapshot_record
from launchplane.telling import BOT_RESTART_REFUSED, CHECK_SAVED_FIELDS, EARLIER_CHECK, EARLIER_PROBLEM, NOBODY, Witness
from launchplane.test_settings import TestingPolicy as Policy
from launchplane.worker import Worker, failed_bot_restarts
from tests.odoo_product import BUILD_A, BUILD_B, TK
from tests.pretend_host import (
    EARLIER,
    GENERATION,
    WEB_ADDRESS,
    WITH_DATA,
    Given,
    LaunchplaneKilled,
    PretendHost,
    PretendProxy,
    background_service_of,
    data_set_named,
    lane_instance,
    lanes_on,
)
from tests.recording_docker import as_docker_client
from tests.test_copying import DATABASE, SOURCE, brought_back, copy_of_d1, copy_on, first, frozen

BOT = Product(single_instance=True, health_path="/health")
RELEASE = LaneBuild(product="bot", lane="production", build="image-b", run=BOT.run)
STOPPED = InstanceState.STOPPED
LATER = "01900000-0000-7000-8000-00000000000c"
UPDATE = " ".join(Odoo.update_command(("tk_website",)))


# One lane of TK on its first build, serving, whose releases update a module.
def serving(
    target: LaneBuild = BUILD_A, source: str | None = None, product: Product = TK, *, public_address: str | None = None
) -> tuple[Lanes, PretendProxy, str]:
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, product)
    names = lanes.name_fresh
    if source:
        lanes.name_fresh = Mock(return_value=FreshNames(names(target).container, source))
    lanes.move_with_backup(target, EARLIER, 1, NOBODY, public_address=public_address)
    lanes.name_fresh = names
    proxy.host.actions.clear()
    return lanes, proxy, proxy.written[web_address_of(target.product, target.lane)]


def mount_release_overlays(monkeypatch: pytest.MonkeyPatch, proxy: PretendProxy) -> None:
    copy_data = proxy.host.clone_data_set

    def make_overlay(step: CloneDataSet) -> None:
        copy_data(step)
        mounted = proxy.host.data_sets[step.destination]
        proxy.host.data_sets[step.destination] = mounted.model_copy(update={"overlay_state": "mounted"})

    monkeypatch.setattr(proxy.host, "clone_data_set", make_overlay)


def test_release_pause_is_observed_from_the_loaded_back_soon_route_until_the_public_check_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, _ = serving(target)
    mount_release_overlays(monkeypatch, proxy)
    address = web_address_of(target.product, target.lane)
    observed: list[tuple[bool, str | None]] = []
    record = Mock()
    record.cancel_asked.return_value = False

    def record_pause(_attempt: int, paused: bool, at: datetime) -> None:
        route = proxy.read().route_of(address)
        assert isinstance(route.file, WrittenRoute)
        assert at == route.file.written_at
        observed.append((paused, route.sends_visitors_to))

    record.observe_pause.side_effect = record_pause
    by = Worker(record, lanes, Mock()).witness_of(Mock(id=1, generation=GENERATION), 1, lambda: True, again=False)
    release = lanes.move(BUILD_B.model_copy(update={"lane": "production"}), GENERATION, 1, by)

    assert observed[1:] == [(True, BACK_SOON), (False, release.container_receiving_visitors)]
    assert release.outcome is Outcome.SWITCHED


@pytest.mark.parametrize(
    ("lane", "check_result"),
    [("testing", "refused"), ("production", "refused"), ("production", "accepted"), ("production", "rollback")],
)
def test_canonical_check_applies_to_deploy_and_promote(monkeypatch: pytest.MonkeyPatch, lane: str, check_result: str) -> None:
    description = TK.model_dump(mode="json")
    description["odoo"]["website_path"] = "/shop"
    product = Product.model_validate(description)
    target = BUILD_A.model_copy(update={"lane": lane})
    public_address = "https://example.test" if lane == "production" else None
    lanes, proxy, old = serving(target, product=product, public_address=public_address)
    mount_release_overlays(monkeypatch, proxy)
    address = web_address_of(target.product, lane)
    checked: list[str] = []
    rollback = check_result == "rollback"

    def check_canonical(container: str, _port: int, website_url: str, *, match_origin: bool) -> None:
        if container == old:
            return
        assert website_url == f"{public_address or f'https://{address}'}/shop"
        assert match_origin == (lane == "production")
        assert proxy.loaded_to(address) == BACK_SOON
        assert any(action.startswith("update ") for action in proxy.host.actions)
        checked.append(container)
        if check_result == "refused":
            raise CheckFailed("The public page has the wrong canonical link.")

    monkeypatch.setattr(proxy, "check_canonical", check_canonical)
    result = lanes.move_with_backup(
        BUILD_B.model_copy(update={"lane": lane}),
        GENERATION,
        1,
        first(),
        public_address=None if rollback else public_address,
        check_website=not rollback,
    )
    if rollback:
        assert not checked
        assert result.outcome is Outcome.SWITCHED
    elif check_result == "accepted":
        assert len(set(checked)) == 2
        assert result.outcome is Outcome.SWITCHED
        assert proxy.loaded_to(address) == checked[-1]
    else:
        assert checked
        assert result.outcome is Outcome.CHECK_FAILED
        assert proxy.loaded_to(address) == old


class LiveRelease(NamedTuple):
    lanes: Lanes
    proxy: PretendProxy
    web: str
    target: LaneBuild


@pytest.fixture(params=[TK, Product(single_instance=True, health_path="/health")], ids=["database", "bot"])
def live_release(request: pytest.FixtureRequest) -> LiveRelease:
    product: Product = request.param
    old = BUILD_A.model_copy(update={"lane": "production", "run": product.run})
    lanes, proxy, web = serving(old, product=product)
    target = old.model_copy(update={"build": BUILD_B.build, "settings_revision": product.settings_revision})
    return LiveRelease(lanes, proxy, web, target)


@pytest.mark.parametrize("rollback", [False, True], ids=["release", "rollback"])
def test_production_keeps_the_web_size_that_was_serving(monkeypatch: pytest.MonkeyPatch, *, rollback: bool) -> None:
    current = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(current)
    mount_release_overlays(monkeypatch, proxy)
    size = WebSize(workers=3, memory_mib=3584, database=Limit(500, 1024 * MIB))
    capacity = Mock()
    monkeypatch.setattr(proxy.host, "deployment_room", capacity)
    original = lanes.read_product(current.product).model_copy(update={"sizing": size})
    instance = proxy.host.instances[old].model_copy(update={"size_mark": size.mark})
    proxy.host.instances[old] = instance
    target = BUILD_B.model_copy(update={"lane": "production", "settings_revision": original.settings_revision})
    result = lanes.move_with_backup(
        target,
        GENERATION,
        1,
        first(),
        backup=(1, Mock()),
        original=original,
        original_instance=instance,
        writes=ReleaseWriteCheck(Mock(return_value=None), Mock()),
        requested_rollback=rollback,
        replacing_unhealthy=rollback,
    )
    assert result.outcome is Outcome.SWITCHED
    replacement = proxy.loaded_to(result.web_address)
    assert replacement != old
    assert proxy.host.instances[replacement].size_mark == size.mark
    assert capacity.call_args.args[0] == size.database


def test_a_refused_gate_and_failed_restart_leave_the_unswitched_build_available(monkeypatch: pytest.MonkeyPatch) -> None:
    current = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(current)
    mount_release_overlays(monkeypatch, proxy)
    proxy.host.parts_that_will_not_start.add(old)
    monkeypatch.setattr(proxy.gate, "switch", Mock(side_effect=GateAddressTaken("Address in use")))
    target = BUILD_B.model_copy(update={"lane": "production", "settings_revision": TK.settings_revision})
    saved = Mock(return_value=None)
    result = lanes.move_with_backup(
        target,
        GENERATION,
        1,
        first(),
        backup=(1, Mock()),
        original=TK,
        original_instance=proxy.host.instances[old],
        writes=ReleaseWriteCheck(saved, Mock()),
    )
    saved.assert_called_once()
    assert result.outcome is Outcome.CHECK_FAILED
    assert proxy.gate.verdict(result.web_address, GENERATION).verdict is Verdict.NONE
    assert proxy.loaded_to(result.web_address) == BACK_SOON


# Going back takes steps of its own. None of them may make the update forget that it was given up.
@pytest.mark.parametrize("part", ["create_data_set_network", "create_database", "a server that is made but not started"])
@pytest.mark.parametrize("answers", [True, False], ids=["Docker says no", "no answer"])
def test_a_copy_refused_a_part_brings_the_old_version_back(monkeypatch: pytest.MonkeyPatch, part: str, answers: bool) -> None:
    old = BUILD_A.model_copy(update={"lane": "production", "run": TK.run})
    lanes, proxy, web = serving(old, product=TK)
    mount_release_overlays(monkeypatch, proxy)
    monkeypatch.setattr(act.time, "sleep", Mock())
    host, why = proxy.host, "The server has no room for another one."
    made_only, make = part == "a server that is made but not started", host.create_database
    refused = Mock(side_effect=ContainerHostRefused(why) if answers else ContainerHostError(why))

    def make_and_refuse(*args: object, **kwargs: object) -> None:
        make(*args, **kwargs)  # pyright: ignore[reportArgumentType]
        for data in [each for each in host.data_sets.values() if each.copy_of]:
            stopped = tuple(server.model_copy(update={"state": InstanceState.STOPPED}) for server in data.databases)
            host.data_sets[data.data_set] = data.model_copy(update={"databases": stopped})
        refused()

    monkeypatch.setattr(host, "create_database" if made_only else part, make_and_refuse if made_only else refused)
    target = old.model_copy(update={"build": BUILD_B.build, "settings_revision": TK.settings_revision})
    writes = ReleaseWriteCheck(Mock(return_value=None), Mock())
    address = web_address_of(target.product, target.lane)
    if not answers:
        with pytest.raises(ContainerHostError, match=why):
            lanes.move_with_backup(target, GENERATION, 1, first(), backup=(1, Mock()), writes=writes)
        assert (refused.call_count, proxy.loaded_to(address)) == (1, BACK_SOON), "It may have done what was asked."
        return
    result = lanes.move_with_backup(target, GENERATION, 1, first(), backup=(1, Mock()), writes=writes)
    # A second server can't be made beside the first, so there is nothing left to try.
    assert (result.outcome, refused.call_count) == (Outcome.NOT_UPDATED, 1 if made_only else 3)
    assert str(result.error).startswith(f"{updating.COPY_REFUSED} {why}")
    assert (proxy.loaded_to(address), host.instances[web].state) == (web, InstanceState.RUNNING)


class Crash(BaseException):
    pass


# A new attempt doesn't know that the last one gave up. Whatever the old version's server could have saved by then must be
# in the copy that goes live, also what a scheduled job wrote before the site opened.
@pytest.mark.parametrize("part", ["create_data_set_network", "create_database"])
@pytest.mark.parametrize("crash_at", range(8))
def test_after_a_crash_on_the_way_back_the_site_keeps_everything_written(
    monkeypatch: pytest.MonkeyPatch, part: str, crash_at: int
) -> None:
    old = BUILD_A.model_copy(update={"lane": "production", "run": TK.run})
    lanes, proxy, web = serving(old, product=TK)
    mount_release_overlays(monkeypatch, proxy)
    monkeypatch.setattr(act.time, "sleep", Mock())
    host, address = proxy.host, web_address_of(old.product, old.lane)
    [original] = host.data_sets
    make, take = getattr(host, part), lanes.take_behind_back_soon
    refused = Mock(side_effect=ContainerHostRefused("No room."))
    monkeypatch.setattr(host, part, refused)
    way_back: list[steps.Action] = []
    saved = {original: 0}

    def take_and_save(web_address: str, action: steps.Action, witness: Witness, *, with_logs: bool = False) -> steps.Event:
        if refused.call_count == 3 and getattr(host, part) is refused:
            if len(way_back) == crash_at:
                raise Crash
            way_back.append(action)
        used = None
        if isinstance(action, steps.OverlayStep) and action.operation == "merge":
            used = action.source if action.source != original else action.destination
        elif isinstance(action, steps.Switch):
            used = host.instances[action.container].data_set
        assert used is None or saved[used] == saved[original], "The site goes on without something the old version saved."
        event = take(web_address, action, witness, with_logs=with_logs)
        if isinstance(action, steps.CloneDataSet):
            saved[action.destination] = saved[action.source]
        if any(server.state is InstanceState.RUNNING for server in host.data_sets[original].databases):
            saved[original] += 1
        return event

    target = old.model_copy(update={"build": BUILD_B.build, "settings_revision": TK.settings_revision})
    writes = ReleaseWriteCheck(Mock(return_value=None), Mock())
    monkeypatch.setattr(lanes, "take_behind_back_soon", take_and_save)
    with pytest.raises(Crash) if crash_at < 7 else nullcontext():
        lanes.move_with_backup(target, GENERATION, 1, first(), backup=(1, Mock()), writes=writes)
    if crash_at == 7:
        assert proxy.loaded_to(address) == web, "The way back has no more steps than these."
        return
    monkeypatch.setattr(host, part, make)
    result = lanes.move_with_backup(target, GENERATION, 2, first(), backup=(1, Mock()), writes=writes)
    assert result.outcome is Outcome.SWITCHED or proxy.loaded_to(address) == web


@pytest.mark.parametrize("whose", ["the version that was serving", "another update", "a switched update"])
def test_only_the_copy_of_an_undecided_update_is_given_up_on(monkeypatch: pytest.MonkeyPatch, whose: str) -> None:
    old = BUILD_A.model_copy(update={"lane": "production", "run": TK.run})
    lanes, proxy, web = serving(old, product=TK)
    address, data = web_address_of(old.product, old.lane), next(iter(proxy.host.data_sets))
    if whose != "the version that was serving":
        made_by = GENERATION if whose == "a switched update" else LATER
        copy = proxy.host.data_sets[data].model_copy(update={"data_set": "copy", "copy_of": data, "generation": made_by})
        proxy.host.data_sets["copy"] = copy
        data = "copy"
    if whose == "a switched update":
        monkeypatch.setattr(proxy.gate, "verdict", Mock(return_value=GateAnswer(Verdict.COMMITTED, web)))
    lanes.begin_maintenance(old.product, old.lane)
    refused = Mock(side_effect=ContainerHostRefused("No room."))
    monkeypatch.setattr(proxy.host, "create_data_set_network", refused)
    step = steps.CreateDataSetNetwork(old.product, old.lane, data, GENERATION)
    with pytest.raises(Waiting, match="Launchplane will try again"):
        lanes.take_behind_back_soon(address, step, first())
    refused.assert_called_once()


def test_a_server_without_a_free_network_leaves_the_old_version_open(monkeypatch: pytest.MonkeyPatch) -> None:
    old = BUILD_A.model_copy(update={"lane": "production", "run": TK.run})
    lanes, proxy, web = serving(old, product=TK)
    target = old.model_copy(update={"build": BUILD_B.build, "settings_revision": TK.settings_revision})
    refused = Mock(side_effect=ContainerHostRefused("The server has no private network left."))
    monkeypatch.setattr(proxy.host, "create_data_set_volume", refused)
    with pytest.raises(ContainerHostRefused, match="no private network"):
        lanes.move_with_backup(target, GENERATION, 1, first(), backup=(1, Mock()))
    refused.assert_called()
    assert proxy.loaded_to(web_address_of(target.product, target.lane)) == web
    assert proxy.host.instances[web].state == InstanceState.RUNNING


def test_a_hold_during_preparation_keeps_the_old_writer_running(live_release: LiveRelease) -> None:
    lanes, proxy, web, target = live_release
    lanes.release_start = Mock(return_value=RELEASE_HELD)
    with pytest.raises(RefreshWaiting):
        lanes.move_with_backup(target, GENERATION, 1, first(), backup=(1, Mock()))
    assert proxy.loaded_to(web_address_of(target.product, target.lane)) == web
    assert proxy.host.instances[web].state == InstanceState.RUNNING


def test_a_hold_after_the_writer_stops_lets_the_switch_finish(live_release: LiveRelease) -> None:
    lanes, proxy, web, target = live_release

    def permission(_generation: str) -> str | None:
        if (
            proxy.loaded_to(web_address_of(target.product, target.lane)) != web
            or proxy.host.instances[web].state != InstanceState.RUNNING
        ):
            return RELEASE_HELD
        return None

    lanes.release_start = permission
    writes = ReleaseWriteCheck(lambda _: None, lambda _: pytest.fail("Unexpected return."))
    result = lanes.move_with_backup(target, GENERATION, 1, first(), backup=(1, Mock()), writes=writes)
    assert result.outcome is Outcome.SWITCHED


def interrupted_bot(old: str, *, interrupted_again: bool = False, lost_reply: bool = False) -> Witness:
    commands = [
        steps.Command(verb="stop", container=old),
        steps.Command(verb="start", container="candidate"),
        steps.Command(verb="stop", container="candidate"),
        steps.Command(verb="start", container=old),
    ]
    if interrupted_again:
        commands.append(steps.Command(verb="stop", container=old))
    events = [
        Event(
            id=index,
            at=datetime.now(UTC),
            attempt=1,
            did=command.line,
            error=None,
            command=command,
            outcome=None if lost_reply and index == len(commands) - 1 else Reply(made=True),
        )
        for index, command in enumerate(commands)
    ]
    return next_attempt([], commands=events)


@pytest.mark.parametrize("state", [InstanceState.RUNNING, InstanceState.STOPPED])
def test_a_returned_bot_cannot_be_replaced_under_a_hold_even_if_it_exits(state: InstanceState) -> None:
    lanes, proxy, old = serving(RELEASE, product=BOT)
    proxy.host.change_part(old, state)
    target = RELEASE.model_copy(update={"build": "bot:replacement", "settings_revision": BOT.settings_revision})
    lanes.release_start = Mock(return_value=RELEASE_HELD)
    with pytest.raises(RefreshWaiting):
        lanes.move_with_backup(target, GENERATION, 2, interrupted_bot(old), backup=(1, Mock()))
    assert proxy.loaded_to(web_address_of(target.product, target.lane)) == old


@pytest.mark.parametrize(
    ("interrupted_again", "lost_reply"),
    [(False, True), (True, False), (True, True)],
    ids=["unanswered-restart", "second-stop", "unanswered-second-stop"],
)
def test_a_hold_allows_finishing_an_unresolved_bot_handoff(*, interrupted_again: bool, lost_reply: bool) -> None:
    lanes, proxy, old = serving(RELEASE, product=BOT)
    proxy.host.change_part(old, STOPPED)
    target = RELEASE.model_copy(update={"build": "bot:replacement", "settings_revision": BOT.settings_revision})
    lanes.release_start = Mock(return_value=RELEASE_HELD)
    by = interrupted_bot(old, interrupted_again=interrupted_again, lost_reply=lost_reply)
    result = lanes.move_with_backup(target, GENERATION, 2, by, backup=(1, Mock()))
    assert result.outcome is Outcome.SWITCHED


def test_a_hold_cannot_strand_a_started_replacement_when_the_old_bot_was_down() -> None:
    lanes, proxy, old = serving(RELEASE, product=BOT)
    proxy.host.change_part(old, STOPPED)
    target = RELEASE.model_copy(update={"build": "bot:replacement", "settings_revision": BOT.settings_revision})
    with patch.object(proxy, "while_checking", side_effect=LaunchplaneKilled), pytest.raises(LaunchplaneKilled):
        lanes.move_with_backup(target, GENERATION, 1, first(), backup=(1, Mock()))
    [replacement] = [part for part in proxy.host.instances.values() if part.state == InstanceState.RUNNING]
    lanes.release_start = Mock(return_value=RELEASE_HELD)
    result = lanes.move_with_backup(target, GENERATION, 2, next_attempt([], started_part=replacement.container), backup=(1, Mock()))
    assert result.outcome is Outcome.SWITCHED
    assert proxy.loaded_to(web_address_of(target.product, target.lane)) == result.container_receiving_visitors


def test_successive_overlay_releases_use_distinct_logins_on_the_plain_database(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, _ = serving()
    mount_release_overlays(monkeypatch, proxy)
    first_release = lanes.move(BUILD_B, GENERATION, 1, first())
    second_release = lanes.move(BUILD_A, LATER, 1, Witness(generation=LATER, attempt=1))
    first_instance = first_release.container_receiving_visitors
    second_instance = second_release.container_receiving_visitors

    assert first_release.outcome is second_release.outcome is Outcome.SWITCHED
    assert first_release.data_set == second_release.data_set
    assert isinstance(first_instance, str)
    assert isinstance(second_instance, str)
    assert login_of(first_instance) != login_of(second_instance)


def test_an_overlay_update_carries_the_source_data_set_whose_logins_must_survive(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, old = serving()
    mount_release_overlays(monkeypatch, proxy)
    source = proxy.host.instances[old].data_set
    uses: list[DataSetUse] = []
    run_once = proxy.host.run_once

    def note_update(update: Update, by: Witness) -> CommandResult:
        uses.append(update.on_data)
        return run_once(update, by)

    monkeypatch.setattr(proxy.host, "run_once", note_update)
    result = lanes.move(BUILD_B, GENERATION, 1, first())

    assert result.outcome is Outcome.SWITCHED
    assert source is not None
    [use] = uses
    assert use.data_set != source and use.release_copy_of == source


@pytest.mark.parametrize("refuse", [None, "overlay", "seal", "plain"])
def test_overlay_release_checks_again_on_plain_data_before_opening(monkeypatch: pytest.MonkeyPatch, refuse: str | None) -> None:
    lanes, proxy, old = serving()
    original = proxy.host.instances[old].data_set
    proxy.host.instances[old] = proxy.host.instances[old].model_copy(update={"settings_revision": TK.settings_revision})
    mount_release_overlays(monkeypatch, proxy)
    operation = proxy.host.overlay_step
    wait = Mock()

    def fold(step: steps.OverlayStep) -> None:
        if not refuse and step.operation == "seal" and not wait.called:
            raise GuestBackupUnavailable("Busy host")
        if refuse == "seal" and step.operation == "seal":
            raise ContainerHostRefused("The snapshot was refused.")
        operation(step)

    monkeypatch.setattr(proxy.host, "overlay_step", fold)
    checks: list[tuple[str | None, str | None]] = []

    def checked(container: str) -> None:
        found = proxy.host.instances[container]
        if found.generation == GENERATION:
            checks.append((found.data_set, proxy.loaded_to(WEB_ADDRESS)))
            stage = "plain" if found.data_set == original else "overlay"
            if stage == refuse:
                proxy.failing.add(container)

    proxy.while_checking = checked
    result = lanes.move(BUILD_B, GENERATION, 1, first(wait_for_read=wait))
    if not refuse:
        wait.assert_called_once()

    assert result.data_set == original
    expected = {None: Outcome.SWITCHED, "overlay": Outcome.CHECK_FAILED, "seal": Outcome.NOT_UPDATED, "plain": Outcome.CHECK_FAILED}
    assert result.outcome is expected[refuse]
    assert len(checks) == (1 if refuse in ("overlay", "seal") else 2)
    assert checks[0][0] != original
    if len(checks) == 2:
        assert checks[1][0] == original
    assert all(route == BACK_SOON for _, route in checks)
    assert (proxy.loaded_to(WEB_ADDRESS) == old) is (refuse is not None)


# A control release on the pretend host, with a barrier that keeps its receipt as the real one does.
class ControlRelease:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        failed: bool = False,
        proven: bool = True,
        writer: bool = False,
    ) -> None:
        self.product = TK.model_copy(
            update={"health_path": "/web/health", "background_service": BackgroundService(command=["work"]) if writer else None}
        )
        original = BUILD_A.model_copy(
            update={"product": CONTROL_PRODUCT, "lane": "production", "settings_revision": self.product.settings_revision}
        )
        self.lanes, self.proxy, self.old = serving(original, product=self.product) if writer else serving(original)
        self.lanes.read_product = self.read_product
        self.lanes.release_start = lambda _generation: None
        host = self.proxy.host
        host.instances[self.old] = host.instances[self.old].model_copy(update={"settings_revision": self.product.settings_revision})
        self.earlier = host.instances[self.old]
        self.target = original.model_copy(update={"build": BUILD_B.build})
        mount_release_overlays(monkeypatch, self.proxy)
        self.failed, self.proven = failed, proven
        self.receipt: BarrierReceipt | None = None
        self.checked: list[str] = []
        self.barrier = Mock()
        self.barrier.generation = GENERATION
        self.barrier.arm.side_effect = self.arm
        self.barrier.receipt.side_effect = lambda: self.receipt
        self.barrier.reopen_database.side_effect = self.reopen
        self.opened: list[bool] = []
        self.barrier.open_door.side_effect = self.open_door
        self.barrier.is_open.side_effect = self.is_open
        self.barrier.await_open.side_effect = self.ask_once
        monkeypatch.setattr(self.proxy, "why_web_address_fails", self.post_switch)
        monkeypatch.setattr(self.lanes, "control_barrier", Mock(return_value=self.barrier))
        self.read_log = Mock(wraps=host.read_log_tail)
        monkeypatch.setattr(host, "read_log_tail", self.read_log)

    def read_product(self, _name: str) -> Product:
        return self.product

    def arm(self, database: str, attempt: int) -> None:
        self.receipt = BarrierReceipt(
            generation=GENERATION, database=database, proof=("1", "start", None, 0), phase="fenced", attempt=attempt
        )

    def post_switch(self, _address: str, container: str, _port: int, _health: str) -> PageFailure | None:
        if container == self.old or self.receipt is None:
            return None
        self.checked.append(container)
        return PageFailure(PageState.DOWN, "HTTP 503") if self.failed else None

    def reopen(self, database: str, *, returning: bool) -> None:
        assert self.receipt is not None and self.receipt.database == database and self.checked
        if not self.proven:
            raise BarrierUnproven("The database opened during the failed switch.")
        self.receipt = self.receipt.model_copy(update={"phase": "returning" if returning else "checked"})

    @staticmethod
    def ask_once(is_open: Callable[[], bool]) -> bool:
        return is_open()

    def is_open(self, _database: str) -> bool:
        return self.receipt is None

    # As the real door, it opens once, and only for a checked site.
    def open_door(self, *, returned: bool) -> None:
        if self.receipt is None:
            return
        assert self.receipt.phase == ("returning" if returned else "checked")
        self.receipt = None
        self.opened.append(returned)

    def release(self, attempt: int = 1) -> steps.MoveResult:
        return self.lanes.move_with_backup(
            self.target,
            GENERATION,
            attempt,
            Witness(generation=GENERATION, attempt=attempt),
            backup=(11, Mock()),
            check_host_backup=Mock(),
            original=self.product,
            original_instance=self.earlier,
            control_permission=self.lanes.release_start,
        )

    @property
    def serving(self) -> str | None:
        return self.proxy.loaded_to(web_address_of(CONTROL_PRODUCT, "production"))


@pytest.mark.parametrize("scenario", ["healthy", "returned", "unproven", "incompatible"])
def test_control_release_keeps_maintenance_until_the_switch_or_return_is_proven(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    failed = scenario != "healthy"
    proven = scenario != "unproven"
    control = ControlRelease(monkeypatch, failed=failed, proven=proven)
    barrier, earlier, old = control.barrier, control.earlier, control.old
    if scenario == "incompatible":
        control.proxy.failing.add(old)

    if scenario in {"unproven", "incompatible"}:
        reason = "opened during" if not proven else "The previous version couldn't run on today's data"
        with pytest.raises(NeedsOperator, match=reason):
            control.release()
        assert control.serving == BACK_SOON
        barrier.open_door.assert_not_called()
        assert earlier.data_set is not None
        assert control.proxy.host.instances[old].state is STOPPED
        base_database = control.proxy.host.data_sets[earlier.data_set].databases[0]
        assert (base_database.state is STOPPED) == proven
        assert (call(old) in control.read_log.call_args_list) == proven
        return

    result = control.release()
    assert live_network(str(control.serving)) not in control.proxy.host.networks
    assert result.outcome is (Outcome.PUBLIC_CHECK_FAILED if failed else Outcome.SWITCHED)
    assert (result.container_receiving_visitors == old) == failed
    assert result.data_set == earlier.data_set
    assert control.opened == [failed]


def left_behind(control: ControlRelease) -> set[str]:
    host, data = control.proxy.host, control.earlier.data_set
    return ({control.old} & host.instances.keys()) | {name for name in host.data_sets if name != data}


def test_visitors_are_back_before_anything_of_the_earlier_version_is_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    control = ControlRelease(monkeypatch, writer=True)
    still_there: list[set[str]] = []

    def look(*, returned: bool) -> None:
        still_there.append(left_behind(control))
        control.open_door(returned=returned)

    control.barrier.open_door.side_effect = look
    assert control.release().outcome is Outcome.SWITCHED

    assert control.old in still_there[0] and len(still_there[0]) > 1
    assert control.opened == [False]
    assert not left_behind(control)


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        (LaunchplaneKilled(), LaunchplaneKilled),
        (BarrierUnproven("The control write barrier could not be locked."), NeedsOperator),
        (DoorNotOpen("NGINX does not yet answer."), NeedsOperator),
        (ContainerHostError("Docker did not answer."), ContainerHostError),
    ],
)
def test_a_release_cut_off_right_after_it_opened_stays_open_and_the_next_try_cleans_up(
    monkeypatch: pytest.MonkeyPatch, problem: BaseException, expected: type[BaseException]
) -> None:
    control = ControlRelease(monkeypatch, writer=True)
    host = control.proxy.host

    def cut_off(*, returned: bool) -> None:
        control.open_door(returned=returned)
        raise problem

    control.barrier.open_door.side_effect = cut_off
    with pytest.raises(expected):
        control.release()
    serving, parts = control.serving, dict(host.background_services)
    assert parts and all(part.state is InstanceState.RUNNING for part in parts.values())
    assert left_behind(control) and serving not in (BACK_SOON, control.old)

    control.barrier.open_door.side_effect = control.open_door
    result = control.release(attempt=2)

    assert (result.outcome, control.serving, control.opened) == (Outcome.SWITCHED, serving, [False])
    assert not left_behind(control)
    assert host.background_services == parts
    assert host.instances[str(serving)].state is InstanceState.RUNNING


def test_a_new_version_with_a_problem_of_its_own_is_found_before_visitors_come_back(monkeypatch: pytest.MonkeyPatch) -> None:
    control = ControlRelease(monkeypatch, writer=True)
    host = control.proxy.host

    def join_a_network_it_must_not_have(database: str, *, returning: bool) -> None:
        control.reopen(database, returning=returning)
        serving = str(control.serving)
        found = host.instances[serving]
        host.instances[serving] = found.model_copy(update={"networks": (*found.networks, "somebody-elses")})

    control.barrier.reopen_database.side_effect = join_a_network_it_must_not_have
    with pytest.raises(NeedsOperator, match="somebody-elses"):
        control.release()
    assert not control.opened


@pytest.mark.parametrize("stays_down", [False, True])
def test_one_unanswered_check_after_the_site_opened_does_not_stop_the_release(
    monkeypatch: pytest.MonkeyPatch, *, stays_down: bool
) -> None:
    control = ControlRelease(monkeypatch)
    failures = iter([PageFailure(PageState.DOWN, "HTTP 503")] * (100 if stays_down else 1))

    def check(address: str, container: str, port: int, health: str) -> PageFailure | None:
        return next(failures, None) if control.opened else control.post_switch(address, container, port, health)

    monkeypatch.setattr(control.proxy, "why_web_address_fails", check)
    if stays_down:
        with pytest.raises(NeedsOperator, match="now fails its public check"):
            control.release()
    else:
        assert control.release().outcome is Outcome.SWITCHED
    assert control.serving not in (BACK_SOON, control.old)
    assert control.opened == [False]


def host_control_fixture(
    monkeypatch: pytest.MonkeyPatch, *, broken: bool = False
) -> tuple[ControlRelease, HostControlRelease, Mock, Mock]:
    control = ControlRelease(monkeypatch, failed=broken)
    target = control.target.model_copy(update={"published": True})
    held = Mock(return_value=None)
    control.lanes.release_start = held
    guest = Mock()
    guest.storage_busy.return_value = False
    control.proxy.host.guest_backup = guest
    return control, HostControlRelease(target, control.earlier, control.product, 11), held, guest


def keep_control_handoff(file: Path, control: ControlRelease, release: HostControlRelease) -> ControlHandoff:
    handoff = ControlHandoff(
        generation=GENERATION,
        working_image="sha256:" + "a" * 64,
        build=release.target.build,
        original=release.original,
        original_product=release.original_product,
        description=control.product,
        registration=release.registration,
        hostname="control.example.invalid",
    )
    save_control_file(file, handoff.model_dump_json())

    return handoff


@pytest.mark.parametrize("broken", [False, True])
def test_control_handoff_carries_the_same_request_through_process_replacement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    broken: bool,
) -> None:
    control, release, held, guest = host_control_fixture(monkeypatch, broken=broken)
    file = tmp_path / "control-release.json"
    handoff = keep_control_handoff(file, control, release)

    def checked_archive(facts: BackupFacts) -> Snapshot:
        return Snapshot("fixture-archive", "fixture-id", datetime.now(UTC), facts)

    guest.start_backup.side_effect = checked_archive
    clean = str
    earlier_problem = "The earlier build already reported this problem."

    def interrupt(_action: steps.Switch, witness: Witness, *_args: object) -> None:
        witness.tell(f"{EARLIER_PROBLEM}{control.old}", earlier_problem)
        raise LaunchplaneKilled

    with patch.object(control.lanes, "take_release_switch", side_effect=interrupt), pytest.raises(LaunchplaneKilled):
        PendingControlMove(file, clean).move(control.lanes, NOBODY, permission=held)
    pending = PendingControlMove(file, clean)
    assert pending.handoff.backup.archive is not None
    assert pending.handoff.original.settings_revision == release.original.settings_revision
    with patch.object(control.lanes, "move_with_backup", wraps=control.lanes.move_with_backup) as resumed:
        result, verdict = pending.move(control.lanes, NOBODY, permission=held)
    resumed_witness: Witness = resumed.call_args.args[3]
    assert control.old in resumed_witness.commanded("stop")
    assert resumed_witness.earlier_problems[control.old] == earlier_problem
    assert verdict is Verdict.COMMITTED
    assert result.move.data_set == release.original.data_set
    assert result.move.outcome is (Outcome.PUBLIC_CHECK_FAILED if broken else Outcome.SWITCHED)
    assert (result.move.container_receiving_visitors == control.old) is broken

    restart = PendingControlMove(file, clean)
    assert restart.handoff.generation == handoff.generation
    with patch.object(control.lanes, "move_with_backup", side_effect=AssertionError("the move already ended")):
        assert restart.move(control.lanes, NOBODY, permission=held) == (result, verdict)

    recipient = result.move.container_receiving_visitors
    assert recipient is not None
    instance = control.proxy.host.instances[recipient]
    control.proxy.host.instances[recipient] = instance.model_copy(update={"state": STOPPED})
    with pytest.raises(Waiting):
        restart.move(control.lanes, NOBODY, permission=held)


def test_control_handoff_resumes_failed_release_cleanup_without_trying_the_build_again(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    control, release, held, _guest = host_control_fixture(monkeypatch)
    file = tmp_path / "control-release.json"
    keep_control_handoff(file, control, release)
    expected = steps.MoveResult(
        product=CONTROL_PRODUCT,
        lane="production",
        build=release.target.build,
        web_address=web_address_of(CONTROL_PRODUCT, "production"),
        outcome=Outcome.CHECK_FAILED,
        container_receiving_visitors=control.old,
        data_set=release.original.data_set,
        error="The candidate did not pass its check.",
    )
    mover = Mock(return_value=ControlResult(expected, None))
    monkeypatch.setattr(control_handoff, "move_control_release", mover)
    with patch.object(control.lanes, "clean_up", side_effect=[LaunchplaneKilled, []]) as cleanup:
        with pytest.raises(LaunchplaneKilled):
            PendingControlMove(file, str).move(control.lanes, NOBODY, permission=held)
        cleanup.assert_called_once()
        cleanup.reset_mock()
        result, verdict = PendingControlMove(file, str).move(control.lanes, NOBODY, permission=held)
        cleanup.assert_called_once()
    mover.assert_called_once()
    assert verdict is Verdict.NONE
    assert result.move == expected


@pytest.mark.parametrize("already_serving", [False, True])
def test_control_worker_start_failure_leaves_only_a_closed_site_in_recovery(
    monkeypatch: pytest.MonkeyPatch,
    *,
    already_serving: bool,
) -> None:
    control = ControlRelease(monkeypatch)
    facts = control.product.model_dump(mode="json")
    facts["odoo"]["production_jobs"] = {}
    control.product = Product.model_validate(facts)
    control.earlier = control.earlier.model_copy(update={"settings_revision": control.product.settings_revision})
    control.proxy.host.instances[control.old] = control.earlier
    control.target = control.target.model_copy(update={"settings_revision": control.product.settings_revision})

    host = control.proxy.host
    reason = "The fixture worker could not start."
    refused = Mock(wraps=host.start_background_service, side_effect=ContainerHostRefused(reason))
    monkeypatch.setattr(host, "start_background_service", refused)
    if already_serving:
        control.target = control.target.model_copy(update={"build": control.earlier.build})
        assert control.release().outcome is Outcome.BACKGROUND_SERVICE_FAILED
        assert control.receipt is None
        return

    with pytest.raises(RefreshWaiting) as failure:
        control.release()
    assert reason in str(failure.value)
    assert control.receipt is not None
    control.barrier.open_door.assert_not_called()

    refused.side_effect = None
    assert control.release(2).outcome is Outcome.SWITCHED
    assert control.opened == [False]


def test_control_handoff_keeps_the_earlier_release_settings_revision(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    control, release, _held, _guest = host_control_fixture(monkeypatch)
    fixture = Path(__file__).resolve().parents[1] / "addons/launchplane/tests/released_odoo.json"
    released: dict[str, object] = loads(fixture.read_text())
    original = Product.model_validate(released["description"])
    description = control.product.model_copy(update={"testing_settings": {"fixture": True}})
    handoff = keep_control_handoff(tmp_path / "control-release.json", control, release)
    handoff = handoff.model_copy(update={"original_product": original, "description": description})
    resumed = ControlHandoff.model_validate_json(handoff.model_dump_json())
    revision = released["revision"]
    assert isinstance(revision, str)
    assert resumed.original_product.matches_revision(revision, "production")
    assert resumed.description.settings_revision == description.settings_revision


def test_control_release_cannot_reach_backup_without_the_hold_check(monkeypatch: pytest.MonkeyPatch) -> None:
    control = ControlRelease(monkeypatch)
    target = control.target.model_copy(update={"published": True})
    release = HostControlRelease(target, control.earlier, control.product, 11)
    guest = Mock()
    control.proxy.host.guest_backup = guest
    witness = Witness(generation=GENERATION, attempt=1)

    with pytest.raises(Stopped):
        move_control_release(control.lanes, release, witness, ControlBackup(ControlBackupState(), Mock()), permission=None)

    guest.start_backup.assert_not_called()
    assert control.serving == control.old


@pytest.mark.parametrize("broken", [False, True])
def test_host_control_release_uses_the_saved_backup_and_the_shared_move(monkeypatch: pytest.MonkeyPatch, *, broken: bool) -> None:
    control, release, held, guest = host_control_fixture(monkeypatch, broken=broken)
    held.return_value = RELEASE_HELD
    by = Witness(generation=GENERATION, attempt=1)
    stored: list[ControlBackupState] = []
    task = "fixture-backup-task"
    guest.start_backup.return_value = task

    def checked_archive(saved_task: str, facts: BackupFacts) -> Snapshot:
        assert saved_task == task
        return Snapshot("checked-fixture", "archive-id", datetime.now(UTC), facts)

    guest.check_backup.side_effect = checked_archive

    with pytest.raises(RefreshWaiting):
        move_control_release(
            control.lanes, release, by, ControlBackup(ControlBackupState(), stored.append), permission=control.lanes.release_start
        )
    guest.start_backup.assert_not_called()

    held.return_value = None
    with pytest.raises(RefreshWaiting):
        move_control_release(
            control.lanes, release, by, ControlBackup(ControlBackupState(), stored.append), permission=control.lanes.release_start
        )
    assert stored[-1].task == task

    recovered = move_control_release(
        control.lanes,
        release,
        Witness(generation=GENERATION, attempt=2),
        ControlBackup(stored[-1], stored.append),
        permission=control.lanes.release_start,
    )

    guest.start_backup.assert_called_once()
    assert recovered.archive is not None
    assert recovered.archive.facts.release_build == release.target.build
    expected = steps.Outcome.PUBLIC_CHECK_FAILED if broken else steps.Outcome.SWITCHED
    assert recovered.move.outcome is expected
    assert recovered.move.data_set == control.earlier.data_set
    assert (recovered.move.container_receiving_visitors == control.old) is broken
    if not broken:
        guest.release_archive.side_effect = GuestBackupUnavailable("PBS stopped answering after the switch.")
        reread = move_control_release(
            control.lanes,
            release,
            Witness(generation=GENERATION, attempt=3),
            ControlBackup(stored[-1], stored.append),
            permission=None,
        )
        assert reread.move.outcome is steps.Outcome.SWITCHED
        assert reread.archive == recovered.archive
        guest.start_backup.assert_called_once()
        guest.release_archive.assert_not_called()


@pytest.mark.parametrize("interrupt_resume", [False, True])
def test_host_control_release_recovers_a_deferred_seal(monkeypatch: pytest.MonkeyPatch, *, interrupt_resume: bool) -> None:
    control, release, held, guest = host_control_fixture(monkeypatch)
    saved = ControlBackupState(task="old-task")

    def checked_archive(_task: str, facts: BackupFacts) -> Snapshot:
        return Snapshot("old-archive", "old-id", datetime.now(UTC), facts)

    def ready_archive(facts: BackupFacts) -> Snapshot:
        return Snapshot("fresh-archive", "fresh-id", datetime.now(UTC), facts)

    guest.check_backup.side_effect = checked_archive
    guest.start_backup.side_effect = ready_archive
    fold = control.proxy.host.overlay_step
    busy = True
    arm_hold_during_resume = False

    def seal(step: steps.OverlayStep) -> None:
        if busy and step.operation == "seal":
            reason = "The storage job is still running."
            raise GuestBackupUnavailable(reason)
        fold(step)

    def record(state: ControlBackupState) -> None:
        nonlocal saved, arm_hold_during_resume
        saved = state
        if arm_hold_during_resume and saved.capture and saved.refusal is not None and not saved.reopened:
            held.return_value = RELEASE_HELD
            arm_hold_during_resume = False

    monkeypatch.setattr(control.proxy.host, "overlay_step", seal)
    with pytest.raises(HostBackupWaiting) as deferred:
        move_control_release(
            control.lanes,
            release,
            Witness(generation=GENERATION, attempt=1, wait_for_read=Mock()),
            ControlBackup(saved, record),
            permission=control.lanes.release_start,
        )

    assert deferred.value.recovered
    assert control.serving == control.old
    assert (saved.reopened, saved.task, saved.archive) == (True, None, None)
    assert saved.capture is not None
    assert all(pair.generation != GENERATION for pair in control.proxy.host.data_sets.values())
    busy = False

    attempt = 2
    if interrupt_resume:
        arm_hold_during_resume = True
        with pytest.raises(RefreshWaiting):
            move_control_release(
                control.lanes,
                release,
                Witness(generation=GENERATION, attempt=attempt),
                ControlBackup(saved, record),
                permission=control.lanes.release_start,
            )
        assert saved.refusal is not None
        assert not saved.reopened
        assert control.serving == control.old
        held.return_value = None
        attempt += 1
        with pytest.raises(HostBackupWaiting) as restored:
            move_control_release(
                control.lanes,
                release,
                Witness(generation=GENERATION, attempt=attempt),
                ControlBackup(saved, record),
                permission=control.lanes.release_start,
            )
        assert restored.value.recovered
        assert control.serving == control.old
        assert saved.reopened
        attempt += 1

    finish = move_control_release(
        control.lanes,
        release,
        Witness(generation=GENERATION, attempt=attempt),
        ControlBackup(saved, record),
        permission=control.lanes.release_start,
    )
    assert finish.move.outcome is Outcome.SWITCHED
    assert finish.archive is not None
    assert finish.archive.facts.capture == saved.capture
    assert saved.refusal is None


def test_a_held_host_control_release_can_be_cancelled_before_its_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    control, release, held, guest = host_control_fixture(monkeypatch)
    held.return_value = RELEASE_HELD
    witness = Witness(generation=GENERATION, attempt=1, cancel_asked=lambda: True)

    with pytest.raises(Cancelled):
        move_control_release(
            control.lanes, release, witness, ControlBackup(ControlBackupState(), Mock()), permission=control.lanes.release_start
        )

    guest.start_backup.assert_not_called()
    held.assert_not_called()
    assert control.serving == control.old


def test_a_lost_control_rollback_reply_keeps_the_checked_backup_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    control, release, _held, guest = host_control_fixture(monkeypatch, broken=True)
    host = control.proxy.host
    saved = ControlBackupState()
    archive: Snapshot | None = None

    def start_backup(facts: BackupFacts) -> Snapshot:
        nonlocal archive
        created = Snapshot("fixture-release-archive", "fixture-id", datetime.now(UTC), facts)
        archive = created
        return created

    def record(state: ControlBackupState) -> None:
        nonlocal saved
        saved = state

    guest.start_backup.side_effect = start_backup
    with patch.object(control.lanes, "take_release_switch", side_effect=LaunchplaneKilled), pytest.raises(LaunchplaneKilled):
        move_control_release(
            control.lanes,
            release,
            Witness(generation=GENERATION, attempt=1),
            ControlBackup(saved, record),
            permission=control.lanes.release_start,
        )

    assert archive is not None
    capture = archive.facts.capture
    helper_failed = ContainerHostRefused("The control storage helper did not answer.")
    monkeypatch.setattr(host, "open_guest_backup", Mock(side_effect=helper_failed))
    edit = cast(Callable[..., str], control.proxy.edit)
    address = web_address_of(CONTROL_PRODUCT, "production")

    def lose_reply(*args: object, **kwargs: object) -> str:
        result = edit(*args, **kwargs)
        if control.proxy.written.get(address) == control.old:
            assert control.proxy.gate.verdict(address, GENERATION).verdict is Verdict.COMMITTED
            raise LaunchplaneKilled
        return result

    monkeypatch.setattr(control.proxy, "edit", lose_reply)
    with pytest.raises(LaunchplaneKilled):
        move_control_release(
            control.lanes,
            release,
            Witness(generation=GENERATION, attempt=2),
            ControlBackup(saved, record),
            permission=control.lanes.release_start,
        )

    assert control.proxy.written[address] == control.old
    assert saved.capture == capture
    monkeypatch.setattr(control.proxy, "edit", edit)
    unavailable = Mock(side_effect=AssertionError("The request store is offline."))
    returned = move_control_release(
        control.lanes, release, Witness(generation=GENERATION, attempt=3), ControlBackup(saved, record), permission=unavailable
    )
    unavailable.assert_not_called()
    guest.release_archive.assert_not_called()
    assert returned.move.outcome is Outcome.PUBLIC_CHECK_FAILED
    assert returned.archive == archive
    assert returned.move.data_set == control.earlier.data_set
    assert control.serving == control.old


@pytest.mark.parametrize("confirmed", [True, False])
def test_rerunning_a_finished_control_release_does_not_close_the_live_site(monkeypatch: pytest.MonkeyPatch, confirmed: bool) -> None:
    control = ControlRelease(monkeypatch)
    finished = control.release()
    monkeypatch.setattr(control.barrier, "is_open", Mock(return_value=confirmed))

    if confirmed:
        assert control.release().outcome is Outcome.SWITCHED
    else:
        with pytest.raises(NeedsOperator, match="Nothing was changed"):
            control.release()

    assert control.serving == finished.container_receiving_visitors
    control.barrier.reopen_database.assert_called_once()


def test_a_retry_after_an_interrupted_arming_lifts_the_barrier_instead_of_spinning_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control = ControlRelease(monkeypatch)
    host, proxy = control.proxy.host, control.proxy
    fenced = Mock(side_effect=control.arm)

    def interrupted(database: str, _attempt: int) -> None:
        control.receipt = BarrierReceipt(generation=GENERATION, database=database)
        proxy.failing.update(name for name, part in host.instances.items() if part.generation == GENERATION)
        control.barrier.arm.side_effect = fenced
        raise BarrierUnproven("PostgreSQL did not confirm the control write barrier.")

    def disarm(database: str, *, fenced_attempt: int | None = None) -> None:
        assert control.receipt is not None and control.receipt.database == database
        assert fenced_attempt is None
        control.receipt = None
        proxy.failing.clear()

    control.barrier.arm.side_effect = interrupted
    control.barrier.disarm.side_effect = disarm
    with pytest.raises(NeedsOperator, match="did not confirm"):
        control.release()

    result = control.release()

    assert result.outcome is Outcome.SWITCHED
    control.barrier.disarm.assert_called_once()
    fenced.assert_called_once()


@pytest.mark.parametrize("interruption", ["before switch", "staged switch", "late commit", "lost unfence reply"])
def test_a_retry_after_fencing_but_before_switching_rechecks_current_data(
    monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    control = ControlRelease(monkeypatch)
    gate = control.proxy.gate
    address = web_address_of(CONTROL_PRODUCT, "production")
    candidate = ""

    def interrupted(database: str, attempt: int) -> None:
        nonlocal candidate
        control.arm(database, attempt)
        [candidate] = [part.container for part in control.proxy.host.instances.values() if part.generation == GENERATION]
        if interruption == "staged switch":
            gate.of(GENERATION).armed = attempt, candidate
        raise LaunchplaneKilled

    control.barrier.arm.side_effect = interrupted
    with pytest.raises(LaunchplaneKilled):
        control.release()
    assert gate.verdict(address, GENERATION).verdict is Verdict.NONE
    assert control.serving == BACK_SOON

    discard = gate.discard

    def discard_after_fencing(web: str, generation: str, attempt: int, container: str) -> GateAnswer:
        if container == candidate:
            assert gate.switch(web, generation, attempt - 1, candidate).verdict is Verdict.NONE
        return discard(web, generation, attempt, container)

    def disarm(_database: str, *, fenced_attempt: int | None) -> None:
        assert control.serving == BACK_SOON
        assert candidate not in control.proxy.host.instances
        if interruption == "lost unfence reply" and fenced_attempt is not None:
            assert control.receipt is not None
            control.receipt = control.receipt.model_copy(update={"phase": "arming"})
            raise LaunchplaneKilled
        control.receipt = None

    control.barrier.arm.side_effect = control.arm
    control.barrier.disarm.side_effect = disarm
    monkeypatch.setattr(gate, "discard", discard_after_fencing)

    if interruption == "late commit":
        fence = gate.fence

        def fence_after_commit(web: str, generation: str, attempt: int) -> GateAnswer:
            assert gate.switch(web, generation, attempt, candidate).verdict is Verdict.COMMITTED
            return fence(web, generation, attempt)

        monkeypatch.setattr(gate, "fence", fence_after_commit)
        with pytest.raises(Waiting):
            control.release(attempt=2)
        control.barrier.disarm.assert_not_called()
    elif interruption == "lost unfence reply":
        with pytest.raises(LaunchplaneKilled):
            control.release(attempt=2)

    result = control.release(attempt=3 if interruption in ("late commit", "lost unfence reply") else 2)

    assert result.outcome is Outcome.SWITCHED
    assert result.data_set == control.earlier.data_set
    assert control.serving == result.container_receiving_visitors


def test_a_control_writer_that_will_not_stay_up_after_the_switch_is_stopped_in_maintenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control = ControlRelease(monkeypatch, writer=True)
    host = control.proxy.host
    host.background_services_that_stop.add(BUILD_B.build)

    with pytest.raises(NeedsOperator, match="did not stay up"):
        control.release()

    # Its database is open, so the next attempt goes on from the new site. The door keeps visitors out until then.
    assert control.serving not in (BACK_SOON, control.old)
    assert host.background_services
    assert all(part.state is STOPPED for part in host.background_services.values())
    control.barrier.open_door.assert_not_called()


@pytest.mark.parametrize("interruption", [Waiting, ContainerHostError])
def test_a_wait_after_the_control_door_closed_stops_only_this_release_s_writer(
    monkeypatch: pytest.MonkeyPatch, interruption: type[Exception]
) -> None:
    control = ControlRelease(monkeypatch, writer=True)
    host = control.proxy.host
    awaited = host.await_background_service

    def interrupted(container: str, steady_seconds: float) -> None:
        awaited(container, steady_seconds)
        own = host.background_services[container]
        host.background_services["newer-release-background-service"] = own.model_copy(
            update={"container": "newer-release-background-service", "generation": LATER}
        )
        raise interruption("The host did not answer.")

    monkeypatch.setattr(host, "await_background_service", interrupted)
    with pytest.raises(interruption, match="did not answer"):
        control.release()

    states = {name: part.state for name, part in host.background_services.items()}
    assert states.pop("newer-release-background-service") is not STOPPED
    assert states and all(state is STOPPED for state in states.values())
    assert control.proxy.written[web_address_of(CONTROL_PRODUCT, "production")] != BACK_SOON


def test_a_wait_during_a_verified_return_stops_the_restarted_earlier_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    control = ControlRelease(monkeypatch, failed=True, writer=True)
    host = control.proxy.host
    start = host.start_part

    def interrupted(container: str, by: Witness = NOBODY) -> None:
        start(container, by)
        if container in host.background_services and control.receipt is not None and control.receipt.phase == "returning":
            raise Waiting("The host did not answer.")

    monkeypatch.setattr(host, "start_part", interrupted)
    with pytest.raises(Waiting, match="did not answer"):
        control.release()

    assert host.background_services
    assert all(part.state is STOPPED for part in host.background_services.values())


def test_a_plain_instance_left_by_an_earlier_attempt_that_fails_its_check_brings_back_the_original(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes, proxy, old = serving()
    proxy.host.instances[old] = proxy.host.instances[old].model_copy(update={"settings_revision": TK.settings_revision})
    mount_release_overlays(monkeypatch, proxy)
    start = proxy.host.start_instance

    def killed_after_plain(to: LaneBuild, name: str, *rest: object) -> None:
        start(to, name, *rest)  # type: ignore[arg-type]
        if "-plain" in name:
            proxy.failing.add(name)
            raise LaunchplaneKilled

    monkeypatch.setattr(proxy.host, "start_instance", killed_after_plain)
    with pytest.raises(LaunchplaneKilled):
        lanes.move(BUILD_B, GENERATION, 1, first())
    monkeypatch.setattr(proxy.host, "start_instance", start)

    result = lanes.move(BUILD_B, GENERATION, 2, Witness(generation=GENERATION, attempt=2))

    assert result.outcome is Outcome.CHECK_FAILED
    assert proxy.loaded_to(WEB_ADDRESS) == old


def test_a_control_release_cannot_fall_back_to_the_ordinary_wal_check() -> None:
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, TK)
    target = BUILD_A.model_copy(update={"product": CONTROL_PRODUCT, "lane": "production"})

    with pytest.raises(Stopped, match="on its host with the NGINX write barrier"):
        lanes.move_with_backup(target, GENERATION, 1, first(), backup=(11, Mock()), check_host_backup=Mock())

    assert not proxy.host.actions


@pytest.mark.parametrize(("lane", "stays_closed"), [("production", True), ("testing", False)])
def test_only_launchplanes_own_production_stays_closed_when_the_earlier_build_cannot_return(
    monkeypatch: pytest.MonkeyPatch, lane: str, *, stays_closed: bool
) -> None:
    waits = steps.Wait("The earlier build failed its check.")
    monkeypatch.setattr(updating.copying, "bring_back", Mock(return_value=waits))
    refused = steps.CheckRefused("candidate", "It did not answer.")
    target = BUILD_A.model_copy(update={"product": CONTROL_PRODUCT, "lane": lane})
    move = Mock(target=target, replacing_unhealthy=False)
    move.gate.verdict = Verdict.COMMITTED

    step = updating.bring_back_for_release(move, Mock(done=[refused], copy=None))

    assert isinstance(step, steps.OperatorWait) is stays_closed


def test_a_control_release_without_odoo_checks_cannot_return_to_the_earlier_build(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, TK)
    product = TK.model_copy(update={"health_path": "/web/health", "odoo": None})
    monkeypatch.setattr(lanes, "control_barrier", Mock(return_value=Mock(generation=GENERATION)))
    monkeypatch.setattr(lanes, "read_product", Mock(return_value=product))
    target = BUILD_A.model_copy(
        update={"product": CONTROL_PRODUCT, "lane": "production", "settings_revision": product.settings_revision}
    )

    with pytest.raises(Stopped, match="Odoo checks"):
        lanes.move_with_backup(
            target,
            GENERATION,
            1,
            first(),
            backup=(11, Mock()),
            check_host_backup=Mock(),
            original=product,
            original_instance=Mock(),
        )

    assert not proxy.host.actions


def test_a_backup_that_begins_while_the_build_is_prepared_never_closes_the_site(monkeypatch: pytest.MonkeyPatch) -> None:
    current = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(current)
    mount_release_overlays(monkeypatch, proxy)
    address = web_address_of(current.product, current.lane)
    original = lanes.read_product(current.product)
    target = BUILD_B.model_copy(update={"lane": "production", "settings_revision": original.settings_revision})
    idle = Mock(side_effect=[RefreshWaiting(OTHER_BACKUP, "Launchplane"), None])
    writes = ReleaseWriteCheck(Mock(return_value=None), Mock())
    release = partial(
        lanes.move_with_backup, target, GENERATION, backup=(1, Mock()), original=original, writes=writes, check_idle=idle
    )

    with pytest.raises(RefreshWaiting, match=OTHER_BACKUP):
        release(1, first())
    assert proxy.written[address] == proxy.loaded_to(address) == old

    assert release(2, Witness(generation=GENERATION, attempt=2)).outcome is Outcome.SWITCHED
    assert idle.call_count == 2


def test_persistent_snapshot_wait_defers_the_backup_for_recovery() -> None:
    step = steps.OverlayStep("seal", "original", "copy")
    busy = Mock(side_effect=GuestBackupUnavailable("Snapshot pending"))
    wait = Mock()
    result = Lanes.try_release_step(busy, step, first(wait_for_read=wait))
    assert isinstance(result, steps.BackupDeferred)
    wait.assert_called_once()


def test_a_release_with_empty_data_requires_the_backup_before_switching() -> None:
    proxy = PretendProxy(PretendHost())
    product = Product()
    lanes = lanes_on(proxy, product)
    source = BUILD_A.model_copy(update={"lane": "production", "build": "plain:old", "published": False})
    original = lanes.move(source, EARLIER, 1)
    target = source.model_copy(update={"build": "plain:new", "settings_revision": product.settings_revision})
    observed: list[str | None] = []

    def check_backup() -> None:
        observed.append(proxy.loaded_to(original.web_address))

    moved = lanes.move_with_backup(target, GENERATION, 1, first(), backup=(11, lambda _: None), check_host_backup=check_backup)

    assert moved.outcome is Outcome.SWITCHED
    assert observed == [original.container_receiving_visitors]
    assert moved.data_set is None


def first_database_release_target(product: Product) -> LaneBuild:
    return BUILD_A.model_copy(
        update={"lane": "production", "build": "first:release", "published": False, "settings_revision": product.settings_revision}
    )


@pytest.mark.parametrize("destination_ok", [True, False])
def test_first_production_requires_the_selected_bundle_to_pass_its_destination_check(
    destination_ok: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = PretendProxy(PretendHost())
    assert TK.odoo is not None
    odoo = TK.odoo.model_copy(update={"production_secrets": ("account",)})
    product = TK.model_copy(update={"odoo": odoo, "odoo_bundle": "prior"})
    lanes = lanes_on(proxy, product)
    target = BUILD_A.model_copy(update={"lane": "production", "settings_revision": product.settings_revision})
    address = web_address_of(target.product, target.lane)
    checked: list[Update] = []

    def check(action: Update, _by: Witness) -> CommandResult:
        assert address not in proxy.loaded
        checked.append(action)
        return CommandResult(0 if destination_ok else 1, "")

    monkeypatch.setattr(proxy.host, "run_once", check)
    released = lanes.move_with_backup(
        target,
        GENERATION,
        1,
        first(),
        backup=(11, lambda _: None),
        first_production=True,
        destination_checks={"account": DestinationCheck(model="fixture.account", method="action_verify_account")},
        check_host_backup=lambda: None,
        writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
    )
    assert [action.private_destination for action in checked] == ["account"]
    assert released.outcome is (Outcome.SWITCHED if destination_ok else Outcome.NOT_UPDATED)
    assert (address in proxy.loaded) == destination_ok


@pytest.mark.parametrize("database", [None, Database(image="postgres:18")], ids=["no database", "database"])
@pytest.mark.parametrize("confirmed", [True, False], ids=["right key", "wrong key"])
def test_a_websites_changed_key_serves_only_after_its_own_build_confirms_where_it_leads(
    database: Database | None, monkeypatch: pytest.MonkeyPatch, *, confirmed: bool
) -> None:
    website = Product(
        database=database,
        production_settings={"SITE_KEY": "site"},
        background_service=BackgroundService(command=["work"], production_settings={"JOB_KEY": "job"}),
        production_destinations={"job": WebsiteDestinationCheck(command=["check-job"])},
        odoo_bundle="same",
    )
    target = BUILD_A.model_copy(update={"lane": "production", "settings_revision": website.settings_revision})
    lanes, proxy, old = serving(target, product=website)
    mount_release_overlays(monkeypatch, proxy)
    changed = website.model_copy(update={"odoo_bundle": "next"})
    lanes.read_product = Mock(return_value=changed)
    address = web_address_of(target.product, target.lane)
    ran: list[Update] = []
    checks: DestinationChecks = {"job": WebsiteDestinationCheck(command=["check-job"])}

    def check(action: Update, _by: Witness) -> CommandResult:
        assert proxy.loaded_to(address) == (BACK_SOON if database else old)
        ran.append(action)
        return CommandResult(0 if confirmed else 1, "invented private output")

    monkeypatch.setattr(proxy.host, "run_once", check)
    result = lanes.move_with_backup(
        target.model_copy(update={"settings_revision": changed.settings_revision}),
        GENERATION,
        1,
        first(),
        backup=(11, lambda _: None),
        original=website,
        original_instance=proxy.host.instances[old],
        destination_checks=checks,
        settings_only=database is not None,
        writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
    )
    [step] = ran
    assert (step.command, step.target.run.private_variables, step.target.run.odoo_bundle) == (
        ("check-job",),
        {"JOB_KEY": "job"},
        "next",
    )
    assert (step.use is None) == (database is None)
    assert "invented" not in str(result)
    if confirmed:
        assert result.outcome is Outcome.SWITCHED
        assert proxy.loaded_to(address) != old
    else:
        assert result.outcome is Outcome.NOT_UPDATED
        assert str(result.error).startswith(private_check_failure("job"))
        assert proxy.loaded_to(address) == old


def test_first_database_release_switches_only_after_the_guest_backup_check() -> None:
    proxy = PretendProxy(PretendHost())
    product = Product(database=Database(image="postgres:18"))
    lanes = lanes_on(proxy, product)
    target = first_database_release_target(product)
    address = web_address_of(target.product, target.lane)
    backup_checked = False

    def check_backup() -> None:
        assert address not in proxy.loaded
        if not backup_checked:
            raise Waiting("The empty guest backup is still being checked.")

    def release() -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            1,
            first(),
            backup=(11, lambda _: None),
            first_production=True,
            check_host_backup=check_backup,
            writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
        )

    with pytest.raises(Waiting):
        release()
    assert proxy.gate.verdict(address, GENERATION).verdict is Verdict.NONE
    backup_checked = True
    moved = release()
    assert moved.outcome is Outcome.SWITCHED
    assert moved.data_set


def test_failed_reopen_of_first_production_closes_its_new_route(monkeypatch: pytest.MonkeyPatch) -> None:
    product = Product(database=Database(image="postgres:18"))
    target = first_database_release_target(product)
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, product)
    address = web_address_of(target.product, target.lane)

    def wrong(_site: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        return None if container == BACK_SOON else PageFailure(PageState.WRONG, "Wrong site", container)

    def written(_position: str) -> None:
        raise NeedsOperator

    monkeypatch.setattr(proxy, "why_web_address_fails", wrong)
    with pytest.raises(NeedsOperator):
        lanes.move_with_backup(
            target,
            GENERATION,
            1,
            first(),
            backup=(1, Mock()),
            first_production=True,
            writes=ReleaseWriteCheck(lambda _: None, written),
        )
    assert proxy.loaded_to(address) == BACK_SOON
    [winner] = proxy.host.instances.values()
    assert winner.data_set
    with pytest.raises(NeedsOperator):
        lanes.move_with_backup(target, GENERATION, 2, first(2), backup=(1, Mock()), placed_data=winner.data_set)
    assert proxy.loaded_to(address) == BACK_SOON
    assert proxy.host.instances[winner.container].state == STOPPED

    missed = [PageFailure(PageState.UNREAD, "The Back soon page did not answer.")]

    def misses_back_soon_once(_site: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        return missed.pop() if container == BACK_SOON and missed else None

    monkeypatch.setattr(proxy, "why_web_address_fails", misses_back_soon_once)
    result = lanes.move_with_backup(target, GENERATION, 3, first(3), backup=(1, Mock()), placed_data=winner.data_set)
    assert result.outcome is Outcome.SWITCHED
    assert not missed
    assert proxy.loaded_to(address) == winner.container


def rehearsal_data(target: LaneBuild, rehearsal: str) -> dict[str, DataSet]:
    if rehearsal == "empty":
        return {}
    old = data_set_named("earlier", state=None).model_copy(
        update={
            "product": target.product,
            "lane": target.lane,
            "generation": EARLIER,
            "other_generations": (None, LATER),
            "set_aside": "marker",
        }
    )
    kept = {old.data_set: old}
    if rehearsal == "with copy":
        kept["offline"] = old.model_copy(
            update={"data_set": "offline", "set_aside": None, "copy_of": old.data_set, "release_copy": True, "other_generations": ()}
        )
    return kept


@pytest.mark.parametrize("rehearsal", ["empty", "set aside", "with copy"])
@pytest.mark.parametrize("failure", ["private", "cancel", "public", "public after writes"])
def test_first_database_release_can_restart_after_a_failed_check_without_losing_writes(failure: str, rehearsal: str) -> None:
    proxy = PretendProxy(PretendHost())
    proxy.host.unopened_generations.add(GENERATION)
    product = Product(database=Database(image="postgres:18"))
    lanes = lanes_on(proxy, product)
    target = first_database_release_target(product)
    address = web_address_of(target.product, target.lane)
    kept = rehearsal_data(target, rehearsal)
    proxy.host.data_sets.update(kept)
    canceled = False

    def fail(container: str) -> None:
        nonlocal canceled
        if failure == "private":
            proxy.failing.add(container)
        elif failure == "cancel":
            canceled = True
        else:
            proxy.not_answering[address] = "The public check failed."

    def verify(_position: str) -> None:
        if failure == "public after writes":
            raise ContainerHostError("The database changed after the switch.")

    proxy.while_checking = fail
    writes = ReleaseWriteCheck(lambda _: None, verify)
    if failure == "public after writes":
        with pytest.raises(Waiting):
            lanes.move_with_backup(target, GENERATION, 1, first(), backup=(11, lambda _: None), first_production=True, writes=writes)
        assert proxy.loaded_to(address) == BACK_SOON
        assert proxy.host.data_sets.keys() - kept.keys()
        return

    def release(witness: Witness) -> steps.MoveResult:
        return lanes.move_with_backup(
            target, GENERATION, 1, witness, backup=(11, lambda _: None), first_production=True, writes=writes
        )

    if failure == "cancel":
        with pytest.raises(Cancelled):
            release(first(cancel_asked=lambda: canceled))
    else:
        result = release(first())
        if failure == "private":
            assert result.outcome == Outcome.CHECK_FAILED
            lanes.fence(target.product, target.lane, GENERATION, 1)
            lanes.clean_up(target.product, target.lane, GENERATION, 1, first(), logins=True, first_production=True)
        else:
            assert result.outcome == Outcome.PUBLIC_CHECK_FAILED
    assert address not in proxy.loaded and proxy.host.data_sets == kept
    proxy.while_checking = lambda _: None
    proxy.not_answering.clear()
    restarted = lanes.move_with_backup(
        target, LATER, 2, Witness(generation=LATER, attempt=2), backup=(11, lambda _: None), first_production=True, writes=writes
    )
    assert restarted.outcome == Outcome.SWITCHED and restarted.data_set not in kept
    assert all(proxy.host.data_sets[name] == pair for name, pair in kept.items())


@pytest.mark.parametrize("first_live_release", [False, True])
def test_same_website_build_switches_only_for_first_live_release(first_live_release: bool) -> None:
    proxy = PretendProxy(PretendHost())
    website = Product()
    lanes = lanes_on(proxy, website)
    target = BUILD_A.model_copy(
        update={"lane": "production", "build": "website:one", "published": False, "settings_revision": website.settings_revision}
    )
    initial = lanes.move(target, EARLIER, 1)
    old = initial.container_receiving_visitors
    assert old is not None
    checked: list[str] = []
    proxy.while_checking = checked.append

    def check_backup() -> None:
        assert checked and checked[-1] != old
        assert proxy.loaded_to(initial.web_address) == old

    backup = Mock(side_effect=check_backup)
    result = lanes.move_with_backup(
        target,
        GENERATION,
        1,
        first(),
        backup=(11, lambda _: pytest.fail("A stateless release requires no database snapshot.")),
        check_host_backup=backup,
        first_live_release=first_live_release,
    )
    if first_live_release:
        backup.assert_called_once()
        assert result.outcome == Outcome.SWITCHED
        assert result.container_receiving_visitors == checked[-1]
        assert proxy.gate.verdict(initial.web_address, GENERATION).verdict is Verdict.COMMITTED
    else:
        backup.assert_not_called()
        assert result.outcome == Outcome.UNCHANGED
        assert proxy.loaded_to(initial.web_address) == old


@pytest.mark.parametrize("mode", ["release", "first live", "rollback", "hotfix", "prelaunch", "refused", "bot", "docker refused"])
def test_only_the_checked_live_website_can_reach_out_at_switch(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    site = Product(single_instance=mode == "bot", health_path="/health")
    current = BUILD_A.model_copy(update={"lane": "production", "build": "website:one", "run": site.run})
    lanes, proxy, old = serving(current, product=site)
    proxy.prelaunch = mode == "prelaunch"
    candidate = current.model_copy(update={"build": "website:two", "settings_revision": site.settings_revision})
    host = proxy.host
    checked: list[str] = []

    def outside(container: str) -> set[str]:
        return {network for network in host.instances[container].networks if not host.networks[network]}

    def private_check(container: str) -> None:
        assert not outside(container)
        checked.append(container)

    proxy.while_checking = private_check
    switch = proxy.gate.switch

    def at_gate(address: str, generation: str, attempt: int, container: str) -> GateAnswer:
        assert checked[-1] == container
        assert container in host.lane_reads
        assert bool(outside(container)) == (mode not in {"prelaunch", "bot"})
        if mode == "refused":
            raise GateAddressTaken
        return switch(address, generation, attempt, container)

    monkeypatch.setattr(proxy.gate, "switch", at_gate)
    if mode == "docker refused":
        connect = host.connect_live

        def refuse(container: str) -> None:
            connect(container)
            raise ContainerHostRefused

        monkeypatch.setattr(host, "connect_live", refuse)
    result = lanes.move_with_backup(
        candidate,
        GENERATION,
        1,
        first(),
        backup=(1, Mock()),
        original=site,
        original_instance=host.instances[old],
        first_live_release=mode == "first live",
        requested_rollback=mode == "rollback",
        replacing_unhealthy=mode == "hotfix",
        writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
    )
    if mode in {"refused", "docker refused"}:
        assert result.outcome is Outcome.CHECK_FAILED
        assert list(host.instances) == [old]
        assert proxy.loaded_to(result.web_address) == old
        assert not outside(old)
        assert all(host.networks.values())
    else:
        assert result.outcome is Outcome.SWITCHED
        assert proxy.loaded_to(result.web_address) == checked[-1]


def test_only_the_final_web_and_its_jobs_share_the_way_out(monkeypatch: pytest.MonkeyPatch) -> None:
    current = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(current)
    previous = lanes.read_product(current.product)
    assert previous.odoo
    product = previous.model_copy(update={"odoo": previous.odoo.model_copy(update={"production_jobs": ProductionJobs()})})
    monkeypatch.setattr(lanes, "read_product", Mock(return_value=product))
    mount_release_overlays(monkeypatch, proxy)
    host = proxy.host
    serving_web = host.instances[old]
    checked: list[str | None] = []

    def quiet(container: str) -> None:
        candidate = host.instances[container]
        if candidate.generation == GENERATION:
            assert all(host.networks[name] for name in candidate.networks)
            checked.append(candidate.data_set)

    def before_route(container: str) -> None:
        assert host.instances[container].data_set == serving_web.data_set
        assert checked[-1] == serving_web.data_set
        assert checked[0] != checked[-1]
        assert not any(part.state == InstanceState.RUNNING for part in host.background_services.values())
        connect(container)

    proxy.while_checking = quiet
    connect = host.connect_live
    monkeypatch.setattr(host, "connect_live", before_route)
    result = lanes.move_with_backup(
        BUILD_B.model_copy(update={"lane": "production", "settings_revision": product.settings_revision}),
        GENERATION,
        1,
        first(),
        backup=(1, Mock()),
        original=previous,
        original_instance=serving_web,
        writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
    )
    assert result.outcome == Outcome.SWITCHED
    web = proxy.loaded_to(result.web_address)
    [job] = host.background_services.values()
    assert live_network(web) in host.instances[web].networks
    assert live_network(web) in job.networks
    assert all(host.networks[name] for pair in host.data_sets.values() for db in pair.databases for name in db.networks)


@pytest.mark.parametrize("lane", ["testing", "preview-1"])
def test_disposable_websites_stay_on_internal_networks(lane: str) -> None:
    _, proxy, web = serving(BUILD_A.model_copy(update={"lane": lane}), product=Product())
    assert all(proxy.host.networks[name] for name in proxy.host.instances[web].networks)


@pytest.mark.parametrize(("same_build", "first_live_release"), [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("interruption", ["snapshot missing", "status after clone", "status at switch", "held before switch", None])
def test_data_release_requires_the_exact_snapshot_even_without_a_schema_update(
    same_build: bool,
    first_live_release: bool,
    interruption: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy = PretendProxy(PretendHost())
    original = Product(database=Database(image="postgres:18"))
    target = BUILD_A.model_copy(update={"lane": "production", "build": "website:one", "published": False})
    lanes = lanes_on(proxy, original)
    initial = lanes.move(target, EARLIER, 1)
    assert initial.container_receiving_visitors
    old = initial.container_receiving_visitors
    proxy.host.instances[old] = proxy.host.instances[old].model_copy(update={"settings_revision": original.settings_revision})
    chosen = (
        original.model_copy(update={"database": Database(image="postgres:18", address="next-db")})
        if same_build and not first_live_release
        else original
    )
    requested = target.model_copy(
        update={
            "build": target.build if same_build else "website:two",
            "settings_revision": chosen.settings_revision,
        }
    )
    clone = proxy.host.clone_data_set
    made: list[CloneDataSet] = []
    verified: list[steps.VerifyReleaseBackup] = []

    def capture(copy: CloneDataSet) -> None:
        made.append(copy)
        clone(copy)

    def verify(action: steps.VerifyReleaseBackup) -> None:
        assert made[-1].backup == action.facts
        assert proxy.loaded_to(initial.web_address) == BACK_SOON
        verified.append(action)
        refusals = {
            "snapshot missing": Stopped("The release snapshot is missing."),
            "status after clone": HostBackupWaiting(BackupRefusal.UNREAD),
        }
        refusal = refusals.get(interruption or "")
        if refusal is not None:
            raise refusal

    monkeypatch.setattr(proxy.host, "clone_data_set", capture)

    def description(_name: str) -> Product:
        return chosen

    lanes.read_product = description
    writes = ReleaseWriteCheck(lambda _: None, lambda _: None)

    def forward() -> str | None:
        return (
            "Releases are paused." if interruption == "held before switch" and any(check.switching for check in verified) else None
        )

    def check_host_backup() -> None:
        if interruption == "status at switch" and any(check.switching for check in verified):
            raise HostBackupWaiting(BackupRefusal.UNREAD)

    reopening: list[tuple[BackupRefusal, str | None]] = []

    def move() -> steps.MoveResult:
        return lanes.move_with_backup(
            requested,
            GENERATION,
            1,
            first(),
            backup=(11, verify),
            first_live_release=first_live_release,
            writes=writes,
            forward=forward,
            check_host_backup=check_host_backup,
            release_reopening=lambda refusal: reopening.append((refusal, proxy.loaded_to(initial.web_address))),
        )

    if interruption in ("status after clone", "status at switch"):
        with pytest.raises(HostBackupWaiting, match=BackupRefusal.UNREAD.reason) as waiting:
            move()
        assert waiting.value.recovered and waiting.value.actor == "Infrastructure operator"
        assert reopening == [(BackupRefusal.UNREAD, BACK_SOON)]
        assert proxy.loaded_to(initial.web_address) == old
        assert proxy.gate.verdict(initial.web_address, GENERATION).verdict is Verdict.NONE
        return
    result = move()
    assert verified, result
    assert verified[0].facts.build == target.build
    assert verified[0].facts.data_set == initial.data_set
    assert verified[0].facts.release_build == requested.build
    assert verified[0].facts.release_settings == chosen.settings_revision
    expected = {
        None: (Outcome.SWITCHED, ""),
        "held before switch": (Outcome.NOT_UPDATED, "paused"),
        "snapshot missing": (Outcome.NOT_UPDATED, "snapshot is missing"),
    }
    outcome, reason = expected[interruption]
    assert result.outcome == outcome
    assert reason in (result.error or "")
    assert (result.data_set == initial.data_set) == bool(reason)
    assert (proxy.loaded_to(initial.web_address) == old) == bool(reason)


class PlainTakeover:
    target = LaneBuild(
        product="site",
        lane="production",
        build="site:1",
        public_host="site.example",
        settings_revision=Product().settings_revision,
    )
    address = web_address_of(target.product, target.lane)

    def __init__(self, fault: str = "", *, routed_to: str = "old-web", killed_after: int | None = None) -> None:
        self.fault = fault
        self.reviewed = "old-web"
        self.proxy = PretendProxy(PretendHost())
        self.host = self.proxy.host
        self.lanes = lanes_on(self.proxy, Product())
        self.proxy.route(self.address, routed_to, public_host=self.target.public_host)
        self.proxy.while_checking = self.fail
        self.took, self.host.record = self.host.record, self.record
        self.host.killed_after = killed_after

    def record(self, action: str) -> None:
        assert self.proxy.written[self.address] != BACK_SOON, f"{action} closed the site"
        self.took(action)

    def fail(self, container: str) -> None:
        if self.fault == "private check":
            self.proxy.failing.add(container)
        elif self.fault == "public check":
            self.proxy.not_answering[str(self.target.public_host)] = "The public check failed."

    def run(self, attempt: int) -> steps.MoveResult:
        return self.lanes.move_with_backup(
            self.target,
            GENERATION,
            attempt,
            first(attempt, cancel_asked=lambda: self.fault == "cancel" and attempt > 1),
            backup=(11, lambda _: None),
            check_host_backup=lambda: None,
            first_production=True,
            old_site=OldSite(container="old-web", port=80, route=self.reviewed),
            previous_public_host=self.target.public_host,
            writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
        )

    def run_again_after_a_kill(self) -> Outcome | None:
        try:
            return self.run(1).outcome
        except LaunchplaneKilled:
            self.host.killed_after = None
        try:
            return self.run(2).outcome
        except Cancelled:
            return None


@pytest.mark.parametrize(
    ("fault", "ends"),
    [
        ("", {Outcome.SWITCHED}),
        ("private check", {Outcome.CHECK_FAILED}),
        ("public check", {Outcome.PUBLIC_CHECK_FAILED}),
        # A cancel wins until the gate commits the switch, and is too late after it.
        ("cancel", {None, Outcome.SWITCHED}),
    ],
)
def test_a_plain_takeover_killed_after_any_step_finishes_or_returns_and_never_closes_the_site(
    fault: str, ends: set[Outcome | None]
) -> None:
    whole = PlainTakeover(fault)
    whole.run(1)
    seen: set[Outcome | None] = set()
    for after in range(1, len(whole.host.actions) + 1):
        takeover = PlainTakeover(fault, killed_after=after)
        outcome = takeover.run_again_after_a_kill()
        seen.add(outcome)
        serving = takeover.proxy.loaded_to(takeover.address)
        assert takeover.proxy.public_hosts[takeover.address] == takeover.target.public_host
        if outcome is Outcome.SWITCHED:
            assert [serving] == list(takeover.host.instances)
        else:
            assert (serving, takeover.host.instances) == ("old-web", {})
    assert seen == ends


def test_a_plain_takeover_keeps_the_new_site_when_the_old_one_no_longer_answers() -> None:
    takeover = PlainTakeover("public check")
    takeover.proxy.failing.add("old-web")
    result = takeover.run(1)
    assert result.outcome is Outcome.PUBLIC_CHECK_FAILED
    assert [takeover.proxy.loaded_to(takeover.address)] == list(takeover.host.instances)


def test_a_plain_takeover_never_switches_a_route_that_differs_from_the_reviewed_one() -> None:
    takeover = PlainTakeover()
    takeover.reviewed = "old-web on another port"
    result = takeover.run(1)
    assert result.outcome is Outcome.CHECK_FAILED
    assert (takeover.proxy.loaded_to(takeover.address), takeover.host.instances) == ("old-web", {})


def test_a_plain_takeover_leaves_a_route_it_was_not_accepted_for() -> None:
    takeover = PlainTakeover(routed_to="another-web")
    with pytest.raises(Stopped, match="gained a route"):
        takeover.run(1)
    assert takeover.proxy.loaded_to(takeover.address) == "another-web"
    assert not takeover.host.instances


def test_a_plain_websites_new_private_values_replace_the_serving_container_of_the_same_build() -> None:
    original = Product(production_settings={"MAIL_KEY": "mail"}, odoo_bundle="old")
    selected = original.model_copy(update={"odoo_bundle": "next"})
    target = LaneBuild(product="site", lane="production", build="site:1", settings_revision=original.settings_revision)
    lanes, proxy, old = serving(target, product=original)
    active = proxy.host.instances[old]

    def description(_name: str) -> Product:
        return selected

    lanes.read_product = description
    request = target.model_copy(update={"settings_revision": selected.settings_revision})

    result = lanes.move_with_backup(
        request,
        GENERATION,
        1,
        first(1),
        backup=(11, lambda _action: None),
        check_host_backup=lambda: None,
        original=original,
        original_instance=active,
        writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
    )

    assert result.outcome == Outcome.SWITCHED, result
    assert old not in proxy.host.instances
    (now,) = proxy.host.instances.values()
    assert (now.build, now.settings_revision) == (target.build, selected.settings_revision)


@pytest.mark.parametrize("destination", ["accepted", "refused", "unread_after_restart"])
def test_same_build_settings_require_the_private_check_and_restore_the_old_bundle_on_refusal(
    destination: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert TK.odoo is not None
    odoo = TK.odoo.model_copy(update={"production_secrets": ("account",), "website_path": "/shop"})
    original = TK.model_copy(update={"odoo": odoo, "odoo_bundle": "old"})
    selected = original.model_copy(update={"odoo_bundle": "next"})
    target = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(target, product=original, public_address="https://example.test")
    mount_release_overlays(monkeypatch, proxy)
    active = proxy.host.instances[old]
    proxy.host.instances[old] = active = active.model_copy(update={"settings_revision": original.settings_revision})
    address = web_address_of(target.product, target.lane)
    ran: list[Update] = []
    candidate_starts: list[LaneBuild] = []
    real_start = proxy.host.start_instance
    overlay_step = proxy.host.overlay_step
    sealed: list[steps.OverlayStep] = []

    def check(action: Update, _by: Witness) -> CommandResult:
        ran.append(action)
        assert proxy.loaded_to(address) == BACK_SOON
        if destination == "unread_after_restart":
            raise LaunchplaneKilled("Worker stopped during the destination check.")
        return CommandResult(0 if destination == "accepted" else 1, "invented private output")

    def start(
        candidate: LaneBuild, container: str, use: DataSetUse | None, generation: str | None = None, by: Witness = NOBODY
    ) -> None:
        candidate_starts.append(candidate)
        real_start(candidate, container, use, generation, by)

    def seal(action: steps.OverlayStep) -> None:
        if action.operation == "seal":
            assert action.facts is not None
            assert action.facts.settings_revision == original.settings_revision
            assert proxy.loaded_to(address) == BACK_SOON
            sealed.append(action)
        overlay_step(action)

    monkeypatch.setattr(proxy.host, "run_once", check)
    monkeypatch.setattr(proxy.host, "start_instance", start)
    monkeypatch.setattr(proxy.host, "overlay_step", seal)

    def description(_name: str) -> Product:
        return selected

    lanes.read_product = description
    request = target.model_copy(update={"settings_revision": selected.settings_revision})

    def apply(attempt: int = 1, *, refusal: str | None = None) -> steps.MoveResult:
        return lanes.move_with_backup(
            request,
            GENERATION,
            attempt,
            first(attempt),
            backup=(11, lambda action: assert_backup_settings(action, original, selected)),
            check_host_backup=lambda: None,
            original=original,
            original_instance=active,
            destination_checks={"account": DestinationCheck(model="fixture.account", method="action_verify_account")},
            destination_refusal=refusal,
            settings_only=True,
            writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
        )

    if destination == "unread_after_restart":
        with pytest.raises(LaunchplaneKilled):
            apply()
        assert proxy.loaded_to(address) == BACK_SOON
        result = apply(2, refusal="The selected bundle could not be read.")
    else:
        result = apply()
    assert [(step.private_destination, step.target.run.odoo_bundle) for step in ran] == [("account", "next")]
    assert all(each.build == target.build for each in candidate_starts)
    if destination == "accepted":
        assert result.outcome == Outcome.SWITCHED
        assert result.container_receiving_visitors in proxy.host.lane_reads
        assert [each.run.odoo_bundle for each in candidate_starts] == ["next", "next"]
        assert sealed
    else:
        assert result.outcome == Outcome.NOT_UPDATED
        assert "invented private output" not in (result.error or "")
        assert proxy.loaded_to(address) == old
        assert not candidate_starts
        assert not sealed


def assert_backup_settings(action: steps.VerifyReleaseBackup, original: Product, selected: Product) -> None:
    assert action.facts.settings_revision == original.settings_revision
    assert action.facts.release_settings == selected.settings_revision


@pytest.mark.parametrize("fallback", ["verified", "unbound", "storage", "interrupted", "bot"])
def test_failed_release_check_reopens_only_the_checked_previous_instance(fallback: str) -> None:
    proxy = PretendProxy(PretendHost())
    original = Product(health_path="/earlier", single_instance=fallback == "bot")
    lanes = lanes_on(proxy, original)
    original_host = "store.example.com" if fallback == "interrupted" else None
    candidate_host = "new-store.example.com" if original_host else None
    target = BUILD_A.model_copy(
        update={
            "lane": "production",
            "build": "website:one",
            "run": original.run,
            "published": False,
            "public_host": original_host,
            "settings_revision": original.settings_revision,
        }
    )
    initial = lanes.move(target, EARLIER, 1)
    old = initial.container_receiving_visitors
    assert old is not None
    candidate = Product(health_path="/candidate", single_instance=original.single_instance)

    def description(_name: str) -> Product:
        return candidate

    lanes.read_product = description
    target = target.model_copy(
        update={"build": "website:two", "settings_revision": candidate.settings_revision, "public_host": candidate_host}
    )
    failed_host = candidate_host or initial.web_address
    checked: list[str] = []
    interrupted = False

    def fail_candidate_public(container: str) -> None:
        nonlocal interrupted
        checked.append(container)
        if container == old:
            assert proxy.loaded_to(initial.web_address) == BACK_SOON
            if fallback == "interrupted" and not interrupted:
                interrupted = True
                raise LaunchplaneKilled
            del proxy.not_answering[failed_host]
        else:
            proxy.not_answering[failed_host] = "The candidate's public check failed."
            if fallback == "storage":
                proxy.host.data_sets["unknown"] = DataSet(
                    product=target.product, lane=target.lane, data_set="unknown", networks=(), volumes=(), databases=()
                )

    proxy.while_checking = fail_candidate_public
    bound = None if fallback == "unbound" else proxy.host.instances[old]

    def release(attempt: int = 1) -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            attempt,
            first(attempt),
            backup=(11, lambda _: pytest.fail("A stateless website has no database snapshot.")),
            original=original,
            original_instance=bound,
            previous_public_host=original_host,
        )

    if fallback in {"unbound", "storage"}:
        request = Mock(work=Work.MOVE, product=target.product, lane=target.lane, build=target.build, generation=GENERATION)
        record = Mock()
        worker = Worker(record, lanes, Mock())

        def recover(*_args: object) -> steps.MoveResult:
            return release()

        with patch.object(lanes, "move", side_effect=recover):
            assert worker.ended_or_left_open(request, 1, first(), again=False)
        record.end.assert_not_called()
        assert record.leave_open.call_args.kwargs["needs_operator"]
        assert proxy.loaded_to(initial.web_address) == BACK_SOON
        assert old not in checked
        assert proxy.gate.verdict(initial.web_address, GENERATION).verdict is Verdict.COMMITTED
        proxy.host.data_sets.clear()
        bound = proxy.host.instances[old]
        interrupted = True

    if fallback == "interrupted":
        with pytest.raises(LaunchplaneKilled):
            release()
        assert proxy.loaded_to(initial.web_address) == BACK_SOON
        assert proxy.host.instances.keys() == {old}
        assert proxy.read().route_of(initial.web_address).public_host == original_host

    result = release(2 if interrupted else 1)
    assert result.outcome == Outcome.PUBLIC_CHECK_FAILED
    assert checked[-1] == old
    assert proxy.loaded_to(initial.web_address) == old
    assert proxy.read().route_of(initial.web_address).public_host == original_host
    assert proxy.host.instances.keys() == {old}


@dataclass
class OldServerRelease:
    lanes: Lanes
    proxy: PretendProxy
    earlier: str
    database: str
    settings: Product = TK

    def run(self, attempt: int = 1) -> steps.MoveResult:
        candidate = BUILD_B.model_copy(update={"lane": "production", "settings_revision": TK.settings_revision})
        return self.lanes.move_with_backup(
            candidate,
            GENERATION,
            attempt,
            first(attempt),
            backup=(11, Mock()),
            original=self.settings,
            original_instance=self.proxy.host.instances.get(self.earlier) or self.earlier_instance,
            writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
        )

    def __post_init__(self) -> None:
        self.earlier_instance = self.proxy.host.instances[self.earlier]

    @property
    def server_actions(self) -> list[str]:
        name = self.database.removeprefix("database-")
        told = (f"stop {self.database}", f"retire {self.database}", f"start {self.database}")
        done = [each.replace(" database database-", " database-") for each in self.proxy.host.actions]
        return [each.partition(" on ")[0] for each in done if each in told or each.startswith(f"database {name} ")]


# The live site's database server was made before servers had room for a large Odoo's open files.
@pytest.fixture
def old_server(monkeypatch: pytest.MonkeyPatch) -> OldServerRelease:
    lanes, proxy, earlier = serving(BUILD_A.model_copy(update={"lane": "production"}))
    mount_release_overlays(monkeypatch, proxy)
    [database] = proxy.host.data_sets[str(proxy.host.instances[earlier].data_set)].databases
    proxy.host.change_database(database.container, has_file_room=False)
    return OldServerRelease(lanes, proxy, earlier, database.container)


def test_a_release_replaces_a_database_server_without_room_for_its_open_files(old_server: OldServerRelease) -> None:
    assert old_server.run().outcome is Outcome.SWITCHED

    name = old_server.database
    assert old_server.server_actions == [f"stop {name}", f"retire {name}", name.replace("-", " ", 1)]


def test_a_release_cut_off_without_its_database_server_makes_it_at_the_next_try(
    old_server: OldServerRelease, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, record = old_server.proxy.host, old_server.proxy.host.record
    data_set = old_server.database.removeprefix("database-")

    def cut_off(action: str) -> None:
        record(action)
        if action == f"retire {old_server.database}":
            raise LaunchplaneKilled

    with monkeypatch.context() as patched:
        patched.setattr(host, "record", cut_off)
        with pytest.raises(LaunchplaneKilled):
            old_server.run()
    assert host.data_sets[data_set].databases == ()

    answer = old_server.run(2)

    assert answer.outcome is Outcome.SWITCHED
    assert answer.data_set == data_set


def test_a_release_that_fails_before_its_merge_starts_the_untouched_database_server(old_server: OldServerRelease) -> None:
    def fail_on_the_copy(container: str) -> None:
        if container != old_server.earlier:
            old_server.proxy.failing.add(container)

    old_server.proxy.while_checking = fail_on_the_copy

    assert old_server.run().container_receiving_visitors == old_server.earlier

    assert old_server.server_actions == [f"stop {old_server.database}", f"start {old_server.database}"]


def test_a_release_that_is_down_in_public_goes_back_on_the_new_database_server(
    old_server: OldServerRelease, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = old_server.proxy.why_web_address_fails

    def fail_the_new_version(address: str, container: str, port: int, path: str) -> PageFailure | None:
        down = PageFailure(PageState.DOWN, "The new version failed its public check.")
        return check(address, container, port, path) if container == old_server.earlier else down

    monkeypatch.setattr(old_server.proxy, "why_web_address_fails", fail_the_new_version)

    answer = old_server.run()

    assert (answer.outcome, answer.container_receiving_visitors) == (Outcome.PUBLIC_CHECK_FAILED, old_server.earlier)
    assert old_server.server_actions.count(f"retire {old_server.database}") == 1


@pytest.mark.parametrize("why", ["has room", "another image", "another size", "another address", "docker refuses"])
def test_a_release_starts_a_database_server_it_should_not_or_cannot_replace(old_server: OldServerRelease, why: str) -> None:
    host = old_server.proxy.host
    if why == "has room":
        host.change_database(old_server.database, has_file_room=True)
    if why == "another image":
        host.change_database(old_server.database, image="postgres:17")
    if why == "another size":
        host.change_database(old_server.database, limit=Limit(1000, 2048 * MIB))
    if why == "another address":
        old_server.settings = TK.model_copy(update={"database": Database(image="postgres:18-alpine", address="earlier-name")})
    if why == "docker refuses":
        host.databases_kept_by_docker.add(old_server.database)

    assert old_server.run().outcome is Outcome.SWITCHED

    assert old_server.server_actions == [f"stop {old_server.database}", f"start {old_server.database}"]


@pytest.mark.parametrize("phase", ["sealed", "merged"])
@pytest.mark.parametrize("would_pass", [False, True])
def test_an_abandoned_rollback_reopens_the_previous_version_without_starting_the_target_again(
    monkeypatch: pytest.MonkeyPatch, phase: str, would_pass: bool
) -> None:
    live = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, previous = serving(live)
    original = proxy.host.instances[previous]
    candidate = BUILD_B.model_copy(update={"lane": "production", "settings_revision": TK.settings_revision})
    mount_release_overlays(monkeypatch, proxy)
    address = web_address_of(live.product, live.lane)
    overlay_step = proxy.host.overlay_step

    def stop_before_merge(step: steps.OverlayStep) -> None:
        if step.operation == "merge":
            raise LaunchplaneKilled()
        overlay_step(step)

    def check_plain(candidate_name: str) -> None:
        if proxy.host.instances[candidate_name].data_set == original.data_set:
            proxy.failing.add(candidate_name)

    def release(witness: Witness) -> steps.MoveResult:
        return lanes.move_with_backup(
            candidate,
            GENERATION,
            witness.attempt,
            witness,
            backup=(11, Mock()),
            original=TK,
            original_instance=original,
            writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
            requested_rollback=True,
        )

    if phase == "sealed":
        monkeypatch.setattr(proxy.host, "overlay_step", stop_before_merge)
        with pytest.raises(LaunchplaneKilled):
            release(first())
        monkeypatch.setattr(proxy.host, "overlay_step", overlay_step)
    else:
        proxy.while_checking = check_plain
        with pytest.raises(NeedsOperator, match="The previous version couldn't run on today's data"):
            release(first())

    assert any(pair.overlay_state == phase for pair in proxy.host.data_sets.values())
    assert proxy.loaded_to(address) == BACK_SOON
    assert proxy.gate.abandon(address, GENERATION).verdict == Verdict.ABANDONED
    proxy.failing.clear()
    checked: list[str] = []

    def checked_again(container: str) -> None:
        checked.append(container)
        if container != previous and not would_pass:
            proxy.failing.add(container)

    proxy.while_checking = checked_again
    start = Mock(wraps=proxy.host.start_instance)
    monkeypatch.setattr(proxy.host, "start_instance", start)
    with pytest.raises(Cancelled):
        release(replace(first(2), cancel_asked=lambda: True))
    start.assert_not_called()
    assert checked == [previous]
    assert proxy.loaded_to(address) == previous


@pytest.mark.parametrize("found", ["stopped", "database runs", "unknown writer"])
def test_a_second_hotfix_can_reopen_after_both_builds_fail_unless_a_writer_is_unknown(
    monkeypatch: pytest.MonkeyPatch, found: str
) -> None:
    unknown_writer = found == "unknown writer"
    target = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(target)
    mount_release_overlays(monkeypatch, proxy)
    public_address = web_address_of(target.product, target.lane)
    original = proxy.host.instances[old]
    check = proxy.why_web_address_fails

    def failed_public(address: str, container: str, port: int, path: str) -> PageFailure | None:
        if container != old:
            proxy.failing.add(old)
            return PageFailure(PageState.DOWN, "The candidate failed its public check.")
        return check(address, container, port, path)

    monkeypatch.setattr(proxy, "why_web_address_fails", failed_public)
    candidate = BUILD_B.model_copy(update={"lane": "production", "settings_revision": TK.settings_revision})
    with pytest.raises(NeedsOperator, match="The previous version couldn't run on today's data"):
        lanes.move_with_backup(
            candidate,
            GENERATION,
            1,
            first(),
            backup=(11, Mock()),
            original=TK,
            original_instance=original,
            writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
            replacing_unhealthy=True,
        )
    assert proxy.gate.verdict(public_address, GENERATION).verdict is Verdict.COMMITTED
    assert proxy.loaded_to(public_address) == BACK_SOON

    monkeypatch.setattr(proxy, "why_web_address_fails", check)
    fresh = candidate.model_copy(update={"build": "fixture@sha256:" + "c" * 64})
    pair = proxy.host.data_sets[str(original.data_set)]
    [database] = pair.databases
    if found == "database runs":
        proxy.host.change_database(database.container, state=InstanceState.RUNNING)
    if unknown_writer:
        networks = tuple(each.model_copy(update={"is_quiet": False}) for each in pair.networks)
        proxy.host.data_sets[pair.data_set] = pair.model_copy(update={"networks": networks})
        proxy.host.networks.update(dict.fromkeys((each.name for each in networks), False))
    proxy.host.actions.clear()
    archive = Mock()
    copies = Mock()

    def retry() -> steps.MoveResult:
        return lanes.move_with_backup(
            fresh,
            LATER,
            2,
            Witness(generation=LATER, attempt=2),
            backup=(11, copies),
            original=TK,
            original_instance=original,
            writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
            replacing_unhealthy=True,
            closed_generation=GENERATION,
            check_host_backup=archive,
        )

    if unknown_writer:
        with pytest.raises(Stopped, match="production writers stopped"):
            retry()
        assert proxy.loaded_to(public_address) == BACK_SOON
        assert not proxy.host.actions
    else:
        result = retry()
        assert result.outcome is Outcome.SWITCHED
        assert result.build == fresh.build
        stopped, copied = (next(n for n, did in enumerate(proxy.host.actions) if did.startswith(verb)) for verb in ("stop", "clone"))
        assert found == "stopped" or (proxy.host.actions[stopped], stopped < copied) == (f"stop database {database.container}", True)
        assert result.container_receiving_visitors in proxy.host.lane_reads
        assert proxy.loaded_to(public_address) == result.container_receiving_visitors
        archive.assert_called()
        assert all(call.args[0].facts.data_set == original.data_set for call in copies.call_args_list)
        assert {call.args[0].switching for call in copies.call_args_list} == {False, True}


def test_only_the_instance_holding_the_data_stays_before_a_closed_site_is_copied() -> None:
    winner, earlier = lane_instance("winner", "b"), lane_instance("earlier", "a")
    jobs = background_service_of(earlier, None)
    lane = LaneReading("site", "production", LaneRoute(None, None), instances=(earlier, winner), background_services=(jobs,))

    assert updating.stale_sibling(lane, "winner") == steps.Retire(jobs.container)
    assert updating.stale_sibling(replace(lane, background_services=()), "winner") == steps.Retire("earlier")
    assert updating.stale_sibling(replace(lane, instances=(winner,), background_services=()), "winner") is None


def refuse_connections(host: PretendHost, _container: str) -> None:
    for pair in tuple(host.data_sets.values()):
        for database in pair.databases:
            host.change_database(database.container, accepts_connections=False)


def refuse_a_part_of_the_copy(monkeypatch: pytest.MonkeyPatch, host: PretendHost, how: str) -> None:
    parts = {"its copy is refused a network": "create_data_set_network", "its copy is refused a database server": "create_database"}
    if how in parts:
        monkeypatch.setattr(act.time, "sleep", Mock())
        monkeypatch.setattr(host, parts[how], Mock(side_effect=ContainerHostRefused("No room.")))


def report_order_fields(monkeypatch: pytest.MonkeyPatch, host: PretendHost, *, removed: bool) -> None:
    answers = iter(['["orders","Order",{"amount":"Amount"}]', '["orders","",{"id":""}]'])
    read = host.run_in

    def fields(container: str, command: list[str]) -> CommandResult:
        return CommandResult(0, next(answers)) if removed and "psql" in command else read(container, command)

    monkeypatch.setattr(host, "run_in", fields)


@pytest.mark.parametrize(
    "how",
    [
        "its update would erase saved values",
        "its copy is refused a network",
        "its copy is refused a database server",
        "its check fails after the merge",
        "its backup cannot be read",
        "it is cancelled after its backup could not be read",
        "the database refuses connections after the merge",
    ],
)
def test_a_failed_replacement_never_reopens_the_site_it_replaces(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    target = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(target)
    mount_release_overlays(monkeypatch, proxy)
    public_address = web_address_of(target.product, target.lane)
    replaced = proxy.host.instances[old]
    check = proxy.why_web_address_fails

    def failed_public(address: str, container: str, port: int, path: str) -> PageFailure | None:
        if container != old:
            proxy.failing.add(old)
            return PageFailure(PageState.DOWN, "The candidate failed its public check.")
        return check(address, container, port, path)

    monkeypatch.setattr(proxy, "why_web_address_fails", failed_public)
    candidate = BUILD_B.model_copy(update={"lane": "production", "settings_revision": TK.settings_revision})
    writes = ReleaseWriteCheck(lambda _: None, lambda _: None)
    with pytest.raises(NeedsOperator):
        lanes.move_with_backup(
            candidate,
            GENERATION,
            1,
            first(),
            backup=(11, Mock()),
            original=TK,
            original_instance=replaced,
            writes=writes,
            replacing_unhealthy=True,
        )
    monkeypatch.setattr(proxy, "why_web_address_fails", check)
    proxy.failing.clear()

    checks: list[str] = []

    after_the_merge: dict[str, Callable[[str], None]] = {
        "its check fails after the merge": proxy.failing.add,
        "the database refuses connections after the merge": partial(refuse_connections, proxy.host),
    }

    def fail_after_the_merge(container: str) -> None:
        checks.append(container)
        if len(checks) == 2 and how in after_the_merge:
            after_the_merge[how](container)

    def verify(_action: steps.VerifyReleaseBackup) -> None:
        if how == "it is cancelled after its backup could not be read":
            proxy.gate.abandon(public_address, LATER)
        if "backup" in how:
            raise HostBackupWaiting(BackupRefusal.UNREAD)

    proxy.while_checking = fail_after_the_merge
    losing_data = how == "its update would erase saved values"
    refuse_a_part_of_the_copy(monkeypatch, proxy.host, how)
    report_order_fields(monkeypatch, proxy.host, removed=losing_data)
    fix = candidate.model_copy(update={"build": "fixture@sha256:" + "c" * 64})

    def replace_it() -> steps.MoveResult:
        return lanes.move_with_backup(
            fix,
            LATER,
            2,
            Witness(generation=LATER, attempt=2),
            backup=(11, verify),
            original=TK,
            original_instance=replaced,
            writes=writes,
            closed_generation=GENERATION,
            source_stays_closed=True,
            replacing_unhealthy=True,
        )

    if how == "it is cancelled after its backup could not be read":
        with pytest.raises(Cancelled):
            replace_it()
    else:
        result = replace_it()
        assert result.outcome is (Outcome.CHECK_FAILED if "check" in how else Outcome.NOT_UPDATED)
        assert updating.STAYS_CLOSED in str(result.error)
        assert ("Amount" in str(result.error)) == losing_data
    assert proxy.loaded_to(public_address) == BACK_SOON
    assert proxy.host.instances[old].state is InstanceState.STOPPED
    assert [part.generation for part in proxy.host.instances.values()] == [replaced.generation]
    assert not any(part.state is InstanceState.RUNNING for part in proxy.host.background_services.values())
    assert all(pair.writers_stopped for pair in proxy.host.data_sets.values())


@pytest.mark.parametrize("original_events", [False, True], ids=["legacy-threaded", "worker-mode"])
def test_a_production_candidate_with_a_failed_websocket_check_reopens_the_original(
    monkeypatch: pytest.MonkeyPatch, original_events: bool
) -> None:
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, TK)
    production = BUILD_A.model_copy(update={"lane": "production"})
    original = lanes.move(production, EARLIER, 1)
    old = original.container_receiving_visitors
    assert old
    proxy.host.instances[old] = proxy.host.instances[old].model_copy(
        update={"settings_revision": TK.settings_revision, "events": original_events}
    )
    if not original_events:
        proxy.events_for.discard(old)
        proxy.route(original.web_address, old)
    sized = TK.with_lane_size({"sizing": {"cpu_millis": 2000, "memory_mib": 4096}})

    def chosen(_name: str) -> Product:
        return sized

    lanes.read_product = chosen
    candidate = production.model_copy(update={"build": BUILD_B.build, "settings_revision": sized.settings_revision})

    check_websocket = proxy.check_websocket

    def fail_candidate_websocket(container: str, port: int) -> None:
        if container == old:
            assert original_events
            check_websocket(container, port)
            return
        assert f"check {container}/web/login" in proxy.host.actions
        raise CheckFailed("The candidate did not answer /websocket/health.")

    monkeypatch.setattr(proxy, "check_websocket", fail_candidate_websocket)
    result = lanes.move_with_backup(candidate, GENERATION, 1, first(), backup=(11, lambda _: None), original=TK)
    assert result.outcome == Outcome.CHECK_FAILED and "/websocket/health" in (result.error or "")
    assert proxy.loaded_to(original.web_address) == old
    restored = proxy.loaded[original.web_address]
    assert isinstance(restored, LoadedRoute) and restored.events == original_events
    assert proxy.gate.verdict(original.web_address, GENERATION).verdict is not Verdict.COMMITTED


def test_a_switch_is_recorded_even_if_the_host_never_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, _ = serving()
    sent: list[str] = []

    def write_position(_database: str) -> str:
        return "0/1000"

    monkeypatch.setattr(proxy.host, "database_write_position", write_position)
    writes = ReleaseWriteCheck(sent.append, lambda _: None)
    action = steps.Switch(WEB_ADDRESS, "candidate", GENERATION, 1, write_database="database")

    def lose_reply(*_args: object, **_kwargs: object) -> steps.Event:
        assert sent == ["0/1000"]
        raise ContainerHostError("The connection dropped during the switch.")

    monkeypatch.setattr(lanes, "take_behind_back_soon", lose_reply)
    refused = lanes.switch_with_write_position(action, first(), writes, forward=lambda: "Releases are paused.")
    assert isinstance(refused, steps.GiveUp) and not sent
    blocked = ReleaseWriteCheck(lambda _: "The Client rejected this build.", lambda _: None)
    assert isinstance(lanes.switch_with_write_position(action, first(), blocked), steps.GiveUp)
    with pytest.raises(ContainerHostError, match="connection dropped"):
        lanes.switch_with_write_position(action, first(), writes)


def restored_lane(monkeypatch: pytest.MonkeyPatch, lane: str = "testing") -> tuple[Lanes, PretendProxy, str]:
    source = "refresh-1" if lane == "testing" else "preview-1"
    lanes, proxy, old = serving(BUILD_A.model_copy(update={"lane": lane}), source)
    host = ContainerHost(Mock(), "scratch")
    facts = BackupFacts(
        product=BUILD_A.product,
        lane="production",
        data_set="original",
        generation=EARLIER,
        build=BUILD_A.build,
        settings_revision="fixture",
        files=True,
    )
    receipt = snapshot_record(Snapshot("original", "123", datetime.now(UTC), facts))
    monkeypatch.setattr(host, "volumes_match", Mock(return_value=True))

    def inspect(pair: DataSet) -> DataSet:
        found = proxy.host.data_sets[pair.data_set]
        if not found.copy_of or not found.storage_ready:
            return found
        observed = FolderRead("", "plain", receipt if found.copy_of == source else "")
        return host.read_folder_data(found, {}, observed)

    monkeypatch.setattr(proxy.host, "inspect_data", inspect)
    return lanes, proxy, old


@pytest.mark.parametrize(
    ("product", "updated"),
    [
        ("launchplane", ("external_ids", "launchplane")),
        ("another-site", ("document_knowledge", "external_ids", "launchplane")),
    ],
)
def test_launchplane_skips_only_the_addon_that_its_own_access_rules_break(product: str, updated: tuple[str, ...]) -> None:
    target = LaneBuild(product=product, lane="production", build="fixture")
    move = Mock(target=target, requested_rollback=True)
    move.done = (steps.ReadOdooUpdate(target, "database", ("document_knowledge", "external_ids", "launchplane"), "copy"),)

    assert updating.update_scope(move, "database") == updated


@pytest.mark.parametrize("lane", ["testing", "preview-1"])
def test_an_update_cannot_open_data_restored_from_production_when_the_scrub_check_fails(
    monkeypatch: pytest.MonkeyPatch,
    lane: str,
) -> None:
    lanes, proxy, old = restored_lane(monkeypatch, lane)
    run_once = proxy.host.run_once
    assert TK.odoo is not None
    expected_check = TK.odoo.check_testing_data({})

    def check(update: Update, by: Witness) -> CommandResult:
        if update.command == expected_check:
            return CommandResult(exit_code=1, output="A live credential was found.")
        return run_once(update, by)

    monkeypatch.setattr(proxy.host, "run_once", check)
    result = lanes.move(BUILD_B.model_copy(update={"lane": lane}), GENERATION, 1, first())
    assert result.outcome == Outcome.NOT_UPDATED
    assert result.error and "A live credential was found." in result.error
    assert proxy.loaded_to(web_address_of(BUILD_B.product, lane)) == old


def selected_testing_service() -> Product:
    assert TK.odoo is not None
    testing = Policy.model_validate(
        {
            "services": {
                "store": {
                    "destination": {"hostname": "sandbox.example"},
                    "parts": ["website"],
                    "check_model": "test.store",
                    "check_method": "action_check_store",
                    "account": {"development_store": True},
                    "credentials": {"store.api_key": "test-store"},
                }
            }
        }
    )
    described = TK.model_copy(update={"odoo": TK.odoo.model_copy(update={"testing": testing})})
    return described.with_testing_settings({"store": True})


@pytest.mark.parametrize("legacy", [False, True])
def test_the_preview_source_runs_its_checks_without_testing_credentials_or_routes(legacy: bool) -> None:
    selected = selected_testing_service()
    assert selected.odoo is not None
    move = Mock(spec=Move)
    move.product = selected
    move.target = BUILD_B
    move.generation = GENERATION
    move.fresh = FreshNames("replacement", "copy")
    use = DataSetUse("copy", "quiet-copy", "copied-db", "copied-files")
    move.done = (steps.ReadOdooUpdate(move.target, use.database_container, ("tk_website",)),)
    snapshot = Mock(facts=Mock(lane=LEGACY_SOURCE if legacy else "production", build=BUILD_A.build))
    clean = refreshing.steps_on_copy(move, snapshot, use, selected.odoo)
    configured = selected.odoo.prepare_testing(move.target, "replacement", use, GENERATION, selected.testing_settings, restored=True)
    assert all(isinstance(update, Update) and not update.setting_secrets and not update.testing_endpoints for update in clean)
    assert all(isinstance(update, Update) and (refreshing.PRIVATE_IMPORT in update.command) == legacy for update in clean)
    assert any(update.setting_secrets for update in configured)
    assert any(update.testing_endpoints for update in configured)


@pytest.mark.parametrize("addons", [("tk_website",), ()])
def test_the_build_that_wrote_copied_data_removes_its_keys_before_a_new_build_updates_and_cleans_it(addons: tuple[str, ...]) -> None:
    assert TK.odoo is not None
    testing = Policy.model_validate(
        {"retired_columns": {"res_partner": ["old_note"]}, "anonymize": {"res.partner": {"comment": ""}}}
    )
    odoo = TK.odoo.model_copy(update={"testing": testing})
    move = Mock(spec=Move, product=TK, target=BUILD_B, generation=GENERATION, fresh=FreshNames("replacement", "copy"))
    use = DataSetUse("copy", "quiet-copy", "copied-db", "copied-files")
    move.done = (steps.ReadOdooUpdate(BUILD_B, use.database_container, addons),)

    def cleaning(wrote: str) -> list[tuple[tuple[str, ...], str]]:
        found = refreshing.steps_on_copy(move, Mock(facts=Mock(lane="production", build=wrote)), use, odoo)
        final = odoo.prepare_testing(BUILD_B, "replacement-preview-source", use, GENERATION, {}, restored=True)
        return [(step.command, step.target.build) for step in found if isinstance(step, Update) and step not in final]

    check = odoo.check_data([])
    keys_only = odoo.without_declarations().scrub
    assert keys_only != odoo.scrub
    update = [(odoo.update_command(addons), BUILD_B.build)] if addons else []
    assert cleaning(BUILD_A.build) == [(keys_only, BUILD_A.build), (check, BUILD_A.build), *update, (odoo.scrub, BUILD_B.build)]
    assert cleaning(BUILD_B.build) == [(odoo.scrub, BUILD_B.build), (check, BUILD_B.build)]


@pytest.mark.parametrize("private", [True, False])
def test_a_private_copy_stops_where_a_refresh_would_switch(monkeypatch: pytest.MonkeyPatch, private: bool) -> None:
    move = Mock(done=())
    move.gate.verdict = Verdict.NONE
    move.answer.return_value = "checked"
    monkeypatch.setattr(refreshing.plan, "in_service", Mock(return_value=None))
    monkeypatch.setattr(refreshing, "replace", Mock(return_value=move))
    refused, switch = steps.Stop("The home page failed."), steps.Switch(WEB_ADDRESS, "candidate", GENERATION, 1)
    for reached in (refused, switch):
        monkeypatch.setattr(refreshing.plan, "switch_or_check", Mock(return_value=reached))
        decision = refreshing.decide(move, None, Mock(), private=private)
        assert decision == (refreshing.plan.Done("checked") if private and reached is switch else reached)


def test_a_private_copy_is_never_saved_for_previews(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = Mock()
    move = Mock(product=TK, target=BUILD_B, generation=GENERATION)
    move.fresh = FreshNames("replacement", "copy")
    move.done = (steps.RestoreDataSet(snapshot, BUILD_B.product, BUILD_B.lane, "copy", GENERATION, scrub_odoo_files=True),)
    move.lane.data_set.return_value = Mock(storage_ready=True, testing_copy=True, files=("files",))
    saving, checking = steps.Stop("saving it for previews"), steps.Stop("checking the copy")
    monkeypatch.setattr(refreshing, "checked_preview_source", Mock(return_value=saving))
    monkeypatch.setattr(refreshing.plan, "prepared", Mock(return_value=checking))
    assert refreshing.prepare_copy(move, snapshot, private=False) == saving
    assert refreshing.prepare_copy(move, snapshot, private=True) == checking


def test_a_failed_import_reports_the_step_and_exit_without_disclosing_private_output() -> None:
    private_value = "Someone's private invoice and address"
    child = (
        sys.executable,
        "-c",
        (
            "import sys; print(sys.argv[1]); print('x' * 4096 + 'AttributeError: ' + sys.argv[1]); "
            "print('ValueError: ' + sys.argv[1], file=sys.stderr); sys.exit(23)"
        ),
        private_value,
    )

    result = subprocess.run(  # noqa: S603
        refreshing.private_import_command("update", child), capture_output=True, text=True, check=False
    )

    assert result.returncode == 23
    assert result.stdout.splitlines() == ["The isolated import step failed (update).", "Observed exception types: ValueError"]
    assert not result.stderr


def test_import_reports_the_innermost_addon_frame_and_ignores_frames_in_the_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    addon = tmp_path / "fixture_addon"
    addon.mkdir()
    (addon / "__manifest__.py").write_text("{}")
    planted = addon / "planted.py"
    planted.write_text("pass\n")
    private = f'private row value\nTraceback (most recent call last):\n  File "{planted}", line 1, in planted'
    (addon / "inner.py").write_text(f"raise ValueError({private!r})\n")
    entry = addon / "entry.py"
    entry.write_text("import inner\n")
    monkeypatch.setenv("ODOO_ADDONS_PATH", str(tmp_path))

    result = subprocess.run(  # noqa: S603
        refreshing.private_import_command("update", (sys.executable, str(entry))), capture_output=True, text=True, check=False
    )

    assert result.returncode == 1
    assert result.stdout.splitlines() == [
        "The isolated import step failed (update).",
        "Observed exception types: ValueError",
        "First traceback: addon fixture_addon, file fixture_addon/inner.py, line 1.",
    ]
    assert not result.stderr


@pytest.mark.parametrize("path, number", [("missing.py", 1), ("outside_link.py", 1), ("real.py", 891234567)])
def test_an_addon_location_requires_a_real_line_in_an_addon_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, number: int
) -> None:
    addons = tmp_path / "addons"
    addon = addons / "fixture_addon"
    addon.mkdir(parents=True)
    (addon / "__manifest__.py").write_text("{}")
    (addon / "real.py").write_text("pass\n")
    outside = tmp_path / "outside.py"
    outside.write_text("pass\n")
    (addon / "outside_link.py").symlink_to(outside)
    monkeypatch.setenv("ODOO_ADDONS_PATH", str(addons))
    traceback = f'Traceback (most recent call last):\n  File "{addon / path}", line {number}, in update\nValueError: private'
    child = (sys.executable, "-c", f"print({traceback!r}); raise SystemExit(1)")

    result = subprocess.run(  # noqa: S603
        refreshing.private_import_command("update", child), capture_output=True, text=True, check=False
    )

    assert result.stdout.splitlines() == ["The isolated import step failed (update).", "Observed exception types: ValueError"]
    assert not result.stderr


def test_a_same_build_move_cannot_report_a_disabled_service_as_applied() -> None:
    lanes, proxy, old = serving()
    enabled = selected_testing_service()
    proxy.host.instances[old] = proxy.host.instances[old].model_copy(update={"settings_revision": enabled.settings_revision})
    disabled = enabled.with_testing_settings({"store": False})

    def read_product(_name: str) -> Product:
        return disabled

    lanes.read_product = read_product
    with pytest.raises(Stopped, match="Refresh testing"):
        lanes.move(BUILD_A, GENERATION, 1, first())
    assert proxy.loaded_to(WEB_ADDRESS) == old


def settings_deploy_lane(monkeypatch: pytest.MonkeyPatch, lane: str = "testing") -> tuple[Lanes, PretendProxy, str, str]:
    lanes, proxy, old = restored_lane(monkeypatch, lane)
    mount_release_overlays(monkeypatch, proxy)
    inspect = proxy.host.inspect_data

    def inspect_overlay(pair: DataSet) -> DataSet:
        found = inspect(pair)
        state = proxy.host.data_sets[pair.data_set].overlay_state
        return found.model_copy(update={"overlay_state": state})

    monkeypatch.setattr(proxy.host, "inspect_data", inspect_overlay)
    source = proxy.host.instances[old].data_set
    assert source is not None
    proxy.host.data_sets[source] = proxy.host.data_sets[source].model_copy(update={"testing_copy": True})
    return lanes, proxy, old, source


def test_a_same_build_settings_deploy_leaves_the_lane_open_when_its_original_attachment_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes, proxy, old, _source = settings_deploy_lane(monkeypatch)
    selected = selected_testing_service()
    original = selected.model_copy(update={"testing_settings": {}})
    proxy.host.instances[old] = proxy.host.instances[old].model_copy(update={"settings_revision": original.settings_revision})
    monkeypatch.setattr(lanes, "read_product", Mock(return_value=selected))
    source_check = Mock(return_value=CommandResult(1, "The required attachment file could not be read."))
    monkeypatch.setattr(proxy.host, "run_in", source_check)

    answer = lanes.move_with_backup(BUILD_A, GENERATION, 1, first(), original=original, testing_settings_change=True)

    source_check.assert_called_once()
    assert answer.outcome == Outcome.CHECK_FAILED and answer.container_receiving_visitors == old
    assert proxy.loaded_to(WEB_ADDRESS) == old
    assert not proxy.host.actions


def test_asking_for_the_same_build_gives_a_preview_the_sign_in_it_lacks(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, old, source = settings_deploy_lane(monkeypatch, "preview-1")
    assert TK.odoo is not None
    urls = {"auth_endpoint": "https://id.example.test/authorize/", "validation_endpoint": "https://id.example.test/userinfo/"}
    policy = Policy.model_validate(
        {
            "endpoints": [{"hostname": "id.example.test", "address": "192.0.2.40"}],
            "sign_in_providers": {"fixture.staff": urls | {"client_id": "testing-app", "preview_client_id": "preview-app"}},
        }
    )
    original = TK.model_copy(update={"odoo": TK.odoo.model_copy(update={"testing": policy})})
    selected = original.with_lane_settings("preview-1", {"sign_in_provider": "fixture.staff"})
    monkeypatch.setattr(lanes, "read_product", Mock(return_value=selected))
    ran: list[Update] = []
    run_once = proxy.host.run_once

    def running(update: Update, by: Witness) -> CommandResult:
        ran.append(update)
        return run_once(update, by)

    monkeypatch.setattr(proxy.host, "run_once", running)
    target = BUILD_A.model_copy(update={"lane": "preview-1"})

    answer = lanes.move_with_backup(target, GENERATION, 1, first(), original=original, testing_settings_change=True)

    assert answer.error is None
    assert "preview-app" in "".join(part for update in ran for part in update.command)
    assert all(update.on_data.data_set != source for update in ran)
    assert answer.outcome == Outcome.SWITCHED
    assert proxy.loaded_to(web_address_of(target.product, target.lane)) != old


def test_a_repeated_deploy_with_testing_services_does_not_check_the_source_for_a_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, _old, _source = settings_deploy_lane(monkeypatch)
    selected = selected_testing_service()
    original = selected.model_copy(update={"testing_settings": {}})
    monkeypatch.setattr(lanes, "read_product", Mock(return_value=selected))
    deployed = lanes.move_with_backup(BUILD_A, GENERATION, 1, first(), original=original, testing_settings_change=True)
    assert deployed.outcome == Outcome.SWITCHED

    source_check = Mock(return_value=CommandResult(1, "The required attachment file could not be read."))
    monkeypatch.setattr(proxy.host, "run_in", source_check)
    answer = lanes.move(BUILD_A, LATER, 1, Witness(generation=LATER, attempt=1))

    assert answer.outcome == Outcome.UNCHANGED
    assert answer.container_receiving_visitors == deployed.container_receiving_visitors
    source_check.assert_not_called()


@pytest.mark.parametrize("account_matches", [True, False])
def test_a_same_build_settings_deploy_checks_a_private_copy_and_can_be_reversed(
    monkeypatch: pytest.MonkeyPatch, account_matches: bool
) -> None:
    lanes, proxy, old, source = settings_deploy_lane(monkeypatch)
    selected = selected_testing_service()
    original = selected.model_copy(update={"testing_settings": {}})
    run_once = proxy.host.run_once

    def check(update: Update, by: Witness) -> CommandResult:
        assert update.on_data.data_set != source
        assert not update.container.endswith(updating.MODULE_UPDATE_SUFFIX)
        if update.testing_endpoints and not account_matches:
            return CommandResult(exit_code=1, output="Wrong test account")
        return run_once(update, by)

    monkeypatch.setattr(proxy.host, "run_once", check)
    monkeypatch.setattr(lanes, "read_product", Mock(return_value=selected))
    result = lanes.move_with_backup(BUILD_A, GENERATION, 1, first(), original=original, testing_settings_change=True)
    if not account_matches:
        assert result.outcome == Outcome.NOT_UPDATED
        assert proxy.loaded_to(WEB_ADDRESS) == old
        return
    assert result.outcome == Outcome.SWITCHED
    assert proxy.loaded_to(WEB_ADDRESS) != old
    monkeypatch.setattr(proxy.host, "run_once", run_once)
    monkeypatch.setattr(lanes, "read_product", Mock(return_value=original))
    undo = lanes.move_with_backup(
        BUILD_A, LATER, 1, Witness(generation=LATER, attempt=1), original=selected, testing_settings_change=True
    )
    assert undo.outcome == Outcome.SWITCHED
    receiving = proxy.loaded_to(WEB_ADDRESS)
    assert proxy.host.instances[receiving].settings_revision == original.settings_revision


@pytest.mark.parametrize("interruption", ["seal", "merge"])
def test_a_settings_deploy_rechecks_the_merged_copy_after_an_interruption(
    monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    lanes, proxy, old, _source = settings_deploy_lane(monkeypatch)
    selected = selected_testing_service()
    original = selected.model_copy(update={"testing_settings": {}})
    monkeypatch.setattr(lanes, "read_product", Mock(return_value=selected))
    overlay = proxy.host.overlay_step

    def interrupted(step: steps.OverlayStep) -> None:
        overlay(step)
        if step.operation == interruption:
            raise LaunchplaneKilled("Worker stopped after storage changed.")

    monkeypatch.setattr(proxy.host, "overlay_step", interrupted)
    with pytest.raises(LaunchplaneKilled):
        lanes.move_with_backup(BUILD_A, GENERATION, 1, first(), original=original, testing_settings_change=True)
    assert proxy.loaded_to(WEB_ADDRESS) == BACK_SOON
    monkeypatch.setattr(proxy.host, "overlay_step", overlay)
    result = lanes.move_with_backup(BUILD_A, GENERATION, 2, first(2), original=original, testing_settings_change=True)
    assert result.outcome == Outcome.SWITCHED
    assert proxy.loaded_to(WEB_ADDRESS) != old


def test_a_settings_deploy_refuses_unchecked_testing_data(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, old = serving()
    selected = selected_testing_service()
    monkeypatch.setattr(lanes, "read_product", Mock(return_value=selected))
    with pytest.raises(Stopped, match="checked copy"):
        lanes.move_with_backup(BUILD_A, GENERATION, 1, first(), original=TK, testing_settings_change=True)
    assert proxy.loaded_to(WEB_ADDRESS) == old


def test_a_plain_move_does_not_start_an_instance_with_unchecked_services() -> None:
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, selected_testing_service())
    with pytest.raises(Stopped, match="Refresh testing"):
        lanes.move(BUILD_A, GENERATION, 1, first())
    assert not proxy.host.instances


@pytest.mark.parametrize("account_matches", [False, True])
def test_a_rebuilt_testing_lane_opens_only_when_its_service_check_passes(
    monkeypatch: pytest.MonkeyPatch, account_matches: bool
) -> None:
    lanes, proxy, old = restored_lane(monkeypatch)
    selected = selected_testing_service()
    run_once = proxy.host.run_once
    saw_account_check: list[str] = []

    def read_product(_name: str) -> Product:
        return selected

    def check(update: Update, by: Witness) -> CommandResult:
        if update.testing_endpoints:
            assert proxy.loaded_to(WEB_ADDRESS) != update.container
            assert not update.setting_secrets
            saw_account_check.extend(endpoint.hostname for endpoint in update.testing_endpoints)
            if not account_matches:
                return CommandResult(exit_code=1, output="The store answered for the wrong test account.")
        return run_once(update, by)

    monkeypatch.setattr(proxy.host, "run_once", check)
    lanes.read_product = read_product
    result = lanes.move(BUILD_B, GENERATION, 1, first())
    assert saw_account_check == ["sandbox.example"], result.error
    if account_matches:
        assert result.outcome == Outcome.SWITCHED
        assert proxy.loaded_to(WEB_ADDRESS) != old
    else:
        assert result.outcome == Outcome.NOT_UPDATED
        assert proxy.loaded_to(WEB_ADDRESS) == old


def test_an_unavailable_clone_interpreter_refuses_the_release_while_the_original_still_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes, proxy, old = serving()
    client = Mock()

    def make(_image: str, command: list[str], **_options: object) -> Mock:
        helper = Mock()
        if command[0] == "python3":
            helper.start.side_effect = APIError("python3 executable missing")
        helper.wait.return_value = {"StatusCode": 0}
        helper.logs.return_value = b""
        return helper

    client.containers.create.side_effect = make
    client.api.volumes.return_value = {"Volumes": []}
    monkeypatch.setenv("LAUNCHPLANE_STORAGE_DATASET", "/srv/launchplane/data")
    host = ContainerHost(as_docker_client(client), "scratch")
    monkeypatch.setattr(proxy.host, "inspect_data", host.inspect_data)
    with pytest.raises(Stopped, match="python3 executable missing"):
        lanes.move(BUILD_B, GENERATION, 1, first())
    assert proxy.loaded_to(WEB_ADDRESS) == old and not proxy.host.actions


@pytest.mark.parametrize("consumer", [steps.StartDatabase, steps.Update, steps.StartInstance, steps.Switch])
def test_a_lost_storage_read_after_database_creation_does_not_repeat_the_update(
    consumer: type, monkeypatch: pytest.MonkeyPatch
) -> None:
    lanes, proxy, _ = serving()
    choose = updating.candidate_step
    inspect = proxy.host.inspect_data
    chosen: list[steps.Action | Stop] = []
    lost_reads: list[str] = []

    if consumer is steps.StartDatabase:
        create = proxy.host.create_database

        def stopped_server(product: str, lane: str, data_set: str, network: str, volume: str, image: str) -> None:
            create(product, lane, data_set, network, volume, image)
            [server] = proxy.host.data_sets[data_set].databases
            proxy.host.stop_database(server.container)

        monkeypatch.setattr(proxy.host, "create_database", stopped_server)

    def at_consumer(move: Move, copy: DataSet) -> steps.Action | Stop:
        step = choose(move, copy)
        chosen.append(step)
        return step

    def lose_once(copy: DataSet) -> DataSet:
        if chosen and isinstance(chosen[-1], consumer) and not lost_reads:
            lost_reads.append(copy.data_set)
            return copy.model_copy(update={"storage_error": "lost clone inventory"})
        return inspect(copy)

    monkeypatch.setattr(updating, "candidate_step", at_consumer)
    monkeypatch.setattr(proxy.host, "inspect_data", lose_once)
    result = lanes.move(BUILD_B, GENERATION, 1, first(wait_for_read=lambda: None))
    assert lost_reads and result.outcome == Outcome.SWITCHED
    assert len(updates(proxy)) == 1


def updater_of(proxy: PretendProxy, old: str) -> str:
    [updater] = [each for each in proxy.host.instances if each != old]
    return updater


def updates(proxy: PretendProxy) -> list[str]:
    return [each for each in proxy.host.actions if each.startswith("update ")]


def started(proxy: PretendProxy, old: str) -> list[str]:
    return [each for each in proxy.host.actions if each.startswith("start ") and each.split()[1] not in (old, "database")]


def copied(proxy: PretendProxy) -> list[str]:
    copy = copy_on(proxy)
    made = [f"volume {copy.data_set}", f"files {copy.data_set}"]
    return [*made, f"clone data-1 to {copy.data_set}"]


def test_a_release_to_another_build_updates_once_on_a_copy_made_in_its_own_freeze_and_switches_once() -> None:
    lanes, proxy, old = serving()
    result = lanes.move(BUILD_B, GENERATION, 1, first())
    copy, new = copy_on(proxy), proxy.loaded_to(WEB_ADDRESS)
    made, copies = copied(proxy)[:2], copied(proxy)[2:]
    server = f"database-{copy.data_set}"
    assert proxy.host.actions == [
        *made,
        *frozen(old),
        *copies,
        f"network {copy.data_set}",
        f"database {copy.data_set} on network-{copy.data_set} and {copy.volumes[0]} from postgres:18-alpine",
        f"await {server}",
        *updates(proxy),
        f"start {new}",
        f"check {new}/web/login",
        f"check {new}/websocket/health",
        f"route {new}",
        f"retire {old}",
    ]
    [update] = updates(proxy)
    assert update.endswith(f"-update with {UPDATE}") and new not in update
    assert (result.outcome, result.container_receiving_visitors, result.data_set) == (Outcome.SWITCHED, new, copy.data_set)
    assert proxy.gate.verdict(WEB_ADDRESS, GENERATION) == GateAnswer(Verdict.COMMITTED, new)
    kept = proxy.host.data_sets["data-1"]
    assert (kept.databases[0].state, kept.volumes, kept.files) == (STOPPED, (SOURCE[0],), (SOURCE[1],))
    assert [each.condition for each in lanes.read_status().lanes] == [Condition.GOOD]


def test_the_next_build_catches_up_an_installed_shared_addon_even_if_the_serving_build_skipped_it() -> None:
    lanes, proxy, _old = serving()
    proxy.host.odoo_update_modules = ("fixture_website", "fixture_dependency", "fixture_shared")

    result = lanes.move(BUILD_B, GENERATION, 1, first())

    [command] = updates(proxy)
    assert result.outcome is Outcome.SWITCHED
    assert command.endswith("with " + " ".join(Odoo.update_command(proxy.host.odoo_update_modules)))


def test_a_new_testing_build_with_no_installed_local_addons_reuses_its_data() -> None:
    lanes, proxy, old = serving()
    previous = proxy.host.instances[old].data_set
    proxy.host.odoo_update_modules = ()

    result = lanes.move(BUILD_B, GENERATION, 1, first())

    assert result.outcome is Outcome.SWITCHED and result.data_set == previous
    assert not updates(proxy) and not any(action.startswith("clone ") for action in proxy.host.actions)


def test_a_build_missing_an_installed_addon_leaves_the_serving_lane_open(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, old = serving()

    def missing(_action: steps.ReadOdooUpdate) -> steps.ReadOdooUpdate:
        raise ContainerHostRefused("The requested build is missing installed addons: fixture_shared.")

    monkeypatch.setattr(proxy.host, "read_odoo_update", missing)
    with pytest.raises(ContainerHostRefused, match="fixture_shared"):
        lanes.move(BUILD_B, GENERATION, 1, first())

    assert proxy.loaded_to(WEB_ADDRESS) == old
    assert not any(action.startswith("clone ") for action in proxy.host.actions)


def test_an_unreadable_serving_attachment_refuses_the_update_before_pausing_testing(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, old = serving()
    assert TK.odoo is not None
    checked = Mock(return_value=CommandResult(1, "The required attachment file could not be read."))
    monkeypatch.setattr(proxy.host, "run_in", checked)

    answer = lanes.move(BUILD_B, GENERATION, 1, first())

    checked.assert_called_once_with(old, list(TK.odoo.check_data([])))
    assert (answer.outcome, answer.container_receiving_visitors) == (Outcome.CHECK_FAILED, old)
    assert answer.error == "The required attachment file could not be read."
    assert proxy.loaded_to(WEB_ADDRESS) == old
    assert not proxy.host.actions


def test_changed_settings_do_not_run_their_check_in_the_serving_build(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, _old = serving()
    assert TK.odoo is not None
    changed = TK.model_copy(update={"odoo": TK.odoo.model_copy(update={"addons_path": [*TK.odoo.addons_path, "/opt/new"]})})
    monkeypatch.setattr(lanes, "read_product", Mock(return_value=changed))
    source_check = Mock(return_value=CommandResult(1, "Only the new build has this addon folder."))
    monkeypatch.setattr(proxy.host, "run_in", source_check)

    assert lanes.move(BUILD_B, GENERATION, 1, first()).outcome is Outcome.SWITCHED
    source_check.assert_not_called()


def test_an_addon_update_on_a_stopped_serving_web_part_still_refuses_without_running_its_attachment_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes, proxy, old = serving()
    proxy.host.stop_part(old)
    source_check = Mock()
    monkeypatch.setattr(proxy.host, "run_in", source_check)

    with pytest.raises(Stopped, match="is stopped"):
        lanes.move(BUILD_B, GENERATION, 1, first())

    source_check.assert_not_called()


def test_while_the_update_is_pending_the_candidate_s_web_has_never_started_and_one_start_follows_its_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes, proxy, old = serving()
    before: list[list[str]] = []
    run_once = proxy.host.run_once

    def note_what_started_and_update(update: Update, by: Witness) -> CommandResult:
        before.append(started(proxy, old))
        return run_once(update, by)

    monkeypatch.setattr(proxy.host, "run_once", note_what_started_and_update)
    result = lanes.move(BUILD_B, GENERATION, 1, first())
    new = proxy.loaded_to(WEB_ADDRESS)
    assert (before, started(proxy, old), result.outcome) == ([[]], [f"start {new}"], Outcome.SWITCHED)
    after_the_update = proxy.host.actions[proxy.host.actions.index(updates(proxy)[0]) + 1 :]
    assert after_the_update[:4] == [f"start {new}", f"check {new}/web/login", f"check {new}/websocket/health", f"route {new}"]


@pytest.mark.parametrize("restarts", [1, 3])
def test_a_candidate_docker_started_again_after_its_first_process_ended_fails_its_check_and_the_original_comes_back(
    restarts: int,
) -> None:
    lanes, proxy, old = serving()

    def crash_and_start_again(container: str) -> None:
        if container != old:
            proxy.host.restarted[container] = restarts

    proxy.while_checking = crash_and_start_again
    outcome, error = given_up(lanes, proxy, old)
    assert outcome is Outcome.CHECK_FAILED
    assert f"its first process ended and Docker has started it again {restarts} time(s) since it was started" in error
    assert [each for each in proxy.host.actions if each.startswith("route ")] == [f"route {old}"]


@pytest.mark.parametrize("says", [None, "prod", "preview"])
def test_a_candidate_that_does_not_say_its_own_lane_is_refused_and_an_original_that_says_none_reopens(says: str | None) -> None:
    lanes, proxy, old = serving()
    with patch.object(proxy.host, "site_lane_said_by", return_value=says) as read:
        outcome, _ = given_up(lanes, proxy, old)
    assert outcome is Outcome.CHECK_FAILED
    assert read.called
    assert all(each.args[0] != old for each in read.call_args_list)


def test_the_original_docker_started_again_once_still_comes_back_and_serves_after_an_update_that_failed() -> None:
    lanes, proxy, old = serving()
    proxy.host.updates_that_fail = {BUILD_B.build}
    proxy.host.restarted[old] = 1
    outcome, _ = given_up(lanes, proxy, old)
    assert (outcome, proxy.loaded_to(WEB_ADDRESS), proxy.host.is_in(old, InstanceState.RUNNING)) == (Outcome.NOT_UPDATED, old, True)
    assert [each.condition for each in lanes.read_status().lanes] == [Condition.GOOD]


def test_the_instance_of_a_first_move_docker_started_again_once_is_checked_and_switched_to_as_on_any_move() -> None:
    proxy = PretendProxy(PretendHost())

    def crash_and_start_again(container: str) -> None:
        proxy.host.restarted[container] = 1

    proxy.while_checking = crash_and_start_again
    result = lanes_on(proxy, TK).move(BUILD_A, GENERATION, 1, first())
    assert (result.outcome, result.container_receiving_visitors) == (Outcome.SWITCHED, proxy.loaded_to(WEB_ADDRESS))


def test_what_ran_the_update_is_gone_before_the_candidate_starts_and_held_a_login_of_its_own_on_the_copy() -> None:
    lanes, proxy, _ = serving()
    result = lanes.move(BUILD_B, GENERATION, 1, first())
    new = proxy.loaded_to(WEB_ADDRESS)
    assert (list(proxy.host.instances), result.container_receiving_visitors) == ([new], new)
    assert proxy.host.logins_sent[-2:] == ["make i_update", f"make {login_of(new)}"]


def test_the_candidate_and_its_update_reach_only_the_copy_s_network_and_files(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, old = serving()
    updated_on: list[DataSetUse] = []
    run_once = proxy.host.run_once

    def note_and_update(update: Update, by: Witness) -> CommandResult:
        updated_on.append(update.on_data)
        return run_once(update, by)

    monkeypatch.setattr(proxy.host, "run_once", note_and_update)
    lanes.move(BUILD_B, GENERATION, 1, first())
    assert [(each.data_set, each.network, each.files) for each in updated_on] == [
        (copy_on(proxy).data_set, f"network-{copy_on(proxy).data_set}", copy_on(proxy).files[0])
    ]
    copy, new = copy_on(proxy), proxy.host.instances[proxy.loaded_to(WEB_ADDRESS)]
    assert (new.data_set, new.networks[1:], [each.source for each in new.mounts]) == (
        copy.data_set,
        (f"network-{copy.data_set}",),
        list(copy.files),
    )
    assert old not in proxy.host.instances


def given_up(lanes: Lanes, proxy: PretendProxy, old: str, attempt: int = 1) -> tuple[Outcome, str]:
    result = lanes.move(BUILD_B, GENERATION, attempt, first(attempt))
    restored = brought_back(old)
    assert proxy.host.actions[-len(restored) :] == restored
    assert (proxy.loaded_to(WEB_ADDRESS), list(proxy.host.instances)) == (old, [old])
    assert (result.container_receiving_visitors, result.data_set) == (old, "data-1")
    assert proxy.gate.verdict(WEB_ADDRESS, GENERATION).verdict is Verdict.NONE
    assert copy_on(proxy).databases[0].state is STOPPED
    return result.outcome, result.error or ""


def test_an_update_that_fails_puts_visitors_back_on_the_original_instance_and_data_and_nothing_is_switched() -> None:
    lanes, proxy, old = serving()
    proxy.host.updates_that_fail = {BUILD_B.build}
    outcome, error = given_up(lanes, proxy, old)
    assert outcome is Outcome.NOT_UPDATED
    assert "ended with code 1. Nothing was switched" in error and error.endswith("Its last log lines:\nmodule not found")
    assert not [each for each in proxy.host.actions if each.startswith("check ") and old not in each]
    assert (started(proxy, old), [each for each in proxy.host.actions if each.startswith("route ")]) == ([], [f"route {old}"])
    assert [each.condition for each in lanes.read_status().lanes] == [Condition.GOOD]


def test_a_candidate_that_fails_its_check_after_the_update_is_never_switched_to_and_the_original_comes_back() -> None:
    lanes, proxy, old = serving()

    def fail_the_candidate(container: str) -> None:
        if container != old:
            proxy.failing_its_kind.add(container)

    proxy.while_checking = fail_the_candidate
    outcome, error = given_up(lanes, proxy, old)
    assert (outcome, "The check of its kind failed" in error) == (Outcome.CHECK_FAILED, True)
    assert len([each for each in proxy.host.actions if each.startswith("update ")]) == 1


def retry_after_recovery_interruption(
    lanes: Lanes,
    proxy: PretendProxy,
    old: str,
    witness: Witness,
    move: Callable[[Witness], steps.MoveResult],
    fault_state: str,
    monkeypatch: pytest.MonkeyPatch,
    tell: Mock,
) -> Witness:
    previous = proxy.host.instances[old]
    overlay = proxy.host.overlay_step
    take = lanes.take

    def cut_short(step: steps.OverlayStep) -> None:
        overlay(step)
        if step.operation == "discard":
            raise LaunchplaneKilled

    def cut_after_reopen(action: steps.Action, by: Witness, *, behind_back_soon: bool = False) -> steps.Event:
        event = take(action, by, behind_back_soon=behind_back_soon)
        if isinstance(action, steps.EditRoute) and action.to == old:
            raise LaunchplaneKilled
        return event

    if fault_state == "previous after retry":
        monkeypatch.setattr(proxy.host, "overlay_step", cut_short)
    else:
        monkeypatch.setattr(lanes, "take", cut_after_reopen)
    with pytest.raises(LaunchplaneKilled):
        move(witness)
    observations = [
        (did, error)
        for did, error in (event.args for event in tell.call_args_list)
        if did.startswith((EARLIER_CHECK, EARLIER_PROBLEM))
    ]
    now = datetime.now(UTC)
    record = Mock()
    record.read.return_value = Kept(
        id=1,
        product=previous.product,
        lane=str(previous.lane),
        work=Work.MOVE,
        build=BUILD_B.build,
        generation=GENERATION,
        asked_by="fixture",
        asked_at=now,
        stands=Stands.WORKING,
        ended_at=None,
        answer=None,
        error=None,
        attempts=[],
        events=[Event(id=number, attempt=1, at=now, did=did, error=error) for number, (did, error) in enumerate(observations, 1)],
    )
    witness = Worker(record, lanes, Mock()).with_history(first(2, tell=tell), 1)
    monkeypatch.setattr(proxy.host, "overlay_step", overlay)
    monkeypatch.setattr(lanes, "take", take)
    return witness


@pytest.mark.parametrize(
    ("kind", "fault_state"),
    [
        ("testing", "previous"),
        ("testing", "previous after retry"),
        ("testing", "previous after reopen"),
        ("testing", "cancelled"),
        ("production", "previous"),
        ("rollback", "previous"),
        ("hotfix", "previous"),
        ("production", "new fault"),
        ("rollback", "merged data"),
    ],
)
def test_a_refused_candidate_returns_the_serving_version_with_its_previous_kind_fault(
    monkeypatch: pytest.MonkeyPatch, kind: str, fault_state: str
) -> None:
    production = kind != "testing"
    lane = "production" if production else "testing"
    current = BUILD_A.model_copy(update={"lane": lane})
    lanes, proxy, old = serving(current)
    mount_release_overlays(monkeypatch, proxy)
    previous = proxy.host.instances[old]
    address = web_address_of(current.product, lane)
    target = BUILD_B.model_copy(update={"lane": lane, "settings_revision": TK.settings_revision})
    odoo = TK.odoo
    assert odoo is not None
    fault = "The stored schema lacks a column used only outside the visitor pages."
    previous_command = odoo.check_data(odoo.modules, schema=True, stable=True)
    cancelled = False

    run_in = proxy.host.run_in

    def answer_kind(container: str, command: list[str]) -> CommandResult:
        found = container == old and tuple(command) == previous_command and fault_state != "new fault"
        return CommandResult(1, fault) if found else run_in(container, command)

    check = proxy.check_instance

    def fail_private_check(container: str, health_path: str, command: Sequence[str] = (), port: int = 80, **start: bool) -> None:
        nonlocal cancelled
        check(container, health_path, command, port, **start)
        after_merge = proxy.host.instances[container].data_set == previous.data_set
        if command and (container == old or fault_state != "merged data" or after_merge):
            if fault_state == "cancelled" and container != old:
                cancelled = True
            raise CheckFailed(kind_check_failure(container, fault))

    checked = Mock(side_effect=answer_kind)
    monkeypatch.setattr(proxy.host, "run_in", checked)
    monkeypatch.setattr(proxy, "check_instance", fail_private_check)
    tell = Mock()

    def move(by: Witness) -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            by.attempt,
            by,
            backup=(11, Mock()) if production else None,
            original=TK if production else None,
            original_instance=previous if production else None,
            requested_rollback=kind == "rollback",
            replacing_unhealthy=kind == "hotfix",
        )

    witness = first(tell=tell, cancel_asked=lambda: cancelled)
    if fault_state in ("new fault", "merged data"):
        with pytest.raises(NeedsOperator if fault_state == "merged data" else Waiting):
            move(witness)
        assert proxy.loaded_to(address) == BACK_SOON
        assert proxy.gate.verdict(address, GENERATION).verdict is Verdict.NONE
        return

    if fault_state == "cancelled":
        with pytest.raises(Cancelled) as stopped:
            move(witness)
        assert proxy.loaded_to(address) == old
        assert fault in (stopped.value.put_back.earlier_problem or "")
        assert any(fault in finding for finding in stopped.value.put_back.findings)
        return

    if fault_state in ("previous after retry", "previous after reopen"):
        witness = retry_after_recovery_interruption(lanes, proxy, old, witness, move, fault_state, monkeypatch, tell)

    answer = move(witness)
    assert answer.outcome in (Outcome.NOT_UPDATED, Outcome.CHECK_FAILED)
    assert answer.reopened_with_previous_problem
    assert answer.container_receiving_visitors == proxy.loaded_to(address) == old
    assert proxy.gate.verdict(address, GENERATION).verdict is Verdict.NONE
    assert any(fault in str(event.args[1]) for event in tell.call_args_list)
    assert fault in (answer.error or "")


@pytest.mark.parametrize(
    ("kind", "lost"),
    [
        ("rollback", "table"),
        ("rollback", "field"),
        ("rollback", "unreadable before"),
        ("rollback", "unreadable after"),
        ("rollback", "nothing"),
        ("hotfix", "field"),
        ("hotfix", "nothing"),
        ("release", "field"),
    ],
)
def test_recovery_keeps_populated_storage_while_an_accepted_release_can_remove_it(
    monkeypatch: pytest.MonkeyPatch, kind: str, lost: str
) -> None:
    current = BUILD_B.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(current)
    mount_release_overlays(monkeypatch, proxy)
    original = proxy.host.instances[old]
    target = BUILD_A.model_copy(update={"lane": "production", "settings_revision": TK.settings_revision})
    read = proxy.host.run_in
    databases: list[str] = []
    updated: list[str] = []
    run = proxy.host.run_once

    def update(action: Update, by: Witness) -> CommandResult:
        updated.append(action.on_data.database_container)
        return run(action, by)

    def fields(container: str, command: list[str]) -> CommandResult:
        if "psql" not in command:
            return read(container, command)
        databases.append(container)
        if lost == ("unreadable after" if updated else "unreadable before"):
            return CommandResult(1, "private failure")
        if updated and lost == "table":
            return CommandResult(0, '["other","",{"id":""}]')
        if updated and lost == "field":
            return CommandResult(0, '["sample_order","",{"id":""}]')
        return CommandResult(0, '["sample_order","Order",{"id":"ID","amount":"Amount"}]')

    monkeypatch.setattr(proxy.host, "run_in", fields)
    monkeypatch.setattr(proxy.host, "run_once", update)
    tell = Mock()
    answer = lanes.move_with_backup(
        target,
        GENERATION,
        1,
        first(tell=tell),
        backup=(11, Mock()),
        original=TK,
        original_instance=original,
        requested_rollback=kind == "rollback",
        replacing_unhealthy=kind == "hotfix",
        writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
    )
    if lost == "unreadable before":
        assert not updated
    else:
        assert len(updated) == 1
        assert databases == ([] if kind == "release" else updated * 2)
    if lost == "nothing" or kind == "release":
        assert answer.outcome == Outcome.SWITCHED
        return
    assert answer.outcome == Outcome.NOT_UPDATED
    assert answer.container_receiving_visitors == proxy.loaded_to(answer.web_address) == old
    assert proxy.host.instances[old].data_set == original.data_set
    assert proxy.gate.verdict(answer.web_address, GENERATION).verdict is Verdict.NONE
    [problem] = [event.args[1] for event in tell.call_args_list if event.args[0] == CHECK_SAVED_FIELDS]
    assert problem in str(answer.error)
    assert "private failure" not in problem
    if lost in {"table", "field"}:
        assert target.build.rsplit(":", 1)[-1][:12] in problem
        assert "Order" in problem
        assert ("Amount" in problem) == (lost == "field")


@pytest.mark.parametrize("live_readable", [True, False])
def test_rollback_stops_before_a_pause_only_when_the_live_addon_check_finds_a_missing_addon(
    monkeypatch: pytest.MonkeyPatch, live_readable: bool
) -> None:
    current = BUILD_B.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(current)
    original = proxy.host.instances[old]
    address = web_address_of(current.product, current.lane)
    host = "live-shop.example.com"
    proxy.route(address, old, public_host=host)
    target = BUILD_A.model_copy(update={"lane": "production", "settings_revision": TK.settings_revision, "public_host": host})
    phases: list[str | None] = []

    def read_addons(action: steps.ReadOdooUpdate) -> steps.ReadOdooUpdate:
        phases.append(action.rollback)
        if action.rollback == "live":
            assert proxy.loaded_to(address) == old
            if live_readable:
                raise RollbackAddonsMissing("Installed addon later_addon is missing.")
            return action
        assert proxy.loaded_to(address) == BACK_SOON
        assert proxy.read().route_of(address).public_host == host
        return replace(action, modules=("retained_addon",))

    monkeypatch.setattr(proxy.host, "read_odoo_update", read_addons)
    mount_release_overlays(monkeypatch, proxy)
    backup = Mock()
    tell = Mock()

    def roll_back() -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            1,
            first(tell=tell),
            backup=(11, backup),
            original=TK,
            original_instance=original,
            requested_rollback=True,
            writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
        )

    if live_readable:

        def accepted_move(_target: LaneBuild, _generation: str, _attempt: int, _witness: Witness) -> steps.MoveResult:
            return roll_back()

        monkeypatch.setattr(lanes, "move", accepted_move)
        cleanup = Mock()
        monkeypatch.setattr(lanes, "clean_up", cleanup)
        fence = Mock(wraps=lanes.fence)
        monkeypatch.setattr(lanes, "fence", fence)
        record = Mock()
        record.read.return_value = None
        request = Mock(product=current.product, lane="production", build=target.build, work=Work.MOVE, generation=GENERATION)
        assert Worker(record, lanes, Mock()).ended_or_left_open(request, 1, first(), False)
        assert "later_addon" in record.end.call_args.args[3]
        cleanup.assert_not_called()
        fence.assert_called_once_with(current.product, "production", GENERATION, 1)
        assert phases == ["live"]
        assert proxy.loaded_to(address) == old
        assert proxy.host.actions == []
        assert proxy.gate.verdict(address, GENERATION).verdict is Verdict.NONE
    else:
        result = roll_back()
        assert result.outcome == Outcome.SWITCHED
        assert phases == ["live", "copy"]
        backup.assert_called()
        assert proxy.loaded_to(address) == result.container_receiving_visitors != old
        assert proxy.read().route_of(address).public_host == host
        assert (host, TK.health_path) in proxy.asked
        assert any("addon list could not be read" in str(event.args[0]) for event in tell.call_args_list)


@pytest.mark.parametrize("kind", ["database", "website", "bot", "hotfix"])
@pytest.mark.parametrize("previous_healthy", [True, False], ids=["previous-passes", "previous-fails"])
def test_failed_rollback_keeps_only_a_healthy_previous_build_serving(
    monkeypatch: pytest.MonkeyPatch, kind: str, previous_healthy: bool
) -> None:
    database = kind in {"database", "hotfix"}
    product = TK if database else Product(single_instance=kind == "bot", health_path="/heartbeat")
    current = BUILD_A.model_copy(update={"lane": "production", "build": "website:current", "published": database})
    lanes, proxy, old = serving(current, product=product)
    previous = proxy.host.instances[old]
    public_address = web_address_of(current.product, current.lane)
    if database:
        mount_release_overlays(monkeypatch, proxy)
    earlier = product.model_copy(update={"health_path": "/earlier"})

    def describe_earlier(_name: str) -> Product:
        return earlier

    lanes.read_product = describe_earlier
    candidate_checked: list[str | None] = []
    public_path = proxy.why_web_address_fails

    def check_route(address: str, container: str, port: int, path: str) -> PageFailure | None:
        assert path == (product.health_path if container == old else earlier.health_path)
        return public_path(address, container, port, path)

    monkeypatch.setattr(proxy, "why_web_address_fails", check_route)

    def fail_candidate(container: str) -> None:
        if container != old:
            candidate_checked.append(proxy.host.instances[container].data_set)
        if container != old or not previous_healthy:
            proxy.failing.add(container)

    if not previous_healthy:
        proxy.not_answering[public_address] = "The previous site stopped answering."

    proxy.while_checking = fail_candidate
    target = current.model_copy(update={"build": "website:earlier", "settings_revision": earlier.settings_revision})
    backup = Mock()

    def roll_back() -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            1,
            first(),
            backup=(11, backup),
            original=product,
            original_instance=previous,
            requested_rollback=kind != "hotfix",
            replacing_unhealthy=True,
        )

    if not previous_healthy:
        with pytest.raises(NeedsOperator):
            roll_back()
    else:
        result = roll_back()
        assert result.outcome == Outcome.CHECK_FAILED
        assert result.container_receiving_visitors == old
    assert candidate_checked
    assert not database or candidate_checked[0] not in (None, previous.data_set)
    assert proxy.loaded_to(public_address) == (old if previous_healthy else BACK_SOON)
    assert proxy.gate.verdict(public_address, GENERATION).verdict is Verdict.NONE


@pytest.mark.parametrize("cancel", [False, True])
def test_website_rollback_reopens_the_prior_release_on_retry_after_it_recovers(cancel: bool) -> None:
    product = Product()
    current = BUILD_A.model_copy(update={"lane": "production", "build": "website:current", "published": False})
    lanes, proxy, old = serving(current, product=product)
    address = web_address_of(current.product, current.lane)
    previous = proxy.host.instances[old]
    target = current.model_copy(update={"build": "website:earlier", "settings_revision": product.settings_revision})

    def fail(container: str) -> None:
        proxy.failing.add(container)

    proxy.not_answering[address] = "The prior site is down."
    proxy.while_checking = fail

    def roll_back(attempt: int, *, cancelled: bool = False) -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            attempt,
            first(attempt, cancel_asked=lambda: cancelled),
            backup=(11, Mock()),
            original=product,
            original_instance=previous,
            requested_rollback=True,
        )

    with pytest.raises(NeedsOperator):
        roll_back(1)
    assert proxy.loaded_to(address) == BACK_SOON
    if cancel:
        with pytest.raises(NeedsOperator):
            roll_back(2, cancelled=True)
        assert proxy.loaded_to(address) == BACK_SOON
    proxy.not_answering.clear()
    proxy.failing.clear()
    proxy.while_checking = lambda _: None
    proxy.host.actions.clear()
    result = roll_back(2)
    assert result.outcome is Outcome.CHECK_FAILED
    assert proxy.loaded_to(address) == old
    assert all("website:earlier" not in action for action in proxy.host.actions)


@pytest.mark.parametrize("committed", [False, True])
def test_director_cancel_allows_only_one_further_restart_of_the_previous_bot(committed: bool) -> None:
    now = datetime.now(UTC)
    previous = "previous-bot"
    failed = Event(id=1, at=now, attempt=1, did=BOT_RESTART_REFUSED + previous, error="Heartbeat failed.")
    request = Kept(
        id=20,
        product="site",
        lane="production",
        work=Work.MOVE,
        build="bot:earlier",
        generation=GENERATION,
        asked_by="Director",
        asked_at=now,
        stands=Stands.WORKING,
        ended_at=None,
        answer=None,
        error=None,
        rollback_of_id=19,
        rollback_to_id=18,
        attempts=[],
        events=[failed],
        release_verdict=Verdict.COMMITTED if committed else Verdict.NONE,
    )
    assert failed_bot_restarts(request) == {previous}
    cancelled = request.model_copy(
        update={
            "cancel_asked_at": now + timedelta(seconds=1),
            "cancel_refused": "The switch already happened." if committed else None,
        }
    )
    assert not failed_bot_restarts(cancelled)
    sent = Event(
        id=2,
        at=now + timedelta(seconds=2),
        attempt=2,
        did="Restarted after cancel",
        error=None,
        command=steps.Command(verb="start", container=previous),
    )
    restarted = cancelled.model_copy(update={"events": [failed, sent]})
    assert failed_bot_restarts(restarted) == {previous}


def test_bot_rollback_stays_closed_if_the_candidate_cannot_start_and_the_prior_heartbeat_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    product = Product(single_instance=True, health_path="/heartbeat")
    current = BUILD_A.model_copy(update={"lane": "production", "build": "bot:current", "published": False})
    lanes, proxy, old = serving(current, product=product)
    address = web_address_of(current.product, current.lane)
    previous = proxy.host.instances[old]
    target = current.model_copy(update={"build": "bot:earlier", "settings_revision": product.settings_revision})

    def refuse_start(*_args: object) -> None:
        raise ContainerHostRefused("The earlier build could not start.")

    proxy.failing.add(old)
    monkeypatch.setattr(proxy.host, "start_instance", refuse_start)

    def roll_back(attempt: int, witness: Witness) -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            attempt,
            witness,
            backup=(11, Mock()),
            original=product,
            original_instance=previous,
            requested_rollback=True,
        )

    with pytest.raises(NeedsOperator):
        roll_back(1, first())
    assert proxy.loaded_to(address) == BACK_SOON
    with pytest.raises(NeedsOperator):
        roll_back(2, replace(first(2), failed_bot_restarts=frozenset({old})))
    assert proxy.loaded_to(address) == BACK_SOON
    assert proxy.host.instances[old].state is STOPPED


def test_website_rollback_does_not_loop_or_close_a_healthy_site_after_a_start_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    product = Product()
    current = BUILD_A.model_copy(update={"lane": "production", "build": "website:current", "published": False})
    lanes, proxy, old = serving(current, product=product)
    address = web_address_of(current.product, current.lane)
    target = current.model_copy(update={"build": "website:earlier", "settings_revision": product.settings_revision})
    start = Mock(side_effect=ContainerHostRefused("The earlier build could not start."))
    monkeypatch.setattr(proxy.host, "start_instance", start)
    result = lanes.move_with_backup(
        target,
        GENERATION,
        1,
        first(),
        backup=(11, Mock()),
        original=product,
        original_instance=proxy.host.instances[old],
        requested_rollback=True,
    )
    assert result.outcome == Outcome.CHECK_FAILED
    assert proxy.loaded_to(address) == old
    assert "could not start" in (result.error or "")
    start.assert_called_once()


@pytest.mark.parametrize("recovery", ["rollback", "hotfix"])
@pytest.mark.parametrize("outage", ["down", "stopped", "restarting", "unknown writer", "unclear route"])
def test_recovery_replaces_the_unhealthy_web_process_only_when_the_source_is_known(
    monkeypatch: pytest.MonkeyPatch, outage: str, recovery: str
) -> None:
    current = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(current)
    mount_release_overlays(monkeypatch, proxy)
    public_address = web_address_of(current.product, current.lane)
    original = proxy.host.instances[old]
    if outage in {"stopped", "restarting"}:
        original = original.model_copy(update={"state": InstanceState(outage)})
        proxy.host.instances[old] = original
    if outage == "unknown writer":
        assert original.data_set is not None
        data = proxy.host.data_sets[original.data_set]
        networks = tuple(network.model_copy(update={"is_quiet": False}) for network in data.networks)
        proxy.host.data_sets[data.data_set] = data.model_copy(update={"networks": networks})
        proxy.host.networks.update(dict.fromkeys((network.name for network in networks), False))
    public = proxy.why_web_address_fails

    def check_route(address: str, container: str, port: int, path: str) -> PageFailure | None:
        if container != old:
            return public(address, container, port, path)
        if outage == "unclear route":
            return PageFailure(PageState.WRONG, "A different container answered.", "unrelated-container")
        return PageFailure(PageState.UNREAD if outage in {"stopped", "restarting"} else PageState.DOWN, "Production is unavailable.")

    monkeypatch.setattr(proxy, "why_web_address_fails", check_route)
    target = BUILD_B.model_copy(update={"lane": "production", "settings_revision": TK.settings_revision})
    backup = Mock()

    def recover() -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            1,
            first(),
            backup=(11, backup),
            original=TK,
            original_instance=original,
            writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
            requested_rollback=recovery == "rollback",
            replacing_unhealthy=True,
        )

    if outage in {"unknown writer", "unclear route"}:
        reason = "network.*not quiet" if outage == "unknown writer" else "different container"
        with pytest.raises(Stopped, match=reason):
            recover()
        assert proxy.loaded_to(public_address) == old
        assert not [action for action in proxy.host.actions if action.startswith("clone ")]
    else:
        result = recover()
        assert result.outcome is Outcome.SWITCHED
        assert proxy.loaded_to(public_address) == result.container_receiving_visitors
        backup.assert_called()


def test_an_update_whose_reply_was_lost_is_not_run_or_looked_into_again_and_the_next_attempt_brings_the_original_back() -> None:
    lanes, proxy, old = serving()
    proxy.host.updates_unanswered = {BUILD_B.build}
    with pytest.raises(ContainerHostError, match="the reply was lost"):
        lanes.move(BUILD_B, GENERATION, 1, first())
    assert proxy.written[WEB_ADDRESS] == BACK_SOON
    proxy.host.actions.clear()
    outcome, error = given_up(lanes, proxy, old, attempt=2)
    assert (outcome, "whether its update ran is not known" in error) == (Outcome.NOT_UPDATED, True)
    assert not [each for each in proxy.host.actions if each.startswith(("update ", "copy "))]


def test_a_copy_whose_files_volume_is_gone_is_never_given_a_server_though_its_database_volume_was_copied_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes, proxy, old = serving()
    clone = proxy.host.clone_data_set

    def lose_files_after_clone(copy: CloneDataSet) -> None:
        clone(copy)
        found = proxy.host.data_sets[copy.destination]
        proxy.host.data_sets[copy.destination] = found.model_copy(update={"files": ()})

    monkeypatch.setattr(proxy.host, "clone_data_set", lose_files_after_clone)
    result = lanes.move(BUILD_B, GENERATION, 1, first())
    half = copy_on(proxy)
    assert (half.is_whole_copy, half.networks, half.databases) == (True, (), ())
    assert (result.outcome, proxy.loaded_to(WEB_ADDRESS), list(proxy.host.instances)) == (Outcome.NOT_UPDATED, old, [old])
    assert "does not have one volume for each volume of data-1" in (result.error or "")


def killed_during_the_update() -> tuple[Lanes, PretendProxy, str]:
    lanes, proxy, old = serving()
    proxy.host.killed_after = 10
    with pytest.raises(LaunchplaneKilled):
        lanes.move(BUILD_B, GENERATION, 1, first())
    assert proxy.host.actions[-1].startswith("update ")
    proxy.host.killed_after = None
    proxy.host.actions.clear()
    return lanes, proxy, old


def test_after_a_kill_during_the_update_the_next_attempt_gives_that_copy_up_and_the_original_serves_again() -> None:
    lanes, proxy, old = killed_during_the_update()
    updater = updater_of(proxy, old)
    outcome, _ = given_up(lanes, proxy, old, attempt=2)
    assert outcome is Outcome.NOT_UPDATED
    assert updater.endswith("-update") and started(proxy, old) == []
    assert proxy.host.actions == [
        f"retire {updater}",
        f"stop database database-{copy_on(proxy).data_set}",
        *brought_back(old),
    ]


def test_an_attempt_that_finds_the_lane_already_back_changes_nothing_and_begins_no_second_copy() -> None:
    lanes, proxy, old = killed_during_the_update()
    given_up(lanes, proxy, old, attempt=2)
    proxy.host.actions.clear()
    again = lanes.move(BUILD_B, GENERATION, 3, first(3))
    assert (again.outcome, proxy.host.actions, len(proxy.host.data_sets)) == (Outcome.NOT_UPDATED, [], 2)


def test_a_restored_route_is_not_frozen_again_when_the_copy_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, old = killed_during_the_update()
    given_up(lanes, proxy, old, attempt=2)

    def unread(found: DataSet) -> DataSet:
        return found.model_copy(update={"storage_error": "inventory unavailable"})

    monkeypatch.setattr(proxy.host, "inspect_data", unread)
    proxy.host.actions.clear()
    result = lanes.move(BUILD_B, GENERATION, 3, first(3))
    assert (result.outcome, proxy.host.actions) == (Outcome.NOT_UPDATED, [])


def test_a_request_asked_after_a_failed_one_makes_a_fresh_copy_and_switches() -> None:
    lanes, proxy, old = serving()
    proxy.host.updates_that_fail = {BUILD_B.build}
    given_up(lanes, proxy, old)
    proxy.host.updates_that_fail = set()
    result = lanes.move(BUILD_B, LATER, 1, Witness(generation=LATER, attempt=1))
    used = proxy.host.instances[proxy.loaded_to(WEB_ADDRESS)].data_set
    assert (result.outcome, sorted(proxy.host.data_sets)) == (Outcome.SWITCHED, sorted(["data-1", used or ""]))
    assert proxy.host.data_sets[used or ""].generation == LATER


def test_a_second_release_copies_the_copy_the_lane_now_serves_from_and_leaves_both_earlier_data_sets_offline() -> None:
    lanes, proxy, _ = serving()
    lanes.move(BUILD_B, GENERATION, 1, first())
    first_copy = copy_on(proxy).data_set
    result = lanes.move(BUILD_A, LATER, 1, Witness(generation=LATER, attempt=1))
    second = proxy.host.data_sets[result.data_set or ""]
    assert (result.outcome, second.copy_of, second.generation) == (Outcome.SWITCHED, first_copy, LATER)
    assert [proxy.host.data_sets[each].databases[0].state for each in ("data-1", first_copy)] == [STOPPED, STOPPED]
    assert [each.condition for each in lanes.read_status().lanes] == [Condition.GOOD]


def test_the_serving_build_asked_again_copies_nothing_and_updates_nothing() -> None:
    lanes, proxy, _ = serving()
    result = lanes.move(BUILD_A, GENERATION, 1, first())
    assert (result.outcome, proxy.host.actions) == (Outcome.UNCHANGED, [])


def test_a_cancel_behind_the_back_soon_page_brings_the_original_back_before_the_request_ends_as_cancelled() -> None:
    lanes, proxy, old = serving()

    def asked_once_the_update_ran() -> bool:
        return any(each.startswith("update ") for each in proxy.host.actions)

    with pytest.raises(Cancelled) as cancelled:
        lanes.move(BUILD_B, GENERATION, 1, Witness(generation=GENERATION, attempt=1, cancel_asked=asked_once_the_update_ran))
    restored = brought_back(old)
    assert proxy.host.actions[-len(restored) :] == restored
    assert (proxy.loaded_to(WEB_ADDRESS), list(proxy.host.instances)) == (old, [old])
    assert cancelled.value.put_back.data_sets_kept == [copy_on(proxy).data_set]
    assert proxy.gate.verdict(WEB_ADDRESS, GENERATION).verdict is Verdict.ABANDONED


# The names a pretend lane gives are counted, so a second lane brought up the same way names its candidate the same.
def name_of_the_candidate() -> str:
    lanes, proxy, _ = serving()
    lanes.move(BUILD_B, GENERATION, 1, first())
    return proxy.loaded_to(WEB_ADDRESS)


def test_a_start_docker_refuses_behind_the_back_soon_page_does_not_end_the_request_with_the_lane_frozen() -> None:
    lanes, proxy, old = serving()
    proxy.host.commands_refused = {f"make {name_of_the_candidate()}"}
    with pytest.raises(Waiting, match="The site is in maintenance"):
        lanes.move(BUILD_B, GENERATION, 1, first())
    proxy.host.commands_refused = set()
    proxy.host.actions.clear()
    outcome, _ = given_up(lanes, proxy, old, attempt=2)
    assert outcome is Outcome.NOT_UPDATED


def test_a_refusal_before_the_back_soon_page_shows_fails_the_request_with_the_lane_still_serving() -> None:
    lanes, proxy, old = serving()
    proxy.host.refuses_helpers = True
    with pytest.raises(ContainerHostRefused, match="pull access denied"):
        lanes.move(BUILD_B, GENERATION, 1, first())
    assert (proxy.loaded_to(WEB_ADDRESS), proxy.host.is_in(old, InstanceState.RUNNING)) == (old, True)


def test_a_lane_with_no_instance_does_not_pick_between_its_data_set_and_a_copy_a_release_may_have_switched_to() -> None:
    served = copy_of_d1(databases=data_set_named("d2", STOPPED).databases)
    lane = Given(data_sets=(data_set_named("d1", STOPPED), served)).reading()
    picked = lane_data_set(lane, "fresh")
    assert isinstance(picked, Stop) and "has the data sets d1, d2" in picked.reason


def test_the_first_move_of_a_lane_whose_product_updates_copies_nothing() -> None:
    proxy = PretendProxy(PretendHost())
    result = lanes_on(proxy, TK).move(BUILD_A, GENERATION, 1, first())
    assert result.outcome is Outcome.SWITCHED
    assert not [each for each in proxy.host.actions if each.startswith(("copy ", "update ", "show back soon"))]
    assert DATABASE in [each.container for found in proxy.host.data_sets.values() for each in found.databases]


def copy_generation(number: int) -> str:
    return f"01900000-0000-7000-8000-0000000000{number:02}"


def test_a_third_release_deletes_the_oldest_clone_and_keeps_its_serving_descendants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes, proxy, _ = serving()
    gone: list[DataSet] = []
    delete = proxy.host.delete_data_set

    def note_and_delete(found: DataSet, *, automatic: bool = False) -> None:
        gone.append(found)
        delete(found, automatic=automatic)

    monkeypatch.setattr(proxy.host, "delete_data_set", note_and_delete)
    lanes.move(BUILD_B, GENERATION, 1, first())
    first_copy = copy_on(proxy)
    second = lanes.move(BUILD_A, LATER, 1, Witness(generation=LATER, attempt=1)).data_set or ""
    assert not gone
    third = lanes.move(BUILD_B, copy_generation(9), 1, Witness(generation=copy_generation(9), attempt=1)).data_set or ""
    assert [each.data_set for each in gone] == [first_copy.data_set]
    assert sorted(proxy.host.data_sets) == sorted(["data-1", second, third])


def test_an_old_copy_left_half_deleted_with_no_database_server_never_keeps_the_next_release_from_updating_and_switching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes, proxy, old = serving()
    proxy.host.updates_that_fail = {BUILD_B.build}
    given_up(lanes, proxy, old)
    proxy.host.updates_that_fail = set()
    half = copy_on(proxy).data_set

    def remove_the_server_and_refuse_the_network(_host: PretendHost, found: DataSet, *, automatic: bool = False) -> None:
        assert automatic
        proxy.host.data_sets[found.data_set] = proxy.host.data_sets[found.data_set].model_copy(update={"databases": ()})
        raise ContainerHostRefused(f"Deleting the data set {found.data_set} on test was refused: network has active endpoints")

    with monkeypatch.context() as refusing:
        refusing.setattr(PretendHost, "delete_data_set", remove_the_server_and_refuse_the_network)
        switched = lanes.move(BUILD_B, LATER, 1, Witness(generation=LATER, attempt=1))
    assert (switched.outcome, proxy.host.data_sets[half].databases, len(proxy.host.data_sets[half].networks)) == (
        Outcome.SWITCHED,
        (),
        1,
    )
    again = copy_generation(9)
    result = lanes.move(BUILD_A, again, 1, Witness(generation=again, attempt=1))
    assert (result.outcome, sorted(proxy.host.data_sets)) == (
        Outcome.SWITCHED,
        sorted(["data-1", switched.data_set or "", result.data_set or ""]),
    )


def work_to_its_end(
    lanes: Lanes, target: LaneBuild, generation: str, *, attempt: int = 1, cancel: Callable[[], bool] = lambda: False
) -> tuple[Stands, str, list[str]]:
    record = Mock()
    record.read.return_value = None

    def cancel_asked(_request: int) -> bool:
        return cancel()

    def carry(_target: LaneBuild, generation: str, attempt: int, by: Witness) -> steps.MoveResult:
        return move(target, generation, attempt, by)

    record.cancel_asked.side_effect = cancel_asked
    worker = Worker(record, lanes, Mock(secrets_seen=Mock(return_value=frozenset())))
    request = Mock(id=1, work=Work.MOVE, product=target.product, lane=target.lane, build=target.build, generation=generation)
    again = attempt > 1
    by = worker.witness_of(request, attempt, lambda: True, again=again)
    move = lanes.move
    with patch.object(lanes, "move", side_effect=carry):
        assert worker.ended_or_left_open(request, attempt, by, again)
    record.leave_open.assert_not_called()
    _, stands, saved, error = record.end.call_args.args
    answer: dict[str, list[str]] = saved or {}
    return stands, str(error or ""), answer.get("data_sets_kept", [])


def test_good_failed_cancelled_and_killed_updates_in_a_row_leave_only_the_data_the_site_runs_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lanes, proxy, _ = serving()
    mount_release_overlays(monkeypatch, proxy)
    builds = {BUILD_A.build: BUILD_B, BUILD_B.build: BUILD_A}

    def updated() -> bool:
        return any(each.startswith("update ") for each in proxy.host.actions)

    for number, ends in enumerate(("switched", "failed", "cancelled", "killed", "failed", "switched", "cancelled"), 20):
        target = builds[proxy.host.instances[proxy.loaded_to(WEB_ADDRESS)].build or ""]
        generation = copy_generation(number)
        proxy.host.actions.clear()
        proxy.host.updates_that_fail = {target.build} if ends == "failed" else set()
        if ends == "killed":
            proxy.host.killed_after = 10
            with pytest.raises(LaunchplaneKilled):
                lanes.move(target, generation, 1, Witness(generation=generation, attempt=1))
            proxy.host.killed_after = None
            assert len(proxy.host.data_sets) == 2
        stands, error, kept = work_to_its_end(
            lanes,
            target,
            generation,
            attempt=2 if ends == "killed" else 1,
            cancel=updated if ends == "cancelled" else lambda: False,
        )
        expected = {"switched": Stands.DONE, "cancelled": Stands.CANCELLED}.get(ends, Stands.FAILED)
        assert (stands, kept, list(proxy.host.data_sets)) == (expected, [], ["data-1"]), (ends, error)


def test_an_update_refused_half_way_through_making_its_copy_leaves_none_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, old = serving()
    make = proxy.host.create_data_set_volume

    def refuse_the_files(product: str, lane: str, data_set: str, files: bool = False, *rest: Any) -> None:  # noqa: ANN401
        if files:
            raise ContainerHostRefused("no space left")
        make(product, lane, data_set, files, *rest)

    monkeypatch.setattr(proxy.host, "create_data_set_volume", refuse_the_files)
    stands, error, _ = work_to_its_end(lanes, BUILD_B, GENERATION)
    assert (stands, "no space left" in error, proxy.loaded_to(WEB_ADDRESS)) == (Stands.FAILED, True, old)
    assert list(proxy.host.data_sets) == ["data-1"]


def test_a_failed_update_clears_what_piled_up_and_still_says_why_it_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, _ = serving()
    mount_release_overlays(monkeypatch, proxy)
    left = {
        name: proxy.host.data_sets["data-1"].model_copy(
            update={
                "data_set": name,
                "copy_of": "data-1",
                "generation": EARLIER,
                "release_copy": name != "asked-for",
                "databases": (),
            }
        )
        for name in ("asked-for", *(f"left-{number}" for number in range(40)))
    }
    proxy.host.data_sets.update(left)
    delete = proxy.host.delete_data_set

    def refuse_one(found: DataSet, *, automatic: bool = False) -> None:
        if found.data_set == "left-3":
            raise ContainerHostRefused("Data set left-3 is marked to keep.")
        delete(found, automatic=automatic)

    monkeypatch.setattr(proxy.host, "delete_data_set", refuse_one)
    proxy.host.updates_that_fail = {BUILD_B.build}
    stands, error, _ = work_to_its_end(lanes, BUILD_B, GENERATION)
    assert (stands, "module not found" in error) == (Stands.FAILED, True)
    assert sorted(proxy.host.data_sets) == ["asked-for", "data-1", "left-3"]


def test_a_cancelled_update_never_says_it_kept_a_copy_it_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    lanes, proxy, _ = serving()
    mount_release_overlays(monkeypatch, proxy)
    read = proxy.read

    def lose_the_server_once_the_copy_is_gone() -> ProxySeen:
        if any(each.startswith("delete ") for each in proxy.host.actions):
            raise ContainerHostError("the server did not answer")
        return read()

    monkeypatch.setattr(proxy, "read", lose_the_server_once_the_copy_is_gone)
    stands, _, kept = work_to_its_end(
        lanes, BUILD_B, GENERATION, cancel=lambda: any(each.startswith("update ") for each in proxy.host.actions)
    )
    assert (stands, kept, list(proxy.host.data_sets)) == (Stands.CANCELLED, [], ["data-1"])


def test_a_copy_that_has_a_part_twice_is_never_cleared() -> None:
    lanes, proxy, _ = serving()
    copied = proxy.host.data_sets["data-1"].model_copy(
        update={"data_set": "twice", "copy_of": "data-1", "generation": EARLIER, "release_copy": True}
    )
    proxy.host.data_sets["twice"] = copied.model_copy(update={"volumes": ("volume-twice", "volume-again"), "databases": ()})
    proxy.host.updates_that_fail = {BUILD_B.build}
    stands, _, _ = work_to_its_end(lanes, BUILD_B, GENERATION)
    assert (stands, sorted(proxy.host.data_sets)) == (Stands.FAILED, ["data-1", "twice"])


def test_a_live_sites_failed_update_leaves_its_copy_until_a_new_version_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    live = {"lane": "production"}
    lanes, proxy, _ = serving(BUILD_A.model_copy(update=live))
    mount_release_overlays(monkeypatch, proxy)
    proxy.host.updates_that_fail = {BUILD_B.build}
    stands, _, _ = work_to_its_end(lanes, BUILD_B.model_copy(update=live), GENERATION)
    assert (stands, len(proxy.host.data_sets)) == (Stands.FAILED, 2)
    proxy.host.updates_that_fail = set()
    stands, _, _ = work_to_its_end(lanes, BUILD_B.model_copy(update=live), LATER)
    assert (stands, list(proxy.host.data_sets)) == (Stands.DONE, ["data-1"])


def switched_bot_release(
    *, earlier_fails: bool, hold: str | None = None
) -> tuple[PretendProxy, str, Callable[[int, Witness], steps.MoveResult]]:
    proxy = PretendProxy(PretendHost())
    original = Product(health_path="/health", single_instance=True)
    lanes = lanes_on(proxy, original)
    target = BUILD_A.model_copy(
        update={"lane": "production", "run": original.run, "published": False, "settings_revision": original.settings_revision}
    )
    serving = lanes.move(target, EARLIER, 1).container_receiving_visitors
    assert serving is not None
    old: str = serving
    target = target.model_copy(update={"build": "bot:two"})

    def checked(container: str) -> None:
        if container != old:
            lanes.release_start = Mock(return_value=hold)
            proxy.not_answering[web_address_of(target.product, target.lane)] = "No recent Discord acknowledgement."
        elif earlier_fails:
            proxy.failing.add(old)
        else:
            proxy.not_answering.clear()

    proxy.while_checking = checked

    def release(attempt: int, witness: Witness) -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            attempt,
            witness,
            backup=(11, lambda _: pytest.fail("A bot has no database snapshot.")),
            original=original,
            original_instance=proxy.host.instances[old],
        )

    proxy.host.actions.clear()
    return proxy, old, release


# The next attempt's witness is made by the worker from what this request's record kept: what it told, and the parts it
# stopped and started.
def next_attempt(
    told: list[tuple[str, str | None]], *, stopped_part: str = "", started_part: str = "", commands: Sequence[Event] = ()
) -> Witness:

    events = [Mock(did=did, error=error, command=None) for did, error in told]
    for verb, part in (("stop", stopped_part), ("start", started_part)):
        if part:
            events.append(Mock(did=f"{verb} {part}", error=None, command=Mock(verb=verb, container=part), is_own=True))
    record = Mock()
    record.read.return_value = Mock(events=[*events, *commands], cancel_asked_at=None)
    record.cancel_asked.return_value = False
    worker = Worker(record, Mock(), Mock())
    with patch.object(worker, "reading_back"):
        return worker.witness_of(Mock(id=1, generation=GENERATION), 2, lambda: True, again=True)


def assert_failed_switch(lanes: Lanes, target: LaneBuild, by: Witness) -> None:
    request = Mock(work=Work.MOVE, product=target.product, lane=target.lane, build=target.build, generation=by.generation)
    record = Mock()
    record.read.return_value = None
    worker = Worker(record, lanes, Mock())
    assert worker.ended_or_left_open(request, by.attempt, by, again=True)
    assert not record.leave_open.called, record.leave_open.call_args
    record.end.assert_called_once()
    assert record.end.call_args.kwargs["decided"] is Verdict.COMMITTED
    assert record.end.call_args.args[1] is Stands.FAILED
    assert record.end.call_args.args[3]


def test_a_request_that_fails_outside_its_own_work_does_not_stop_the_worker_or_the_next_request() -> None:
    bad, good = Mock(id=1, product="bad", lane="testing"), Mock(id=2, product="good", lane="testing")
    record = MagicMock()
    record.next_up.return_value = [bad, good]
    taken: list[int] = []

    def take_up(request: int) -> None:
        taken.append(request)
        if request == 1:
            raise ValueError("A saved value could not be read.")

    record.take_up.side_effect = take_up
    secrets = Mock()
    secrets.secrets_seen.return_value = frozenset()
    bad.attempted.return_value = "The move"
    assert Worker(record, Mock(), secrets).worked_one()
    assert taken == [1, 2]


def test_a_crashing_service_ends_the_switch_and_allows_another_build() -> None:
    lanes, proxy, old = serving(product=Product(background_service=BackgroundService(command=["work"])))
    proxy.host.background_services_that_stop.add(BUILD_B.build)
    assert_failed_switch(lanes, BUILD_B, first())
    assert proxy.loaded_to(WEB_ADDRESS) != old
    assert lanes.move(BUILD_A, LATER, 3).outcome is Outcome.SWITCHED


@pytest.mark.parametrize("problem", ["settings", "missing", "stopped"])
def test_failure_on_resuming_a_switch_ends_the_request_without_touching_the_lane(problem: str) -> None:
    lanes, proxy, old = serving(product=Product())
    if problem == "missing":
        del proxy.host.instances[old]
    elif problem == "settings":
        lanes.read_product = Mock(return_value=selected_testing_service())
    else:
        proxy.host.instances[old] = proxy.host.instances[old].model_copy(update={"state": STOPPED})
    assert_failed_switch(lanes, BUILD_A, Witness(generation=EARLIER, attempt=2))
    assert not proxy.host.actions


@pytest.mark.parametrize("hold", [RELEASE_HELD, RELEASE_HOLD_CHANGED], ids=["release", "renewed-hotfix-hold"])
@pytest.mark.parametrize("prior", [InstanceState.RUNNING, InstanceState.STOPPED])
def test_a_late_hold_cannot_block_the_old_bot_returning_in_the_same_attempt(hold: str, prior: InstanceState) -> None:
    proxy, old, release = switched_bot_release(earlier_fails=False, hold=hold)
    proxy.host.change_part(old, prior)
    result = release(1, first())
    assert result.outcome is Outcome.PUBLIC_CHECK_FAILED
    assert proxy.host.instances[old].state == InstanceState.RUNNING


def test_a_switched_bot_release_ends_after_one_failed_restart() -> None:
    proxy, old, release = switched_bot_release(earlier_fails=True)
    told: list[tuple[str, str | None]] = []
    with pytest.raises(Waiting):
        release(1, Witness(generation=GENERATION, attempt=1, tell=lambda did, error: told.append((did, error))))
    assert proxy.host.actions.count(f"start {old}") == 1
    lanes = lanes_on(proxy)
    target = BUILD_A.model_copy(update={"lane": "production", "build": "bot:two"})
    retry = next_attempt(told, stopped_part=old, started_part=old)

    def recover(*_args: object) -> steps.MoveResult:
        return release(2, retry)

    with patch.object(lanes, "move", side_effect=recover):
        assert_failed_switch(lanes, target, retry)
    assert proxy.host.actions.count(f"start {old}") == 1
    assert proxy.host.instances[old].state is STOPPED


def test_an_earlier_bot_left_running_before_its_check_is_still_restarted_only_once() -> None:
    proxy, old, release = switched_bot_release(earlier_fails=True)
    interrupted = proxy.while_checking

    def killed_at_the_earlier_bot(container: str) -> None:
        if container == old:
            raise LaunchplaneKilled
        interrupted(container)

    proxy.while_checking = killed_at_the_earlier_bot
    with pytest.raises(LaunchplaneKilled):
        release(1, Witness(generation=GENERATION, attempt=1))
    assert proxy.host.instances[old].state is InstanceState.RUNNING
    proxy.while_checking = interrupted
    told: list[tuple[str, str | None]] = []

    def keep(did: str, error: str | None) -> None:
        told.append((did, error))

    with pytest.raises(Waiting):
        release(2, replace(next_attempt([], stopped_part=old, started_part=old), tell=keep))
    with pytest.raises(Stopped):
        release(3, next_attempt(told, stopped_part=old, started_part=old))
    assert proxy.host.actions.count(f"start {old}") == 1


def test_an_earlier_bot_that_came_back_healthy_can_still_be_reopened_after_a_later_failed_switch() -> None:
    proxy, old, release = switched_bot_release(earlier_fails=False)
    result = release(2, next_attempt([], stopped_part=old, started_part=old))
    assert result.outcome == Outcome.PUBLIC_CHECK_FAILED
    assert proxy.host.instances[old].state is InstanceState.RUNNING


ADOPTED_PAIR = "adopted-fixture"


# A production lane behind the back soon page that holds one loaded pair, as a takeover leaves it before its site starts.
def loaded_takeover(product: Product = TK) -> tuple[Lanes, PretendProxy, LaneBuild]:
    target = BUILD_A.model_copy(update={"lane": "production", "settings_revision": product.settings_revision})
    proxy = PretendProxy(PretendHost())
    proxy.route(web_address_of(target.product, target.lane), BACK_SOON)
    proxy.host.create_data_set_network(target.product, target.lane, ADOPTED_PAIR, GENERATION)
    for files in (False, True):
        proxy.host.create_data_set_volume(target.product, target.lane, ADOPTED_PAIR, files, generation=GENERATION)
    return lanes_on(proxy, product), proxy, target


def detach_live_bridge(host: PretendHost, name: str) -> None:
    web = host.instances[name]
    network = live_network(name)
    host.networks.pop(network)
    host.instances[name] = web.model_copy(update={"networks": tuple(n for n in web.networks if n != network)})


def test_adoption_public_refusal_stops_candidate_on_its_current_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    facts = TK.model_dump(mode="json")
    facts["odoo"]["production_jobs"] = {}
    product = Product.model_validate(facts)
    lanes, proxy, target = loaded_takeover(product)
    address = web_address_of(target.product, target.lane)
    pair = ADOPTED_PAIR
    prepared = proxy.host.start_instance
    lead_rows: list[str] = ["last legacy lead"]
    repaired = False

    def load(site: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        if container == BACK_SOON:
            return None if repaired else PageFailure(PageState.DOWN, "fixture public failure")
        assert proxy.loaded_to(site) == container
        assert live_network(container) in proxy.host.instances[container].networks
        if len(lead_rows) == 1:
            lead_rows.append("lead written just before public failure")
        return None if repaired else PageFailure(PageState.DOWN, "fixture public failure")

    def start(chosen: LaneBuild, name: str, data: DataSetUse | None, generation: str | None, by: Witness) -> None:
        prepared(chosen, name, data, generation, by)
        assert proxy.loaded_to(address) == BACK_SOON

    monkeypatch.setattr(proxy, "why_web_address_fails", load)
    monkeypatch.setattr(proxy.host, "start_instance", start)
    positions: list[str] = []

    def attempt(number: int) -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            number,
            first(number),
            backup=(1, lambda _: None),
            first_production=True,
            placed_data=pair,
            writes=ReleaseWriteCheck(
                lambda position: positions.append(position), lambda _: pytest.fail("The old site cannot resume.")
            ),
        )

    with pytest.raises(NeedsOperator, match="fixture public failure"):
        attempt(1)
    assert len(positions) == 1
    assert proxy.loaded_to(address) == BACK_SOON
    assert all(candidate.state == STOPPED for candidate in proxy.host.instances.values())
    assert all(database.state == STOPPED for database in proxy.host.data_sets[pair].databases)

    with pytest.raises(NeedsOperator, match="fixture public failure"):
        attempt(2)
    assert proxy.loaded_to(address) == BACK_SOON
    assert all(candidate.state == STOPPED for candidate in proxy.host.instances.values())

    repaired = True
    [winner] = proxy.host.instances
    detach_live_bridge(proxy.host, winner)
    with monkeypatch.context() as refused:
        refused.setattr(proxy.host, "connect_live", Mock(side_effect=ContainerHostRefused("Bridge refused")))
        with pytest.raises(NeedsOperator):
            attempt(3)
        assert proxy.loaded_to(address) == BACK_SOON
        assert proxy.host.instances[winner].state == STOPPED
        assert not proxy.host.background_services
    result = attempt(4)
    assert result.outcome == Outcome.SWITCHED
    assert result.data_set == pair
    assert proxy.loaded_to(address) == result.container_receiving_visitors
    assert len(positions) == 1
    assert lead_rows == ["last legacy lead", "lead written just before public failure"]
    assert any(part.state == InstanceState.RUNNING for part in proxy.host.background_services.values())
    repaired = False
    with pytest.raises(NeedsOperator, match="fixture public failure"):
        attempt(5)
    assert proxy.loaded_to(address) == BACK_SOON
    assert all(part.state == STOPPED for part in proxy.host.background_services.values())
    repaired = True
    assert attempt(6).data_set == pair


def change_closed_site(monkeypatch: pytest.MonkeyPatch, proxy: PretendProxy, winner: RunningInstance, fault: str) -> None:
    host = proxy.host
    if fault == "wrong image":
        host.instances[winner.container] = winner.model_copy(update={"other_image": "unexpected"})
    elif fault == "unknown writer":
        host.instances["other"] = winner.model_copy(
            update={"container": "other", "state": InstanceState.RUNNING, "generation": None}
        )
    elif fault == "restarting":
        host.change_part(winner.container, InstanceState.RESTARTING)
    elif fault == "gate changed":
        monkeypatch.setattr(proxy.gate, "verdict", Mock(return_value=GateAnswer(Verdict.NONE)))
    elif fault == "storage missing":
        host.change_data_set(winner.product, "production", str(winner.data_set), storage_ready=False)


@pytest.mark.parametrize(
    ("fault", "kind", "answer"),
    [
        (fault, "release", PageState.WRONG)
        for fault in ("wrong image", "unknown writer", "gate changed", "late refusal", "storage missing", "restarting")
    ]
    + [
        ("none", kind, answer)
        for kind in ("release", "hotfix", "rollback")
        for answer in (PageState.WRONG, PageState.DOWN, PageState.REDIRECTED)
    ],
)
def test_only_the_committed_web_can_reopen_on_the_database_that_took_a_write(
    monkeypatch: pytest.MonkeyPatch, fault: str, kind: str, answer: PageState
) -> None:
    facts = TK.model_dump(mode="json")
    facts["odoo"]["production_jobs"] = {}
    product = Product.model_validate(facts)
    target = BUILD_B.model_copy(
        update={"lane": "production", "settings_revision": product.settings_revision, "public_host": "new.example.invalid"}
    )
    lanes, proxy, old = serving(BUILD_A.model_copy(update={"lane": "production"}), product=product)
    mount_release_overlays(monkeypatch, proxy)
    host, address = proxy.host, web_address_of(target.product, target.lane)
    previous = host.instances[old]
    before = proxy.why_web_address_fails
    writes: list[str] = []

    def public(site: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        if container in (old, BACK_SOON):
            if container == BACK_SOON and writes and fault == "late refusal":
                monkeypatch.setattr(proxy.gate, "verdict", Mock(return_value=GateAnswer(Verdict.NONE)))
            return before(site, container, port, health_path)
        assert proxy.loaded_to(address) == container
        assert all(job.state == STOPPED for job in host.background_services.values())
        writes.append(container)
        return PageFailure(answer, answer.value, container if answer == PageState.WRONG else None)

    def changed(_position: str) -> None:
        reason = "Written after switch"
        raise NeedsOperator(reason)

    def release(attempt: int) -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            attempt,
            first(attempt),
            backup=(1, lambda _: None),
            original=product,
            original_instance=host.instances[old],
            previous_public_host=None,
            requested_rollback=kind == "rollback",
            replacing_unhealthy=kind == "hotfix",
            placed_data=str(previous.data_set) if attempt > 1 else "",
            writes=ReleaseWriteCheck(lambda _: None, changed),
        )

    monkeypatch.setattr(proxy, "why_web_address_fails", public)
    with pytest.raises(NeedsOperator, match="Written after switch"):
        release(1)
    winner = host.instances[writes[0]]
    assert winner.data_set == previous.data_set
    assert winner.state == STOPPED
    assert proxy.loaded_to(address) == BACK_SOON
    host.actions.clear()
    change_closed_site(monkeypatch, proxy, winner, fault)
    with pytest.raises(NeedsOperator):
        release(2)
    assert proxy.loaded_to(address) == BACK_SOON
    if fault == "late refusal":
        assert f"start {winner.container}" in host.actions
        assert proxy.written[address] == BACK_SOON
        return
    if fault not in ("none", "restarting"):
        assert not host.actions
        return
    assert host.instances[winner.container].state == STOPPED
    assert f"start {winner.container}" in host.actions
    monkeypatch.setattr(proxy, "why_web_address_fails", before)
    with patch.object(host, "site_lane_said_by", return_value=None):
        assert release(3).outcome == Outcome.SWITCHED
    assert proxy.loaded_to(address) == winner.container
    assert proxy.read().route_of(address).public_host == target.public_host
    assert host.instances[winner.container].data_set == previous.data_set
    assert [job.instance for job in host.background_services.values() if job.state != STOPPED] == [winner.container]
    assert f"start {old}" not in host.actions
    assert not any(action.startswith(("clone ", "update ", "start database ")) for action in host.actions)


def with_jobs(kind: str) -> Product:
    if kind == "website":
        return WITH_DATA
    facts = TK.model_dump(mode="json")
    facts["odoo"]["production_jobs"] = {}
    return Product.model_validate(facts)


@pytest.mark.parametrize("kind", ["Odoo", "website"])
@pytest.mark.parametrize("failure", ["refusal", "early exit"])
@pytest.mark.parametrize("follow_up", ["retry", "new build", "rollback"])
def test_a_jobs_failure_keeps_the_site_open_and_leaves_the_next_move_possible(
    monkeypatch: pytest.MonkeyPatch, kind: str, failure: str, follow_up: str
) -> None:
    product = with_jobs(kind)
    current = BUILD_A.model_copy(update={"lane": "production", "settings_revision": product.settings_revision})
    target = current.model_copy(update={"build": BUILD_B.build})
    lanes, proxy, old = serving(current, product=product)
    mount_release_overlays(monkeypatch, proxy)
    host = proxy.host
    previous = host.instances[old]
    start = Mock(wraps=host.start_background_service)
    monkeypatch.setattr(host, "start_background_service", start)
    if failure == "refusal":
        start.side_effect = ContainerHostRefused
    else:
        host.background_services_that_stop.add(target.build)
    writes = ReleaseWriteCheck(lambda _: None, lambda _: pytest.fail("The current data must stay in use."))
    checks = Mock()
    failed = lanes.move_with_backup(
        target, GENERATION, 1, first(), backup=(1, checks), original=product, original_instance=previous, writes=writes
    )
    winner = proxy.loaded_to(failed.web_address)
    assert failed.outcome is Outcome.BACKGROUND_SERVICE_FAILED
    assert host.instances[winner].state == InstanceState.RUNNING
    assert list(host.instances) == [winner]
    assert not host.background_services
    start.assert_called_once()
    assert previous.data_set
    start.reset_mock()
    checks.reset_mock()
    start.side_effect = None
    host.background_services_that_stop.clear()
    retry = follow_up == "retry"
    if retry:
        active = host.instances[winner]
        host.instances[winner] = active.model_copy(update={"settings_revision": "other"})
        with pytest.raises(NeedsOperator):
            lanes.move_with_backup(target, GENERATION, 2, first(2), backup=(1, checks), placed_data=previous.data_set)
        start.assert_not_called()
        assert proxy.loaded_to(failed.web_address) == winner
        host.instances[winner] = active
        detach_live_bridge(host, winner)
        with monkeypatch.context() as refused:
            refused.setattr(host, "connect_live", Mock(side_effect=ContainerHostRefused("Bridge refused")))
            failed_retry = lanes.move_with_backup(target, GENERATION, 3, first(3), backup=(1, checks), placed_data=previous.data_set)
            assert failed_retry.outcome is Outcome.BACKGROUND_SERVICE_FAILED
            assert proxy.loaded_to(failed.web_address) == winner
            start.assert_not_called()
    generation = GENERATION if retry else "next-release"
    attempt = 4 if retry else 1
    answer = lanes.move_with_backup(
        target if retry else current,
        generation,
        attempt,
        replace(first(attempt), generation=generation),
        backup=(1, checks),
        original=product,
        original_instance=None if retry else host.instances[winner],
        placed_data=previous.data_set if retry else "",
        requested_rollback=follow_up == "rollback",
        writes=writes,
    )
    assert answer.outcome is Outcome.SWITCHED
    assert answer.data_set == previous.data_set
    web = proxy.loaded_to(failed.web_address)
    assert (web == winner) == retry
    assert checks.called != retry
    [jobs] = host.background_services.values()
    assert jobs.instance == answer.container_receiving_visitors == web
    assert jobs.state == InstanceState.RUNNING
    assert live_network(web) in jobs.networks
    assert live_network(web) in host.instances[web].networks
    start.assert_called_once()


@pytest.mark.parametrize("jobs", [True, False])
def test_public_failure_after_retiring_the_predecessor_keeps_the_only_site(monkeypatch: pytest.MonkeyPatch, *, jobs: bool) -> None:
    facts = TK.model_dump(mode="json")
    if jobs:
        facts["odoo"]["production_jobs"] = {}
    product = Product.model_validate(facts)
    lanes, proxy, old = serving(BUILD_A.model_copy(update={"lane": "production"}), product=product)
    mount_release_overlays(monkeypatch, proxy)
    host = proxy.host
    previous = host.instances[old]
    target = BUILD_B.model_copy(update={"lane": "production", "settings_revision": product.settings_revision})
    address = web_address_of(target.product, "production")
    public = proxy.why_web_address_fails

    def late(site: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        if old not in host.instances and container != BACK_SOON:
            return PageFailure(PageState.DOWN, "Site stopped answering after cleanup")
        return public(site, container, port, health_path)

    monkeypatch.setattr("launchplane.act.time.sleep", Mock())
    monkeypatch.setattr(proxy, "why_web_address_fails", late)
    with patch.object(host, "start_background_service", side_effect=ContainerHostRefused), pytest.raises(ReleaseRecoveryWaiting):
        lanes.move_with_backup(
            target,
            GENERATION,
            1,
            first(),
            backup=(1, Mock()),
            original=product,
            original_instance=previous,
            writes=ReleaseWriteCheck(lambda _: None, lambda _: pytest.fail("There is no predecessor to return to.")),
        )
    [winner] = host.instances.values()
    assert winner.container == proxy.loaded_to(address)
    assert winner.generation == GENERATION
    assert winner.state == InstanceState.RUNNING
    with pytest.raises(ReleaseRecoveryWaiting):
        lanes.move_with_backup(target, GENERATION, 2, first(2), backup=(1, Mock()), placed_data=str(winner.data_set))
    assert proxy.loaded_to(address) == winner.container
    monkeypatch.setattr(proxy, "why_web_address_fails", public)
    resumed = lanes.move_with_backup(target, GENERATION, 3, first(3), backup=(1, Mock()), placed_data=str(winner.data_set))
    assert resumed.outcome == Outcome.SWITCHED
    assert resumed.container_receiving_visitors == winner.container


def test_a_takeover_cannot_pass_a_check_weaker_than_its_next_release(monkeypatch: pytest.MonkeyPatch) -> None:
    odoo = TK.odoo
    assert odoo is not None
    lanes, proxy, target = loaded_takeover()
    reach = proxy.check_instance
    asked: set[str] = set()

    def record_check(container: str, health_path: str, command: Sequence[str] = (), port: int = 80, **start: bool) -> None:
        asked.add(command[2].partition("<<'CHECK'\n")[2])
        reach(container, health_path, command, port, **start)

    monkeypatch.setattr(proxy, "check_instance", record_check)
    result = lanes.move_with_backup(
        target,
        GENERATION,
        1,
        first(),
        backup=(1, lambda _: None),
        first_production=True,
        placed_data=ADOPTED_PAIR,
        writes=ReleaseWriteCheck(lambda _position: None, lambda _: pytest.fail("The old site cannot resume.")),
    )
    assert result.outcome is Outcome.SWITCHED
    assert result.container_receiving_visitors in proxy.host.lane_reads
    assert asked == {odoo.check[2].partition("<<'CHECK'\n")[2]}


@pytest.mark.parametrize("kind", ["Odoo", "website"])
def test_public_failure_cannot_start_candidate_jobs_and_reopens_the_original_jobs(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    product = with_jobs(kind)
    target = BUILD_A.model_copy(update={"lane": "production", "settings_revision": product.settings_revision})
    lanes, proxy, old = serving(target, product=product)
    mount_release_overlays(monkeypatch, proxy)
    address = web_address_of(target.product, target.lane)
    old_web = proxy.host.instances[old]
    [old_jobs] = proxy.host.background_services
    original_check = proxy.why_web_address_fails
    checked_candidates: list[str] = []
    reopening_probes: list[str] = []

    def public_check(site: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        if container != old:
            checked_candidates.append(container)
            assert all(part.state is STOPPED for part in proxy.host.background_services.values())
            return PageFailure(PageState.DOWN, "fixture public failure")
        jobs = proxy.host.background_services.get(old_jobs)
        if checked_candidates and jobs is not None and jobs.state is STOPPED:
            assert proxy.loaded_to(address) == old
            if not reopening_probes:
                reopening_probes.append(container)
                return PageFailure(PageState.DOWN, "fixture brief interruption while reopening")
        return original_check(site, container, port, health_path)

    monkeypatch.setattr(proxy, "why_web_address_fails", public_check)

    def release(attempt: int) -> steps.MoveResult:
        return lanes.move_with_backup(
            BUILD_B.model_copy(update={"lane": "production", "settings_revision": product.settings_revision}),
            GENERATION,
            attempt,
            first(attempt),
            backup=(1, lambda _step: None),
            original=product,
            original_instance=old_web,
            writes=ReleaseWriteCheck(lambda _position: None, lambda _position: None),
        )

    result = release(1)
    assert reopening_probes == [old]

    assert checked_candidates and result.outcome is Outcome.PUBLIC_CHECK_FAILED
    assert proxy.loaded_to(address) == old
    assert list(proxy.host.background_services) == [old_jobs]
    assert proxy.host.background_services[old_jobs].state is InstanceState.RUNNING


def test_a_website_without_a_database_goes_back_with_its_own_job_running(monkeypatch: pytest.MonkeyPatch) -> None:
    product = WITH_DATA.model_copy(update={"database": None})
    current = BUILD_A.model_copy(update={"lane": "production", "settings_revision": product.settings_revision})
    lanes, proxy, old = serving(current, product=product)
    host, public = proxy.host, proxy.why_web_address_fails
    [old_job] = host.background_services

    def only_the_old_site_answers(site: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        return public(site, container, port, health_path) if container == old else PageFailure(PageState.DOWN, "fixture failure")

    monkeypatch.setattr(proxy, "why_web_address_fails", only_the_old_site_answers)
    result = lanes.move_with_backup(
        current.model_copy(update={"build": BUILD_B.build}),
        GENERATION,
        1,
        first(),
        backup=(1, Mock()),
        original=product,
        original_instance=host.instances[old],
    )
    assert result.outcome is Outcome.PUBLIC_CHECK_FAILED
    assert proxy.loaded_to(result.web_address) == old
    assert {name: job.state for name, job in host.background_services.items()} == {old_job: InstanceState.RUNNING}


@pytest.mark.parametrize("outage", [False, True])
def test_public_failure_after_jobs_start_rechecks_and_never_rolls_back(monkeypatch: pytest.MonkeyPatch, outage: bool) -> None:
    facts = TK.model_dump(mode="json")
    facts["odoo"]["production_jobs"] = {}
    product = Product.model_validate(facts)
    target = BUILD_A.model_copy(update={"lane": "production"})
    lanes, proxy, old = serving(target, product=product)
    mount_release_overlays(monkeypatch, proxy)
    address = web_address_of(target.product, target.lane)
    original = proxy.host.instances[old]
    check = proxy.why_web_address_fails
    flaky: list[str] = []
    proxy.host.background_services.clear()

    def public_check(site: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        if (
            container != old
            and (not flaky or outage)
            and any(job.instance == container for job in proxy.host.background_services.values())
        ):
            flaky.append(container)
            return PageFailure(PageState.DOWN, "fixture public failure")
        return check(site, container, port, health_path)

    monkeypatch.setattr(proxy, "why_web_address_fails", public_check)

    def release(attempt: int) -> steps.MoveResult:
        return lanes.move_with_backup(
            BUILD_B.model_copy(update={"lane": "production", "settings_revision": product.settings_revision}),
            GENERATION,
            attempt,
            first(attempt),
            backup=(1, lambda _step: None),
            original=product,
            original_instance=original,
            writes=ReleaseWriteCheck(lambda _position: None, lambda _: pytest.fail("The release must keep current data.")),
        )

    if outage:
        with pytest.raises(ReleaseRecoveryWaiting):
            release(1)
        monkeypatch.setattr(proxy, "why_web_address_fails", check)
    assert release(2 if outage else 1).outcome is Outcome.SWITCHED
    assert set(flaky) == {proxy.loaded_to(address)}
    [jobs] = proxy.host.background_services.values()
    assert jobs.instance == proxy.loaded_to(address)
    assert jobs.state is InstanceState.RUNNING


@pytest.mark.parametrize("fault", ["brief", "header", "slow", "jobs", "stateless"])
def test_uncertain_public_check_keeps_the_winner_and_retries_without_another_switch(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    facts = TK.model_dump(mode="json")
    facts["odoo"]["production_jobs"] = {}
    product = Product() if fault == "stateless" else Product.model_validate(facts)
    initial = BUILD_A.model_copy(update={"lane": "production", "run": product.run, "settings_revision": product.settings_revision})
    target = initial.model_copy(update={"build": BUILD_B.build})
    lanes, proxy, old = serving(initial, product=product)
    mount_release_overlays(monkeypatch, proxy)
    host, address = proxy.host, web_address_of(target.product, target.lane)
    previous = host.instances[old]
    normal = proxy.why_web_address_fails
    seen: list[str] = []
    brief_failures = 2
    monkeypatch.setattr("launchplane.act.time.sleep", Mock())

    def read(site: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        if container in (old, BACK_SOON) or (fault == "brief" and len(seen) == brief_failures):
            return normal(site, container, port, health_path)
        if fault == "jobs" and not any(job.instance == container for job in host.background_services.values()):
            return normal(site, container, port, health_path)
        assert proxy.loaded_to(site) == container
        seen.append(container)
        return PageFailure(PageState.UNREAD if fault == "slow" else PageState.NO_HEADER, "Cannot identify this response.")

    def release(attempt: int) -> steps.MoveResult:
        return lanes.move_with_backup(
            target,
            GENERATION,
            attempt,
            first(attempt),
            backup=(1, Mock()),
            original=product,
            original_instance=previous,
            placed_data=str(previous.data_set or "") if attempt > 1 else "",
            writes=ReleaseWriteCheck(lambda _: None, lambda _: pytest.fail("An uncertain read cannot authorize a rewind.")),
        )

    monkeypatch.setattr(proxy, "why_web_address_fails", read)
    if fault == "brief":
        result = release(1)
    else:
        for turn in (1, 2):
            with pytest.raises(ReleaseRecoveryWaiting):
                release(turn)
            assert proxy.loaded_to(address) == seen[0]
            assert host.instances[seen[0]].state is InstanceState.RUNNING
            assert any(job.instance == seen[0] for job in host.background_services.values()) == (fault == "jobs")
        monkeypatch.setattr(proxy, "why_web_address_fails", normal)
        result = release(3)
    assert result.outcome is Outcome.SWITCHED
    assert set(seen) == {proxy.loaded_to(address)}
    assert host.actions.count(f"route {seen[0]}") == 1
    assert list(host.instances) == [seen[0]]
    assert host.instances[seen[0]].data_set == previous.data_set
    if product.odoo:
        [jobs] = host.background_services.values()
        assert jobs.instance == seen[0]
