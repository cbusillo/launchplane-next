from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from hmac import compare_digest
from pathlib import Path
from typing import override

from pydantic import TypeAdapter

from launchplane.act import (
    ROUTES_ONLY,
    Cancelled,
    HostBackupWaiting,
    Lanes,
    NeedsOperator,
    OutsideWriterWaiting,
    RefreshWaiting,
    ReleaseWriteCheck,
    Scope,
    Stopped,
    Take,
    Waiting,
    settle,
)
from launchplane.backup import BackupFacts, Snapshot
from launchplane.bot_handoff import (
    await_moved_backup,
    back_up_moved_state,
    folder_state,
    keep_moved_state,
    moved_state,
    stopped_files,
    take_outside_state,
)
from launchplane.container_host import BOT_STATE, ContainerHost
from launchplane.control_release import is_control
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, ReplicaDamaged
from launchplane.gate import Answer
from launchplane.guest_backup import GuestBackup, GuestBackupError, GuestBackupTaskFailed, GuestSnapshotPending
from launchplane.host_backup import BackupRefusal
from launchplane.instance import (
    BACK_SOON,
    FirstStartState,
    InstanceState,
    LaneBuild,
    LaneReading,
    LaneRoute,
    PageState,
    RunningInstance,
    Unread,
    Verdict,
    data_volume_name,
    production_bot_volume,
    web_address_of,
)
from launchplane.judge import Judgement, Work, serving_data_set
from launchplane.maintenance import next_to_stop
from launchplane.odoo import DestinationCheck
from launchplane.plan import Step, StepBack, decide_retire, own_part_step, put_back_or_what_is_left
from launchplane.product import MissingProductRegistration, Product, ProductError
from launchplane.proxy import TraefikProxy
from launchplane.record import Asked, Interrupted, Refused, Request
from launchplane.refreshing import Decision
from launchplane.refreshing import decide as decide_refresh
from launchplane.steps import (
    Action,
    Cancel,
    CannotPutBack,
    DeleteDataSet,
    Done,
    EditRoute,
    FreshNames,
    Initialize,
    MaintenanceResult,
    MoveResult,
    Outcome,
    PutBack,
    RestoreDataSet,
    RetireResult,
    SavePreviewSource,
    SetAside,
    Switch,
    Update,
    UpdateRefused,
    VerifyReleaseBackup,
)
from launchplane.steps import Event as HostEvent
from launchplane.telling import NOBODY, TO_PUT_BACK, Witness

from .backup_work import ProductionStorage, clear_unpublished_copy, current_production
from .backups import (
    AcceptedRelease,
    FirstProductionInvitation,
    InvitationBackup,
    ReleaseInvitation,
    WebsiteInvitation,
    tested_backup,
)
from .reports import PRELAUNCH
from .requests import PREVIEW, MoveRequest, records, with_history
from .store import RequestStore, is_bot_release, retirement_source


class InvitationRefresh(RefreshWaiting):
    def __init__(self, asked: Asked) -> None:
        super().__init__("Testing needs a verified backup restore before its invitation.", "Lane worker")
        self.asked = asked


def no_production_data(testing: LaneReading, witness: Witness) -> MoveResult:
    active = testing.active
    witness.tell("check for production data · Prelaunch production has no data to restore.", None)
    return MoveResult(
        product=testing.product,
        lane=testing.lane,
        build=(active.build if active else None) or "",
        web_address=testing.web_address,
        outcome=Outcome.UNCHANGED,
        container_receiving_visitors=active.container if active else None,
        data_set=active.data_set if active else None,
    )


def release_backup_check(
    check: Callable[[], None], record_wait: Callable[[BackupRefusal], None], *, checked: bool = False
) -> Callable[..., None]:

    def check_once(*, before_close: bool = False) -> None:
        nonlocal checked
        if checked:
            return
        try:
            check()
        except (GuestBackupTaskFailed, RefreshWaiting) as error:
            if before_close:
                if isinstance(error, GuestBackupTaskFailed):
                    raise Stopped(str(error)) from error
                raise
            defer = HostBackupWaiting(BackupRefusal.UNREAD)
            record_wait(defer.refusal)
            raise defer from error
        checked = True

    return check_once


def retirement_step(lane: LaneReading, data: str | None, step: Step[RetireResult] | StepBack) -> Step[RetireResult] | StepBack:
    pair = lane.data_set(data)
    if any(not item.set_aside and item != pair and not item.is_offline_release_copy(data) for item in lane.data_sets):
        raise Stopped("Production has other data. Check which copy to keep.")
    if not data:
        return step
    if not pair or not isinstance(pair.generation, str) or pair.initializer or pair.other_generations:
        raise Stopped("Confirm the production data set before retiring it.")
    result = step.answer if isinstance(step, Done) and isinstance(step.answer, RetireResult) else None
    if not pair.set_aside and (result or isinstance(step, Initialize)):
        return next_to_stop(lane) or SetAside(data, pair.generation)
    if result:
        result.set_aside_generation = pair.generation
    return step


def removed_production_route(row: MoveRequest) -> bool:
    attempts = records(row.env, MoveRequest).search(
        [("retire_release_id", "=", row["retire_release_id"].id), ("host_id", "=", row["host_id"].id)]
    )
    return any(
        line.action is not None and line.action.to is None and (line.is_own or (attempt.ids == row.ids and line.has_no_answer))
        for attempt in attempts
        for line in with_history(attempt).events
    )


class BedLanes(Lanes):
    def __init__(self, host: ContainerHost, proxy: TraefikProxy, store: RequestStore) -> None:
        super().__init__(host, proxy, store.product, read_move_product=store.product_for_move)
        self.store = store
        self.scratch = host

    @contextmanager
    def retirement_permission(self, name: str, generation: str) -> Generator[tuple[MoveRequest, MoveRequest]]:
        try:
            with self.store.transaction() as env:
                row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
                if not row or row.work != Work.RETIRE or not row["retire_release_id"] or row.delete_data_set:
                    raise Refused("A Director retirement request is required.")
                registered = self.store.registration(env, name, row["product_id"].id)
                original = retirement_source(registered, row["retire_release_id"].id, row["asked_by_id"].id, row)
                if row["host_id"].id != self.store.host_id or row["host_id"] != original["lane_id"]["host_id"]:
                    raise Refused("Production changed hosts. Confirm the current release.")
                yield original, row
        except Refused as error:
            raise Stopped(str(error)) from error

    def retire(self, product: str, lane: str, delete_data_set: str | None = None, witness: Witness = NOBODY) -> RetireResult:
        if lane != "production":
            return super().retire(product, lane, delete_data_set, witness)
        if delete_data_set is not None:
            raise Stopped("Production retirement always keeps the data.")
        with self.retirement_permission(product, witness.generation) as (original, row):
            registration = original["product_id"].id
            bot = is_bot_release(original)
            data = None if bot else self.store.checked_data(original)
            expected = original.generation or "", original.build or "", data
            removed = removed_production_route(row)
        read, judge = self.judging(product, lane, self.store.product(product), Work.RETIRE)
        before = read()
        if before.route.file is None and not removed:
            raise Stopped("The production route could not be confirmed.")
        if bot:
            self.confirm_returned_bot(before, expected)
        elif before.route.file is not None:
            self.confirm_rehearsal(before, expected, registration, witness)

        def decide(judged: Judgement, done: tuple[HostEvent, ...], cancel: Cancel | None) -> Step[RetireResult] | StepBack:
            current = judged.lane
            if bot and any(part.state is not InstanceState.STOPPED for part in (*current.instances, *current.background_services)):
                raise Stopped("Confirm every production bot container has stopped before retirement.")
            if current.route.file is not None and current.route.installed != before.route.installed:
                raise Stopped("The production route changed before retirement.")
            step = decide_retire(judged, None, done, cancel)
            return retirement_step(current, data, step)

        return settle(read, judge, decide, partial(self.take_retirement, before, bot), witness)

    def confirm_rehearsal(
        self, lane: LaneReading, expected: tuple[str, str, str | None], registration: int, witness: Witness
    ) -> None:
        active = lane.active
        if not active or active.other_image or (active.generation, active.build, active.data_set) != expected:
            raise Stopped("Production does not match the Prelaunch release being retired.")
        if active.data_set:
            self.require_retirement_copy(registration, active, lane, witness)

    def confirm_returned_bot(self, lane: LaneReading, expected: tuple[str, str, str | None]) -> None:
        if not self.scratch.is_returned(lane.product):
            raise Stopped("Confirm the production bot was returned to its outside writer.")
        if lane.route.file is None:
            return
        active = next((part for part in lane.instances if part.container == lane.route.written), None)
        if (
            not active
            or active.other_image
            or (active.generation, active.build, active.data_set) != expected
            or not lane.route.private
        ):
            raise Stopped("Production does not match the private bot release being retired.")
        volume = production_bot_volume(lane.product)
        if not any(mount.path == BOT_STATE and mount.source == volume for mount in active.mounts):
            raise Stopped("Confirm the production state volume of the bot being retired.")

    def take_retirement(self, lane: LaneReading, bot: bool, action: Action, by: Witness) -> HostEvent:
        if isinstance(action, SetAside):
            self.scratch.mark_set_aside(lane.product, lane.lane, action.data_set, action.generation)
            return action
        if not isinstance(action, EditRoute):
            return self.take(action, by)
        from .preview_idle import confirm_quiet_production

        if not bot:
            confirm_quiet_production(self.scratch, lane)
        with self.retirement_permission(lane.product, by.generation):
            return self.take(action, by)

    def require_retirement_copy(self, registration: int, active: RunningInstance, lane: LaneReading, by: Witness) -> None:
        try:
            guest = self.scratch.open_guest_backup()
            if guest is None:
                raise Stopped("Connect the production PBS backup before retirement.")
            guest.bind_data_volume(self.scratch.lane_storage().filesystem())
            copies = [copy for copy in guest.checked_archives(registration) if copy.is_from_production(active)]
        except (GuestBackupError, ContainerHostError, OSError) as error:
            raise Stopped(f"Could not verify the production backup for retirement. {error}") from error
        for copy in copies:
            self.store.record_replica(registration, copy)
        if self.store.eligible_replica(registration, copies):
            return
        target = LaneBuild(
            product=lane.product, lane=lane.lane, build=active.build or "", settings_revision=active.settings_revision
        )
        try:
            self.require_guest_release_backup(guest, target, lane, active, registration, by)
        except GuestBackupTaskFailed as error:
            raise Stopped(str(error)) from error
        raise RefreshWaiting("Waiting for PBS to verify the retirement backup. Production still serves.", "Launchplane")

    def begin_maintenance(self, product: str, lane: str, witness: Witness = NOBODY) -> MaintenanceResult:
        from .preview_idle import confirm_idle_pause

        confirm_idle_pause(self.store, self.scratch, self.proxy, product, lane, witness)
        return super().begin_maintenance(product, lane, witness)

    def first_start_recorded(self, step: Initialize) -> bool:
        return self.store.first_start_recorded(step)

    def invitation_backup(
        self,
        product: str,
        build: str,
        at: datetime,
        *,
        defer: bool = False,
        testing: LaneReading | None = None,
        production: RunningInstance | None = None,
    ) -> InvitationBackup:
        registration = self.store.product_registration(product)
        if testing is None:
            testing = self.testing_for_invitation(product, build)
        proof, replicas = self.tested_proof(testing, registration, build, at, production=production)
        if proof is not None:
            return proof
        newest = self.store.eligible_replica(registration, replicas)
        needs_backup = newest is None or newest.needs_refresh_at(at)
        asked = Asked(product=product, lane="testing", work=Work.REFRESH, build=build if needs_backup else None)
        if defer:
            raise InvitationRefresh(asked)
        with self.store.transaction() as env:
            wait = self.store.invitation_refresh(env, asked, registration)
        raise RefreshWaiting(str(wait["waiting"]), str(wait["next_actor"]))

    # noinspection PytestFixtureUninjectedReferenceInspection
    def testing_for_invitation(
        self, product: str, build: str, *, stateless: bool = False, wait_for_start: bool = False
    ) -> LaneReading:
        testing = self.read(Scope(lane=(product, "testing"), web_addresses=True)).lane(product, "testing")
        data_set = serving_data_set(testing, stateless=stateless)
        if isinstance(data_set, Unread):
            raise RefreshWaiting(str(data_set), "Testing operator")
        active = testing.active
        build_matches = active is not None and active.build == build and not active.other_image and (data_set is None) == stateless
        failure = testing.web_address_failure
        if failure and (failure.unconfirmed or (build_matches and wait_for_start and failure.state is PageState.DOWN)):
            raise RefreshWaiting(failure.why, "Testing operator")
        if not build_matches or failure:
            raise Stopped("The requested build must pass testing before its invitation.")
        return testing

    def testing_initialized(self, testing: LaneReading) -> bool:
        data_set = serving_data_set(testing)
        pair = testing.data_set(data_set) if isinstance(data_set, str) else None
        if pair is None or pair.set_aside or not (pair.first_start_generation or pair.copy_of):
            return False
        state = pair.first_start_state()
        if isinstance(state, Unread):
            raise RefreshWaiting(str(state), "Testing operator")
        if len(pair.databases) != 1 or pair.databases[0].accepts_connections is not True:
            raise RefreshWaiting("Waiting to read the testing database's first-start commit.", "Testing operator")
        if pair.first_start_generation:
            return pair.generation == pair.first_start_generation and state is FirstStartState.COMMITTED
        database = pair.databases[0]
        # Older intermediate copies can be retired. The commit in the serving database still names its first-start pair.
        return any(
            origin.first_start_generation
            and origin.generation == origin.first_start_generation
            and not origin.set_aside
            and self.scratch.first_start_committed(database.container, origin.data_set) is True
            for origin in testing.data_sets
        )

    def tested_proof(
        self, testing: LaneReading, registration: int, build: str, at: datetime, *, production: RunningInstance | None = None
    ) -> tuple[InvitationBackup | None, list[Snapshot]]:
        product, data_set = testing.product, serving_data_set(testing)
        if not isinstance(data_set, str):
            raise Stopped("The testing data set could not be identified.")
        storage = self.scratch.lane_storage()
        origin = storage.restored_snapshot(data_set)
        production = production or self.production_for_testing(product)
        replicas = [origin] if origin is not None and origin.is_from_production(production) else []
        verified = self.store.verified_replicas(registration, replicas)
        if (replica := tested_backup(verified, build, data_set, at)) and origin is not None and replica.matches(origin):
            return InvitationBackup(registration, product, build, data_set, replica, at), replicas
        return None, replicas

    @contextmanager
    def production_pbs(self, product: str) -> Generator[GuestBackup]:
        source = ProductionStorage.for_product(self.store, product)
        if source is None:
            raise RefreshWaiting("Connect the production LXC and its PBS backup storage.", "Storage operator")
        if source.address == self.scratch.address:
            raise RefreshWaiting("Testing and production need separate writable LXC storage.", "Storage operator")
        with source.open(self.scratch) as host:
            try:
                self.require_separate_production(host)
                guest = host.open_guest_backup()
                if guest is None:
                    raise RefreshWaiting("The production LXC has no PBS binding in the executor.", "Storage operator")
                guest.bind_data_volume(host.lane_storage().filesystem())
            except (GuestBackupError, ContainerHostError, OSError) as error:
                raise RefreshWaiting(str(error), "Storage operator") from error
            try:
                yield guest
            except GuestBackupError as error:
                raise RefreshWaiting(str(error), "Storage operator") from error

    def require_separate_production(self, host: ContainerHost) -> None:
        info = TypeAdapter(dict[str, object])
        production_id = info.validate_python(host.system_information()).get("ID")
        testing_id = info.validate_python(self.scratch.system_information()).get("ID")
        if not production_id or not testing_id or production_id == testing_id:
            raise RefreshWaiting("Testing and production must identify separate Docker hosts.", "Storage operator")

    def production_for_testing(self, product: str) -> RunningInstance:
        connection = ProductionStorage.for_product(self.store, product)
        if connection is None:
            raise RefreshWaiting("Connect the production host to confirm the testing data source.", "Storage operator")
        with connection.open(self.scratch, reading=True) as host:
            lane = (
                Lanes(host, connection.proxy(host), self.store.product)
                .read(Scope(lane=(product, "production"), storage=False))
                .lane(product, "production")
            )
            serving = current_production(lane)
            if not serving.settings_revision or not serving.data_set:
                raise RefreshWaiting("The production data source could not be confirmed.", "Production operator")
            return serving

    def release_lanes(
        self,
        name: str,
        description: Product,
        source: ContainerHost,
        proxy: TraefikProxy,
        *,
        first: bool = False,
        announced: bool = False,
        taking_over: bool = True,
        moved: BackupFacts | None = None,
    ) -> Lanes:
        if description.single_instance and source is not self.scratch:
            raise Stopped("A bot's production lane must stay on the host of its testing lane.")
        folder = (
            self.outside_folder(source, name, announced=announced, needed=taking_over)
            if first and description.single_instance
            else None
        )
        return Lanes(
            source,
            proxy,
            lambda _product: description,
            outside=None if folder is None else partial(take_outside_state, folder, source, keep=self.keeping(source, moved)),
        )

    @staticmethod
    def keeping(source: ContainerHost, moved: BackupFacts | None) -> Callable[[], None]:
        return (lambda: None) if moved is None else partial(keep_moved_state, source, moved)

    # A bot's first production release takes over a writer outside Launchplane, so its state arrives during the release.
    @staticmethod
    def moved_state_of(target: LaneBuild, accepted: AcceptedRelease, witness: Witness) -> BackupFacts | None:
        description = accepted.description
        if not (accepted.first_production and description.single_instance):
            return None
        taken = target.model_copy(update={"settings_revision": description.settings_revision})
        return moved_state(taken, accepted.invitation.registration, witness.generation)

    # Before the ready notice nothing has started, so a refused release ends here instead of waiting for the folder.
    def end_refused_takeover(self, accepted: AcceptedRelease, generation: str) -> None:
        if accepted.first_production and accepted.description.single_instance:
            self.require_release_close(self.store.release_permission(generation))

    # Without the folder Launchplane cannot know whether a writer outside it still holds the bot's token.
    # A release that placed its files or is cancelled has no writer left to take over. Both stay true once set; a held
    # release can be released again at any moment, so it keeps waiting for the folder.
    @staticmethod
    def outside_folder(source: ContainerHost, name: str, *, announced: bool, needed: bool = True) -> Path | None:
        folder = source.outside_writer(name)
        try:
            if folder_state(folder):
                return folder
        except OutsideWriterWaiting:
            if needed:
                raise
        if not needed:
            return None
        if announced:
            raise OutsideWriterWaiting(
                "The outside-writer folder is gone after the ready notice. Put it back so the release can continue."
            )
        raise OutsideWriterWaiting(
            "Make the empty outside-writer folder beside production in this product's production settings. "
            "A single-instance bot's first production release takes over from the writer that runs it now."
        )

    # After the ready notice only the operator's folder can change. Its backup check already passed in this request.
    # A refused or held release takes the full path, which decides whether it ends or waits.
    def check_outside_folder(self, name: str, witness: Witness) -> None:
        if self.store.release_permission(witness.generation) is not None:
            return
        if (folder := self.outside_folder(self.scratch, name, announced=True)) is not None:
            stopped_files(folder / "stopped", witness, earlier=False)

    # Once the gate switched to the moved bot, a retry only waits for its state's PBS backup and never runs the move again.
    def moved_backup_only(self, target: LaneBuild, accepted: AcceptedRelease, witness: Witness) -> MoveResult | None:
        moved = self.moved_state_of(target, accepted, witness)
        if moved is None or not witness.outside_placed:
            return None
        connection = ProductionStorage.for_product(self.store, target.product)
        if connection is None:
            raise Stopped("Connect the production backup source before checking the moved bot's backup.")
        with connection.open(self.scratch) as source:
            lanes = Lanes(source, connection.proxy(source), self.store.product)
            address = web_address_of(target.product, target.lane)
            if self.release_route(lanes, address, witness.generation, first=True)[1] is not Verdict.COMMITTED:
                return None
            lane = lanes.read(Scope(lane=(target.product, target.lane), storage=False)).lane(target.product, target.lane)
            return await_moved_backup(source, moved, lane, witness)

    def check_release_proof(self, target: LaneBuild, proof: ReleaseInvitation) -> None:
        if (
            target.lane != "production"
            or target.product != proof.product
            or target.build != proof.build
            or self.store.product_registration(target.product) != proof.registration
        ):
            raise Stopped("The backup proof belongs to a different release.")

    def accepted_move(
        self,
        target: LaneBuild,
        accepted: AcceptedRelease,
        witness: Witness,
    ) -> MoveResult:
        proof = accepted.invitation
        self.check_release_proof(target, proof)
        announced = witness.outside_ready and not witness.outside_placed and not witness.cancel_asked()
        if announced:
            self.check_outside_folder(target.product, witness)
        connection = ProductionStorage.for_product(self.store, target.product)
        if connection is None:
            raise Stopped("Connect the production backup source before starting this release.")
        first = accepted.first_production
        first_remainders: frozenset[str] = self.store.ended_first_releases(proof.registration) if first else frozenset()
        taking_over = not witness.outside_placed and not witness.cancel_asked()
        if taking_over and not announced:
            self.end_refused_takeover(accepted, witness.generation)
        with connection.open(self.scratch) as source:
            description = accepted.description
            proxy = replace(connection.proxy(source), prelaunch=accepted.prelaunch, first_live_release=accepted.first_live_release)
            moved = self.moved_state_of(target, accepted, witness)
            production = self.release_lanes(
                target.product,
                description,
                source,
                proxy,
                first=first,
                announced=announced,
                taking_over=taking_over,
                moved=moved,
            )
            address = web_address_of(target.product, target.lane)
            route, verdict = self.release_route(production, address, witness.generation, first=first)
            lane = production.read(Scope(lane=(target.product, target.lane), storage=False)).lane(target.product, target.lane)
            serving, writes = self.original_release_instance(
                lane, route, verdict, witness, first_remainders=first_remainders if first else None
            )
            original = self.store.released_product(serving, proof.registration) if serving else None
            description = (
                description.model_copy(update={"sizing": original.sizing})
                if original and serving and serving.build == target.build
                else description
            )
            candidate = target.model_copy(update={"published": True, "settings_revision": description.settings_revision})
            odoo_settings = bool(accepted.settings_change and description.odoo)
            destination_checks = self.odoo_destination_checks(
                source,
                candidate,
                description,
                original,
                required=description.odoo_bundle is not None and verdict != Verdict.COMMITTED and not witness.cancel_asked(),
            )

            wait, reopened = self.store.release_backup_wait(witness.generation)
            save_wait = partial(self.store.record_release_backup_wait, witness.attempt)
            capture = self.release_capture(witness, wait, reopened=reopened)
            owns_maintenance = self.owns_maintenance(route, witness)

            check_host_backup = release_backup_check(
                lambda: self.check_release_backup(
                    source,
                    candidate,
                    lane,
                    serving,
                    proof,
                    witness,
                    first=first,
                    first_database=first and description.database is not None,
                    shared_bot_host=description.single_instance,
                    capture=capture,
                    in_maintenance=owns_maintenance,
                ),
                save_wait,
                # The ready notice follows this request's passing check. Checking again after the outside writer stops
                # would lengthen the gap while no bot runs.
                checked=witness.outside_ready,
            )

            recovering = (wait if not reopened else None) or self.interrupted_backup_wait(route, verdict, witness, check_host_backup)
            if recovering is None and self.release_can_start(route, verdict, witness):
                proof = self.require_release_start(
                    accepted, serving, witness.generation, partial(check_host_backup, before_close=True)
                )

            def verify(action: VerifyReleaseBackup) -> None:
                self.verify_candidate_backup(action, proof, check_host_backup, odoo_settings=odoo_settings)
                if reopened and not action.switching:
                    save_wait(None)

            try:
                result = production.move_with_backup(
                    candidate,
                    witness.generation,
                    witness.attempt,
                    witness,
                    backup=(proof.registration, verify),
                    first_production=first,
                    first_remainders=first_remainders,
                    first_live_release=accepted.first_live_release,
                    check_host_backup=check_host_backup,
                    recover_backup=recovering,
                    backup_capture=capture,
                    save_deferral=save_wait,
                    release_reopening=partial(save_wait, discard_capture=True),
                    resume_backup=partial(save_wait, wait, resuming=True) if reopened else None,
                    original=original,
                    original_instance=(
                        serving
                        if serving is not None
                        and serving.build == accepted.baseline
                        and accepted.baseline_generation in (None, serving.generation)
                        else None
                    ),
                    writes=writes,
                    forward=partial(self.store.release_permission, witness.generation),
                    destination_checks=destination_checks,
                    settings_only=odoo_settings,
                )
            except HostBackupWaiting as error:
                if error.recovered:
                    restored = production.read(Scope(lane=(target.product, target.lane))).lane(target.product, target.lane)
                    witness.hold()
                    clear_unpublished_copy(source, restored, serving.container if serving else "", witness.generation)
                    save_wait(error.refusal, reopened=True)
                raise
            back_up_moved_state(source, moved, result, witness)
            return result

    @staticmethod
    def odoo_destination_checks(
        host: ContainerHost, target: LaneBuild, description: Product, previous: Product | None, *, required: bool
    ) -> dict[str, DestinationCheck]:
        if not required:
            return {}
        if previous is None or description.odoo is None:
            raise Stopped("Confirm the serving production settings before moving the private bundle.")
        old = host.odoo_private_values(target.model_copy(update={"run": previous.run}))
        new = host.odoo_private_values(target.model_copy(update={"run": description.run}))
        checks: dict[str, DestinationCheck] = {}
        for name, check in description.odoo.production_destinations.items():
            if compare_digest(old.get(name, b""), new.get(name, b"")):
                continue
            if check is None:
                raise Stopped(f"Declare a product-side read-only check for the production destination {name}.")
            checks[name] = check
        return checks

    def release_capture(self, witness: Witness, wait: BackupRefusal | None, *, reopened: bool) -> str | None:
        capture = self.store.release_backup_capture(witness.generation)
        if not reopened or capture is not None:
            return capture
        self.store.record_release_backup_wait(witness.attempt, wait, reopened=True, discard_capture=True)
        return self.store.release_backup_capture(witness.generation)

    def check_release_backup(
        self,
        source: ContainerHost,
        target: LaneBuild,
        lane: LaneReading,
        serving: RunningInstance | None,
        proof: ReleaseInvitation,
        witness: Witness,
        *,
        first: bool = False,
        first_database: bool = False,
        shared_bot_host: bool = False,
        capture: str | None = None,
        in_maintenance: bool = False,
    ) -> None:
        try:
            if isinstance(proof, InvitationBackup) and source.address == self.scratch.address:
                raise RefreshWaiting("Testing and production need separate writable LXC storage.", "Storage operator")
            if isinstance(proof, InvitationBackup) or (first and not shared_bot_host) or (serving and serving.data_set):
                self.require_separate_production(source)
            guest = source.open_guest_backup()
            if guest is not None and (first_database or (serving is not None and serving.data_set is not None)):
                guest.bind_data_volume(source.lane_storage().filesystem())
            elif guest is not None and shared_bot_host:
                guest.bind_folder(source.bot_state_folder(target.product))
        except (GuestBackupError, ContainerHostError, OSError) as error:
            raise RefreshWaiting(str(error), "Storage operator") from error
        self.require_guest_release_backup(
            guest, target, lane, serving, proof.registration, witness, first=first, capture=capture, in_maintenance=in_maintenance
        )

    def require_guest_release_backup(
        self,
        guest: GuestBackup | None,
        target: LaneBuild,
        lane: LaneReading,
        serving: RunningInstance | None,
        registration: int,
        witness: Witness,
        *,
        first: bool = False,
        capture: str | None = None,
        in_maintenance: bool = False,
    ) -> None:
        data = lane.data_set(serving.data_set) if serving else None
        if not first and (
            serving is None or (data is None and serving.data_set is not None) or not serving.build or not serving.settings_revision
        ):
            raise Stopped("The serving build and its data could not be identified for the PBS backup.")
        facts = BackupFacts(
            product=target.product,
            lane=target.lane,
            data_set=data.data_set if data is not None else "",
            generation=witness.generation,
            build=(serving.build or "") if serving else "",
            settings_revision=(serving.settings_revision or "") if serving else "",
            files=data is not None and bool(data.files),
            registration=registration,
            release_build=target.build,
            release_settings=target.settings_revision,
            capture=capture,
        )
        site_state = "Production is closed." if first or in_maintenance else "Production still serves."
        try:
            if guest is None:
                raise RefreshWaiting("The release backup requires the Proxmox connection in the executor.", "Storage operator")
            task = self.store.release_backup_task(witness.generation)
            result = guest.check_backup(task, facts) if task else guest.start_backup(facts)
            if isinstance(result, str):
                self.store.record_release_backup_task(witness.attempt, result)
            if isinstance(result, Snapshot):
                self.check_release_storage(guest, facts, in_maintenance=in_maintenance, site_state=site_state)
        except GuestBackupTaskFailed:
            raise
        except (GuestBackupError, OSError) as error:
            raise RefreshWaiting(str(error), "Storage operator") from error
        if not isinstance(result, Snapshot):
            raise RefreshWaiting(f"The release is waiting for its PBS backup. {site_state}", "Launchplane")

    @staticmethod
    def check_release_storage(guest: GuestBackup, facts: BackupFacts, *, in_maintenance: bool, site_state: str) -> None:
        if facts.data_set and not in_maintenance and guest.heavy_tasks():
            raise RefreshWaiting(f"The release is waiting for storage jobs. {site_state}", "Launchplane")
        if not facts.data_set:
            name = facts.snapshot_name
            try:
                guest.check_snapshot(name, facts, guest.snapshot(name, facts, wait_for_storage=True))
            except GuestSnapshotPending as error:
                raise RefreshWaiting(str(error), "Launchplane") from error

    @staticmethod
    def interrupted_backup_wait(
        route: LaneRoute, verdict: Verdict, witness: Witness, check_host_backup: Callable[[], None]
    ) -> BackupRefusal | None:
        if verdict is Verdict.NONE and BedLanes.owns_maintenance(route, witness) and not witness.cancel_asked():
            try:
                check_host_backup()
            except HostBackupWaiting as error:
                return error.refusal
        return None

    @staticmethod
    def release_can_start(route: LaneRoute, verdict: Verdict, witness: Witness) -> bool:
        return verdict is Verdict.NONE and not BedLanes.owns_maintenance(route, witness) and not witness.cancel_asked()

    @staticmethod
    def owns_maintenance(route: LaneRoute, witness: Witness) -> bool:
        return route.in_maintenance and route.installed_by.partition(" ")[0] == witness.generation

    def original_release_instance(
        self,
        lane: LaneReading,
        route: LaneRoute,
        verdict: Verdict,
        witness: Witness,
        *,
        first_remainders: frozenset[str] | None = None,
    ) -> tuple[RunningInstance | None, ReleaseWriteCheck]:
        if first_remainders is not None:
            if verdict is Verdict.NONE and not lane.is_unopened(witness.generation, set_aside=first_remainders):
                raise Stopped("Production is no longer empty. Request a new Prelaunch release from its serving build.")
            return None, self.store.release_recovery(witness.generation)[1]
        active = lane.active
        original, writes = self.store.release_recovery(
            witness.generation, active.container if verdict is Verdict.NONE and active else None
        )
        serving = active
        if verdict is Verdict.COMMITTED or route.in_maintenance:
            candidates = [
                part
                for part in lane.instances
                if part.container == original and part.generation != witness.generation and not part.is_update
            ]
            serving = candidates[0] if len(candidates) == 1 else None
        if serving is None and verdict is not Verdict.COMMITTED and (route.in_maintenance or not witness.cancel_asked()):
            raise NeedsOperator("The original instance could not be identified for recovery.")
        return serving, writes

    def verify_candidate_backup(
        self, action: VerifyReleaseBackup, proof: ReleaseInvitation, check_host_backup: Callable[[], None], *, odoo_settings: bool
    ) -> None:
        if odoo_settings:
            check_host_backup()
        elif isinstance(proof, InvitationBackup):
            self.verify_release_testing(action, proof, check_host_backup)
        else:
            raise Stopped("The website release candidate has unexpected testing data.")

    def verify_release_testing(
        self, action: VerifyReleaseBackup, proof: InvitationBackup, check_host_backup: Callable[[], None]
    ) -> None:
        if not proof.snapshot.is_from_production(action.facts):
            raise Stopped("The checked testing data predates the production release. Refresh testing and request a new review.")
        if action.switching:
            self.require_tested_release(proof)
        else:
            check_host_backup()
            self.require_invitation_backup(proof)

    @staticmethod
    def release_route(production: Lanes, address: str, generation: str, *, first: bool = False) -> tuple[LaneRoute, Verdict]:
        route = production.read(ROUTES_ONLY).proxy.route_of(address)
        if not route.proxy_runs:
            if first and route.file is None and route.loaded is None:
                return route, Verdict.NONE
            raise RefreshWaiting("Production's proxy is not answering.", "Production operator")
        return route, production.proxy.gate.verdict(address, generation).verdict

    def require_release_start(
        self, accepted: AcceptedRelease, serving: RunningInstance | None, generation: str, check_host_backup: Callable[[], None]
    ) -> ReleaseInvitation:
        invitation = accepted.invitation
        if not accepted.first_production and (
            serving is None
            or serving.build != accepted.baseline
            or (accepted.baseline_generation is not None and serving.generation != accepted.baseline_generation)
        ):
            raise Stopped("Production changed since the release was reviewed.")
        self.require_release_close(self.store.release_permission(generation))
        if isinstance(invitation, WebsiteInvitation) and not (accepted.settings_change and accepted.description.odoo):
            if serving is None or serving.data_set is not None:
                raise Stopped("Production has a data set. Request a new release review.")
        elif (
            isinstance(invitation, InvitationBackup)
            and not accepted.retest
            and (serving is None or not invitation.snapshot.is_from_production(serving))
        ):
            raise Stopped("The checked testing data predates the production release. Refresh testing and request a new review.")
        self.require_release_window(generation)
        check_host_backup()
        proof = invitation
        if isinstance(invitation, InvitationBackup):
            proof = self.require_tested_release(
                invitation,
                retry_generation=generation if accepted.retry else None,
                serving=serving if accepted.retest else None,
            )
            if serving is None or not proof.snapshot.is_from_production(serving):
                raise Stopped("The checked testing data predates the production release. Refresh testing and request a new review.")
        elif accepted.retest and isinstance(invitation, FirstProductionInvitation):
            proof = self.retest_release(invitation, generation, serving)
        self.require_release_window(generation)
        return proof

    def require_release_window(self, generation: str) -> None:
        now = datetime.now(UTC)
        try:
            opening = self.store.release_window(generation, now)
        except Refused as error:
            raise RefreshWaiting(str(error), "Control administrator") from error
        if opening > now:
            raise RefreshWaiting(f"After hours release waits until {opening.strftime('%Y-%m-%d %H:%M UTC')}.", "Release window")

    def require_tested_release(
        self,
        proof: InvitationBackup,
        *,
        retry_generation: str | None = None,
        serving: RunningInstance | None = None,
    ) -> InvitationBackup:
        try:
            if retry_generation and serving is not None and not proof.snapshot.is_from_production(serving):
                raise RefreshWaiting("Refresh testing to the earlier build on current production data.", "Testing operator")
            self.require_invitation_backup(proof)
            return proof
        except RefreshWaiting as waiting:
            if retry_generation is None:
                raise
            try:
                return self.retest_release(proof, retry_generation, serving)
            except Stopped:
                raise waiting from None

    def retest_release(
        self, proof: InvitationBackup | FirstProductionInvitation, generation: str, serving: RunningInstance | None
    ) -> InvitationBackup:
        try:
            testing = self.testing_for_invitation(proof.product, proof.build)
        except RefreshWaiting:
            raise
        except Stopped as error:
            raise RefreshWaiting("Refresh testing to the earlier build on current production data.", "Testing operator") from error
        tested, _ = self.tested_proof(testing, proof.registration, proof.build, datetime.now(UTC), production=serving)
        if tested is None:
            raise RefreshWaiting("The refreshed testing copy needs a verified backup.", "Testing operator")
        proof = replace(tested, invited_at=proof.invited_at)
        self.require_invitation_backup(proof)
        self.store.bind_retry_backup(generation, proof)
        return proof

    def require_invitation_backup(self, proof: InvitationBackup) -> None:
        if proof.snapshot.needs_refresh_at(proof.invited_at) or not self.store.can_use_replica(proof.registration, proof.snapshot):
            raise RefreshWaiting("The invitation's tested backup is no longer verified.", "Storage operator")

    @override
    def move(
        self, target: LaneBuild, generation: str, attempt: int, witness: Witness = NOBODY, *, recover_first: bool = False
    ) -> MoveResult:
        if is_control(target.product, target.lane):
            raise Stopped("Launchplane releases through the nightly-qualified production release.")
        preview = bool(PREVIEW.fullmatch(target.lane))
        if (
            preview
            and witness.cancel_asked()
            and (result := self.cancel_unregistered_preview(target, generation, attempt, witness)) is not None
        ):
            return result
        self.store.check_writer_host(target.product)
        if target.lane == "production":
            accepted = self.store.accepted_release(generation)
            if accepted is None:
                raise Stopped("Production needs a recorded Client decision bound to its verified backup.")
            return self.moved_backup_only(target, accepted, witness) or self.accepted_move(target, accepted, witness)
        if (
            preview
            and not witness.cancel_asked()
            and (result := self.prepare_preview(target, generation, attempt, witness)) is not None
        ):
            return result
        return super().move(target, generation, attempt, witness, recover_first=preview and target.published)

    def cancel_unregistered_preview(self, target: LaneBuild, generation: str, attempt: int, witness: Witness) -> MoveResult | None:
        address = web_address_of(target.product, target.lane)
        if self.gate(witness).abandon(address, generation).verdict is not Verdict.ABANDONED:
            return None
        try:
            self.operation_product(target.product, generation)
        except MissingProductRegistration:
            return self.put_back_preview(target, generation, attempt, witness)
        except ProductError as error:
            raise NeedsOperator(str(error)) from error
        return None

    def prepare_preview(self, target: LaneBuild, generation: str, attempt: int, witness: Witness) -> MoveResult | None:
        route = self.preview_route(target, generation)
        if route.file is None and route.loaded is None:
            return self.new_preview(target, generation, attempt, witness)
        return None

    def preview_route(self, target: LaneBuild, generation: str) -> LaneRoute:
        reading = self.read(
            Scope(lane=(target.product, target.lane)),
            select=partial(self.store.prove_preview, generation, target=target),
        )
        route = reading.proxy.route_of(web_address_of(target.product, target.lane))
        if isinstance(route.file, Unread):
            raise Waiting(str(route.file))
        return route

    def new_preview(self, target: LaneBuild, generation: str, attempt: int, witness: Witness) -> MoveResult | None:
        product = self.operation_product(target.product, generation)
        if product.odoo is None:
            return None
        source = self.testing_source(target.product)
        if source is None:
            return None
        self.check_deployment_room(target.product, target.lane, product, witness)
        self.scratch.discard_restores(target.product, target.lane, generation)
        prepared = target.model_copy(update={"run": product.run, "settings_revision": product.settings_revision})

        def take(action: Action, by: Witness) -> HostEvent:
            if not isinstance(action, RestoreDataSet):
                return self.take(action, by)
            with self.store.turn(target.product, "testing") as held:
                if held is None or self.testing_source(target.product) != source or not held():
                    raise RefreshWaiting("Testing is changing. The preview will retry from the current checked copy.", "Launchplane")
                self.scratch.restore_data_set(action)
                if not held():
                    raise RefreshWaiting("Testing changed during the copy. The preview will retry.", "Launchplane")
                return action

        return self.restore_copy(prepared, product, generation, attempt, witness, source, take)

    def restore_copy(
        self,
        target: LaneBuild,
        product: Product,
        generation: str,
        attempt: int,
        witness: Witness,
        source: Snapshot | None,
        take: Take,
    ) -> MoveResult:
        prefix = "refresh" if target.lane == "testing" else "preview"
        fresh = FreshNames(self.name_fresh(target).container, f"{prefix}-{generation}-{attempt}")

        def decide(judged: Judgement, done: tuple[HostEvent, ...], cancel: Cancel | None) -> Decision:
            move = self.release(judged, done, target, product, generation, attempt, witness, fresh=fresh)
            return decide_refresh(move, cancel, source)

        return settle(*self.judging(target.product, target.lane, product, Work.REFRESH), decide, take, witness)

    def testing_source(self, product: str) -> Snapshot | None:
        from .hosts import lane_host

        with self.store.transaction() as env:
            host = lane_host(env, product, "testing")
        if host is not None and host.address != self.scratch.address:
            raise Waiting("Place this preview on the testing host to use its checked data.")
        testing = self.read(Scope(lane=(product, "testing"), storage=False)).lane(product, "testing")
        data_set = serving_data_set(testing)
        if isinstance(data_set, Unread):
            raise Waiting(str(data_set))
        if data_set is None:
            return None
        try:
            return self.scratch.lane_storage().testing_preview(product, self.store.product_registration(product), data_set)
        except ContainerHostError as error:
            raise Waiting(str(error)) from error

    @override
    def refresh(self, request: Request, attempt: int, witness: Witness = NOBODY) -> MoveResult:
        product, lane, generation = request.product, request.lane, request.generation
        if lane != "testing" or is_control(product, lane):
            raise Stopped("Only a product testing lane can refresh from a replica.")
        description = self.operation_product(product, generation)
        reading = self.read(Scope(lane=(product, lane), storage=False)).lane(product, lane)
        active = reading.active
        verdict = self.gate(witness).verdict(reading.web_address, generation).verdict
        if verdict is not Verdict.COMMITTED:
            self.scratch.discard_restores(product, lane, generation)
        needs_source = verdict is Verdict.NONE and not witness.cancel_asked()
        if needs_source:
            self.check_refresh_source(request, description, reading)
            if self.empty_prelaunch_source(request):
                return no_production_data(reading, witness)
        if verdict is Verdict.COMMITTED:
            description = self.store.staged_refresh_settings(request, self.store.product(product))
        else:
            self.check_deployment_room(product, lane, description, witness)
        replica = self.backup_for_refresh(request, witness) if needs_source else None
        target = LaneBuild(
            product=product,
            lane=lane,
            build=(active.build if active else None) or "",
            run=description.run,
            published=True,
            settings_revision=description.settings_revision,
        )
        cancelled = None
        try:
            take = partial(self.take_refresh, request, replica, description.lane_settings())
            result = self.restore_copy(target, description, generation, attempt, witness, replica, take)
        except Cancelled as error:
            cancelled = error
            raise
        finally:
            if self.gate(witness).verdict(reading.web_address, generation).verdict is not Verdict.COMMITTED:
                removed = self.scratch.discard_restores(product, lane, generation)
                if cancelled is not None:
                    cancelled.put_back.data_sets_kept = [name for name in cancelled.put_back.data_sets_kept if name not in removed]
        self.check_refreshed_route(request, result, witness)
        return result

    def check_refreshed_route(self, request: Request, result: MoveResult, witness: Witness) -> None:
        if result.outcome == Outcome.PUBLIC_CHECK_FAILED:
            raise NeedsOperator(result.error or "Testing's new route has not yet passed its public check.")
        if result.outcome == Outcome.SWITCHED:
            self.confirm_refresh(request, result, witness)

    def check_refresh_source(self, request: Request, description: Product, reading: LaneReading) -> None:
        self.check_hold(request, self.store.refresh_hold(request.generation))
        if description.database is None:
            raise Stopped("This product has no testing data to refresh.")
        if description.odoo is None:
            raise Stopped("This product does not declare how to scrub a restored data set.")
        if isinstance(observed := serving_data_set(reading), Unread):
            raise RefreshWaiting(str(observed), "Testing operator")
        if reading.route.in_maintenance:
            raise RefreshWaiting("Testing is in maintenance. End maintenance to refresh it.", "Testing operator")
        active = reading.active
        if active is None or not active.build or request.build not in (None, active.build):
            raise RefreshWaiting("Testing needs the requested verified build before its data can be refreshed.", "Testing operator")

    def empty_prelaunch_source(self, request: Request) -> bool:
        with self.store.transaction() as env:
            product = self.store.registration(env, request.product, request.product_id)
            if product["production_use"] != PRELAUNCH or self.store.has_completed_production(env, product.ids[0]):
                return False
            registration = product.ids[0]
        storage = ProductionStorage.for_product(self.store, request.product)
        if storage is None:
            return False
        with storage.open(self.scratch, reading=True) as source:
            lane = (
                Lanes(source, storage.proxy(source), self.store.product)
                .read(Scope(lane=(request.product, "production"), storage=False))
                .lane(request.product, "production")
            )
            if not lane.is_unopened(set_aside=self.store.ended_first_releases(registration)):
                return False
            self.require_separate_production(source)
            return True

    def finish_displaced(self, request: Request, result: MoveResult, witness: Witness) -> None:
        name = self.store.displaced_data(request)
        if not name or name == result.data_set:
            return
        lane = self.read(Scope(lane=(request.product, request.lane), storage=False)).lane(request.product, request.lane)
        active = lane.active
        if active is None or active.data_set != result.data_set:
            raise NeedsOperator("Testing's new route could not be confirmed before retiring displaced data.")
        found = lane.data_set(name)
        if found is None:
            return
        if any(part.data_set == name for part in (*lane.instances, *lane.background_services)):
            raise NeedsOperator("A part still uses the displaced testing data. Retiring it is next.")
        witness.hold()
        try:
            storage = self.scratch.lane_storage()
            if request.override_reason or self.store.refresh_hold(request.generation) or storage.is_kept(found):
                storage.keep(found)
                if found.files:
                    self.scratch.scrub_odoo_files(request.product, request.lane, found.data_set)
            else:
                self.refuse_to_take_from_visitors(DeleteDataSet(found))
                self.scratch.delete_data_set(found, automatic=True)
        except ContainerHostError as error:
            raise NeedsOperator(f"Testing serves its new data. Displaced data could not be retired or secured: {error}") from error

    def confirm_refresh(self, request: Request, result: MoveResult, witness: Witness) -> None:
        lane = self.scratch.read_for_move((request.product, request.lane))
        pair = next((each for each in lane.data_sets if each.data_set == result.data_set), None)
        if pair is None or pair.generation != request.generation or request.product_id is None:
            raise NeedsOperator("Could not identify the testing copy that received visitors.")
        storage = self.scratch.lane_storage()
        replica = storage.restored_snapshot(pair.data_set)
        if replica is None or not replica.received or replica.facts.registration != request.product_id:
            raise NeedsOperator("Could not verify which replica supplied the testing copy that received visitors.")
        if not (self.store.can_use_replica(request.product_id, replica) or self.store.restore_failed(request.product_id, replica)):
            raise NeedsOperator("The replica that supplied the testing copy no longer has a verified receipt.")
        self.store.checked_replica(request.product_id, replica, build=result.build, data_set=result.data_set)
        self.finish_displaced(request, result, witness)

    def backup_for_refresh(self, request: Request, witness: Witness) -> Snapshot:
        registration = request.product_id
        if registration is None:
            raise Stopped("The refresh has no product registration.")
        at = datetime.now(UTC)
        production = self.production_for_testing(request.product)
        with self.production_pbs(request.product) as guest:
            found = [copy for copy in guest.checked_archives(registration) if copy.is_from_production(production)]
            for copy in found:
                if copy.facts.generation == request.generation:
                    self.require_fresh_refresh_copy(copy, at)
            copies = [copy for copy in found if not copy.needs_refresh_at(at)]
            for copy in copies:
                self.store.record_replica(registration, copy)
            if replica := self.store.eligible_replica(registration, copies):
                return replica
            recheck = self.store.replica_to_recheck(registration, copies, request.asked_at)
            if recheck is not None:
                return recheck
            if any(copy.facts.generation == request.generation for copy in copies):
                raise RefreshWaiting("This refresh's checked PBS archive failed its restore.", "Storage operator")
            self.request_refresh_archive(request, production, guest, witness)
        raise RefreshWaiting("Waiting for a fresh checked PBS archive. Testing still serves its previous data.", "Storage operator")

    def request_refresh_archive(self, request: Request, serving: RunningInstance, guest: GuestBackup, witness: Witness) -> None:
        with self.store.turn(request.product, "production") as held:
            if held is None:
                raise RefreshWaiting("Production is being changed. A backup is next.", "Lane worker")
            witness.hold()
            if not serving.data_set or not serving.build or not serving.settings_revision:
                raise RefreshWaiting("The serving production data set could not be verified.", "Storage operator")
            facts = BackupFacts(
                product=request.product,
                lane="production",
                data_set=serving.data_set,
                generation=request.generation,
                build=serving.build,
                settings_revision=serving.settings_revision,
                files=any(mount.source == data_volume_name(serving.data_set, True) for mount in serving.mounts),
                registration=request.product_id,
            )
            current = self.production_for_testing(request.product)
            if (current.data_set, current.build, current.settings_revision) != (
                facts.data_set,
                facts.build,
                facts.settings_revision,
            ):
                raise RefreshWaiting("Production changed before taking the PBS backup.", "Lane worker")
            task = self.store.release_backup_task(request.generation)
            try:
                result = guest.check_backup(task, facts) if task else guest.start_backup(facts)
            except GuestBackupTaskFailed as error:
                raise Stopped(str(error)) from error
            if isinstance(result, str):
                witness.hold()
                self.store.record_release_backup_task(witness.attempt, result)

    @staticmethod
    def require_fresh_refresh_copy(copy: Snapshot, at: datetime) -> None:
        if copy.needs_refresh_at(at):
            raise Stopped("This refresh's production copy is more than 24 hours old. Request a new testing refresh.")

    @staticmethod
    def check_hold(request: Request, held: bool) -> None:
        if held and not request.override_reason:
            raise RefreshWaiting("Staff testing. The current data is marked to keep.", "Tester")

    def take_refresh(
        self,
        request: Request,
        replica: Snapshot | None,
        settings: dict[str, object],
        action: Action,
        witness: Witness,
    ) -> HostEvent:
        if isinstance(action, SavePreviewSource):
            self.scratch.require_idle_storage(action.facts.data_set, action.volumes)
            self.scratch.lane_storage().save_preview(action.facts)
            return action
        if isinstance(action, RestoreDataSet):
            try:
                with self.production_pbs(request.product) as guest:
                    self.scratch.restore_data_set(action, guest)
            except ReplicaDamaged:
                if request.product_id is not None and replica is not None:
                    self.store.checked_replica(request.product_id, replica, "The replica could not be restored.")
                raise
            return action
        if isinstance(action, Switch):
            return self.switch_refresh(request, replica, settings, action, witness)
        event = self.take(action, witness)
        if isinstance(action, Update) and isinstance(event, UpdateRefused):
            self.refused_restore_check(request, action, replica, witness)
        return event

    def switch_refresh(
        self, request: Request, replica: Snapshot | None, settings: dict[str, object], action: Switch, witness: Witness
    ) -> HostEvent:
        with self.store.turn(request.product, "production") as production:
            if production is None:
                raise RefreshWaiting("Production is being changed. Waiting to check testing's data source.", "Lane worker")
            active = self.read(Scope(lane=(request.product, request.lane), storage=False)).lane(request.product, request.lane).active
            if active is None or active.data_set is None:
                raise Waiting("The current testing data could not be identified before switching.")
            if replica is None:
                raise Stopped("The testing copy's production source could not be confirmed.")
            if not replica.is_from_production(self.production_for_testing(request.product)):
                if replica.facts.generation == request.generation:
                    raise Stopped("Production changed during this refresh. Request a new testing refresh.")
                raise RefreshWaiting("Production changed. Testing needs a fresh copy.", "Lane worker")

            with self.store.before_refresh_switch(request.lane_id) as (held, current):
                self.check_hold(request, held)
                if settings != current:
                    raise RefreshWaiting("The testing settings changed while the copy was checked.", "Lane worker")
                self.store.bind_refresh_settings(request, settings, active.data_set)
            witness.hold()
            if not production():
                raise Interrupted("The production turn was lost before switching testing.")
            return self.take(action, witness)

    def refused_restore_check(self, request: Request, action: Update, replica: Snapshot | None, witness: Witness) -> None:
        witness.hold()
        failed = action.container.endswith("-restore-check") and request.product_id is not None and replica is not None
        if failed and request.product_id is not None and replica is not None:
            self.store.checked_replica(
                request.product_id, replica, "The restored database and files did not pass their check.", restore_failed=True
            )
        self.scratch.discard_restores(request.product, request.lane, request.generation, only=action.use.data_set)
        if failed:
            raise RefreshWaiting("The restored copy failed its data check. Trying the next verified backup.", "Lane worker")

    @override
    def end_maintenance(self, product: str, lane: str, witness: Witness = NOBODY) -> MaintenanceResult:
        if lane == "production":
            raise Stopped("Reopen production through the gated release recovery.")
        self.store.check_writer_host(product)
        return super().end_maintenance(product, lane, witness)

    def put_back_preview(self, target: LaneBuild, generation: str, attempt: int, witness: Witness) -> MoveResult:
        product = Product()

        def next_step(judged: Judgement, done: tuple[HostEvent, ...], _cancel: Cancel | None) -> Step[PutBack] | CannotPutBack:
            lane = judged.lane
            if BACK_SOON in lane.route.names and lane.route.installed_by.partition(" ")[0] == generation:
                raise NeedsOperator("Restore the preview registration before bringing its original data back from maintenance.")
            move = self.release(judged, done, target, product, generation, attempt, witness)
            return own_part_step(move, repairs=True) or put_back_or_what_is_left(judged, generation)

        try:
            return settle(*self.judging(target.product, target.lane, product, Work.MOVE), next_step, self.take, witness)
        except Cancelled as cancelled:
            if self.scratch.storage is not None:
                removed = self.scratch.discard_restores(target.product, target.lane, generation)
                cancelled.put_back.data_sets_kept = [name for name in cancelled.put_back.data_sets_kept if name not in removed]
                for name in sorted(removed):
                    witness.tell(f"delete restored data set {name}{TO_PUT_BACK}", None)
            raise

    @override
    def abandon(self, product: str, lane: str, generation: str) -> str | None:
        if is_control(product, lane):
            return None
        if lane == "production":
            with self.production_lane(product, generation) as production:
                return production.abandon(product, lane, generation) if production else None
        return super().abandon(product, lane, generation)

    @override
    def fence(self, product: str, lane: str, generation: str, attempt: int, by: Witness = NOBODY) -> Answer:
        if is_control(product, lane):
            return Answer(Verdict.NONE)
        if lane == "production":
            with self.production_lane(product, generation) as production:
                return production.fence(product, lane, generation, attempt, by) if production else Answer(Verdict.NONE)
        return super().fence(product, lane, generation, attempt, by)

    @override
    def clean_up(
        self,
        product: str,
        lane: str,
        generation: str,
        attempt: int,
        by: Witness = NOBODY,
        *,
        logins: bool,
        first_production: bool = False,
    ) -> list[str]:
        if is_control(product, lane):
            return []
        if lane == "production":
            accepted = self.store.accepted_release(generation)
            with self.production_lane(product, generation) as production:
                if production is None:
                    return []
                left = production.clean_up(
                    product,
                    lane,
                    generation,
                    attempt,
                    by,
                    logins=logins,
                    first_production=bool(accepted and accepted.first_production),
                )
                if (
                    accepted
                    and accepted.description.single_instance
                    and by.previous_stops
                    and (problem := self.restore_stopped_bot(production, product, generation, by))
                ):
                    left.append(problem)
                return left
        return super().clean_up(product, lane, generation, attempt, by, logins=logins)

    def restore_stopped_bot(self, production: Lanes, name: str, generation: str, by: Witness) -> str | None:
        original, _ = self.store.release_recovery(generation)
        if original not in by.previous_stops:
            return None
        lane = production.read(Scope(lane=(name, "production"), storage=False)).lane(name, "production")
        previous = current_production(lane)
        if previous.container != original or (previous.state is InstanceState.RUNNING and original not in by.previous_starts):
            return None
        if original in by.failed_bot_restarts:
            if previous.state is not InstanceState.STOPPED:
                raise NeedsOperator(
                    "The earlier production bot failed its heartbeat. Confirm whether it stopped before recovering it."
                )
            return "The earlier production bot failed its heartbeat on current data. The Director decides how to recover it."
        try:
            self.recover_bot_writer(production, lane, previous, by)
        except Waiting:
            raise
        except (Stopped, ContainerHostRefused) as error:
            return f"The original production bot could not be recovered. The Director decides how to recover it. {error}"
        return None

    def recover_bot_writer(self, production: Lanes, lane: LaneReading, previous: RunningInstance, by: Witness) -> None:
        description = self.store.released_product(previous)
        if not description.single_instance:
            raise NeedsOperator("Confirm the original production bot's release before restarting it.")
        match previous.state:
            case InstanceState.STOPPED:
                production.resume_writer(previous, description, by)
            case InstanceState.RUNNING:
                if lane.background_services or any(
                    part.container != previous.container and part.state is not InstanceState.STOPPED for part in lane.instances
                ):
                    raise NeedsOperator("Confirm the original production bot is the only writer before checking its heartbeat.")
                production.verify_restarted_writer(previous, description, by)
            case _:
                raise RefreshWaiting("Waiting to confirm whether the original production bot is running.", "Production operator")

    @contextmanager
    def production_lane(self, product: str, generation: str) -> Generator[Lanes | None]:
        accepted = self.store.accepted_release(generation)
        if accepted is None or accepted.invitation.product != product:
            yield None
            return
        connection = ProductionStorage.for_product(self.store, product)
        if connection is None:
            raise NeedsOperator("Connect the production host so Launchplane can confirm the request.")
        with connection.open(self.scratch) as host:
            description = accepted.description
            yield Lanes(host, connection.proxy(host), lambda _product: description)
