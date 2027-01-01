from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hmac import compare_digest
from pathlib import Path
from typing import Any, NamedTuple, Never, override

from docker.errors import APIError
from pydantic import AwareDatetime, TypeAdapter

from launchplane.act import (
    ROUTES_ONLY,
    Cancelled,
    CouldNotPutBack,
    Lanes,
    NeedsOperator,
    RefreshWaiting,
    ReleaseBackupRecovery,
    ReleaseRecoveryWaiting,
    ReleaseWriteCheck,
    ReturnedToLegacy,
    Scope,
    Stopped,
    Take,
    Waiting,
    check_guest_release_backup,
    check_release_storage,
    owns_maintenance,
    recover_deferred_backup,
    release_backup_check,
    release_can_start,
    require_idle_storage,
    settle,
    taken_and_told,
)
from launchplane.adoption import (
    OBJECT,
    Adoption,
    RestartPolicy,
    accepted_layout,
    check_destination,
    check_serving_route,
    digest,
    read_old_site,
    source_parts,
    stopped_pair,
)
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost, can_reopen_database
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.control_source import ControlSource, control_backup, read_control_source
from launchplane.docker_answers import (
    NO_REPLY,
    ContainerHostError,
    ContainerHostRefused,
    LoginRemovalRefused,
    ReplicaDamaged,
    attempting,
)
from launchplane.gate import LOST, Answer
from launchplane.guest_backup import (
    OTHER_BACKUP,
    REQUEST_TIMEOUT,
    GuestArchiveDamaged,
    GuestBackup,
    GuestBackupError,
    GuestBackupTaskFailed,
    GuestSnapshotPending,
)
from launchplane.host_backup import BackupRefusal
from launchplane.instance import (
    BACK_SOON,
    FirstStartState,
    InstanceState,
    LaneBuild,
    LaneReading,
    LaneRoute,
    OldSite,
    PageState,
    RunningInstance,
    Unread,
    Verdict,
    data_volume_name,
    web_address_of,
)
from launchplane.judge import Judgement, Work, is_loaded_as_written, judge, serving_data_set
from launchplane.legacy_import import IMPORT_DIRECTORY, LEGACY_SOURCE, LegacyImportError, legacy_archive, legacy_snapshot
from launchplane.legacy_load import StoppedPair, fence_loader, load_stopped_pair
from launchplane.plan import Step, StepBack, decide_retire, own_part_step, put_back_or_what_is_left
from launchplane.product import DestinationChecks, MissingProductRegistration, Product, ProductError
from launchplane.proxy import CheckFailed, ProxyError, TraefikProxy
from launchplane.public_check import lane_public_host
from launchplane.record import Asked, Interrupted, Refused, Request, Stands
from launchplane.refreshing import Decision
from launchplane.refreshing import decide as decide_refresh
from launchplane.restart import Restart, WebRestart
from launchplane.running import unfit_to_serve
from launchplane.steps import (
    PUBLIC_ADDRESS_REQUIRED,
    Action,
    Cancel,
    CannotPutBack,
    DeleteDataSet,
    EditRoute,
    FreshNames,
    Initialize,
    MaintenanceResult,
    MoveResult,
    Outcome,
    PutBack,
    RestoreDataSet,
    Retire,
    RetireResult,
    SavePreviewSource,
    SetAside,
    StartInstance,
    Switch,
    Update,
    UpdateRefused,
    VerifyReleaseBackup,
)
from launchplane.steps import Event as HostEvent
from launchplane.telling import NOBODY, TO_PUT_BACK, Witness

from .backup_work import ProductionStorage, closed_release, current_production
from .backups import (
    AcceptedRelease,
    AdoptionInvitation,
    InvitationBackup,
    ReleaseInvitation,
    RollbackProof,
    WebsiteInvitation,
)
from .preview_idle import takes_its_place
from .reports import PRELAUNCH
from .requests import BACKING_UP, PREVIEW, MoveRequest, records
from .store import RequestStore, active_lane_request_domain, check_retirement

# Mounted in the worker alone, with the key to its own server's backups.
EXECUTOR_FILES = Path("/run/launchplane/executor-tls")
TESTING_IS_CHANGING = "Testing is changing. The preview will retry from the current checked copy."


class InvitationCheck(RefreshWaiting):
    def __init__(self, asked: Asked) -> None:
        super().__init__("This version needs a check on fresh data before its invitation.", "Lane worker")
        self.asked = asked


def unchanged_refresh(testing: LaneReading, witness: Witness) -> MoveResult:
    witness.tell("check for production data", "Prelaunch production has no data to restore.")
    return unmoved(testing)


def unmoved(testing: LaneReading) -> MoveResult:
    active = testing.active
    return MoveResult(
        product=testing.product,
        lane=testing.lane,
        build=(active.build if active else None) or "",
        web_address=testing.web_address,
        outcome=Outcome.UNCHANGED,
        container_receiving_visitors=active.container if active else None,
        data_set=active.data_set if active else None,
    )


class ReleaseSource(NamedTuple):
    instance: RunningInstance | None
    writes: ReleaseWriteCheck
    closed_generation: str


class BedLanes(Lanes):
    def __init__(self, host: ContainerHost, proxy: TraefikProxy, store: RequestStore) -> None:
        super().__init__(host, proxy, store.product, read_move_product=store.product_for_move)
        self.store = store
        self.scratch = host
        host.commit_of = store.commit_of

    def retirement_permission(self, name: str, generation: str) -> None:
        try:
            with self.store.transaction() as env:
                row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
                if not row or row.work != Work.RETIRE or row.lane != "production" or row.delete_data_set:
                    raise Refused("A Prelaunch retirement request is required.")
                product = self.store.registration(env, name, row["product_id"].id)
                check_retirement(product, row)
                if not self.store.matches_host(row["host_id"].id) or row["host_id"] != row["lane_id"]["host_id"]:
                    raise Refused("Production changed hosts. Confirm the current lane.")
        except Refused as error:
            raise Stopped(str(error)) from error

    def retire(
        self,
        product: str,
        lane: str,
        delete_data_set: str | None = None,
        witness: Witness = NOBODY,
        *,
        delete_all_data: bool = False,
    ) -> RetireResult:
        if lane != "production":
            if self.store.is_closed_preview(witness.generation):
                delete_all_data = self.store.may_delete_lane(witness.generation, self.read(Scope(lane=(product, lane))))
            return super().retire(product, lane, delete_data_set, witness, delete_all_data=delete_all_data)
        if delete_data_set is not None:
            raise Stopped("Production retirement always keeps the data.")
        self.retirement_permission(product, witness.generation)
        description = self.store.product(product)
        read, judge = self.judging(product, lane, description, Work.RETIRE)
        before = read()
        bot = description.single_instance

        def decide(judged: Judgement, done: tuple[HostEvent, ...], cancel: Cancel | None) -> Step[RetireResult] | StepBack:
            current = judged.lane
            if bot and any(part.state is not InstanceState.STOPPED for part in (*current.instances, *current.background_services)):
                raise Stopped("Confirm every production bot container has stopped before retirement.")
            if current.route.file is not None and current.route.installed != before.route.installed:
                raise Stopped("The production route changed before retirement.")
            return decide_retire(judged, None, done, cancel, prelaunch=True)

        return settle(read, judge, decide, partial(self.take_retirement, product), witness)

    def take_retirement(self, product: str, action: Action, by: Witness) -> HostEvent:
        self.retirement_permission(product, by.generation)
        if isinstance(action, SetAside):
            self.scratch.mark_set_aside(product, "production", action.data_set, action.generation)
            return action
        return self.take(action, by)

    def begin_maintenance(self, product: str, lane: str, witness: Witness = NOBODY) -> MaintenanceResult:
        from .preview_idle import confirm_idle_pause

        confirm_idle_pause(self.store, self.scratch, self.proxy, product, lane, witness)
        return super().begin_maintenance(product, lane, witness)

    def restart(self, request: Request, witness: Witness) -> MaintenanceResult:
        with self.store.open_attempt(witness.attempt) as attempt:
            row: MoveRequest = attempt["request_id"]
            plan = Restart.model_validate(row["applied_settings"])
            if row.lane != "production" or row["lane_id"]["host_id"] != row["host_id"]:
                reason = "Check the website's production host before restarting."
                raise Stopped(reason)

        def save(current: Restart) -> None:
            with self.store.open_attempt(witness.attempt) as turn:
                turn["request_id"].write({"applied_settings": current.model_dump(mode="json")})

        connection = ProductionStorage.for_product(self.store, request.product)
        if not connection:
            reason = "Connect the production host to restart the website."
            raise NeedsOperator(reason)
        with connection.open(self.scratch) as host:
            proxy = connection.proxy(host)
            lanes = Lanes(host, proxy)
            if plan.original:
                lanes.fence(request.product, request.lane, request.generation, witness.attempt - 1, witness)
            lane = lanes.read(Scope(lane=(request.product, request.lane), storage=False)).lane(request.product, request.lane)
            source = plan.source(lane)
            if not source:
                if plan.original:
                    reason = "Check the missing production web container before retrying Restart."
                    raise NeedsOperator(reason)
                reason = "Restart needs a production website with a confirmed route."
                raise Stopped(reason)
            product = self.store.released_product(source, request.product_id)
            try:
                return WebRestart(host, proxy, lane, product, witness).run(plan, save)
            except (APIError, ContainerHostRefused) as error:
                reason = "The original website could not reopen. Check the web container and use Restart."
                raise NeedsOperator(reason) from error
            except NO_REPLY as error:
                reason = "Docker did not confirm the restart. Checking the website again."
                raise Waiting(reason) from error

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
        proof = self.tested_proof(testing, registration, build, at, production=production)
        if proof is not None:
            return proof
        asked = Asked(product=product, lane="testing", work=Work.CHECK, build=build)
        if defer:
            raise InvitationCheck(asked)
        with self.store.transaction() as env:
            wait = self.store.invitation_check(env, asked, registration)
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
    ) -> InvitationBackup | None:
        active = testing.active
        if active is None or not isinstance(serving_data_set(testing), str):
            raise Stopped("The testing data set could not be identified.")
        production = production or self.production_for_testing(testing.product)
        passed = self.store.tested_backup(registration, active, production) if active.build == build else None
        if passed is None or passed[0].needs_refresh_at(at):
            return None
        backup, settings = passed
        return InvitationBackup(registration, testing.product, build, settings, backup, at)

    # Launchplane is not connected to its own server. That server says what it runs instead.
    def own_production(self) -> ControlSource:
        with self.store.transaction() as env:
            if records(env, MoveRequest).search_count(active_lane_request_domain(CONTROL_PRODUCT, "production"), limit=1):
                raise RefreshWaiting("Launchplane is updating itself. Testing is next.", "Launchplane")
        source = read_control_source(datetime.now(UTC))
        if source is None:
            raise RefreshWaiting("Launchplane's own server hasn't said what it runs.", "Control administrator")
        return source

    @contextmanager
    def own_backup(self) -> Generator[GuestBackup]:
        source = self.own_production()
        try:
            self.require_another_server(source.docker)
            guest = control_backup(EXECUTOR_FILES, source.hostname)
            guest.bind_data_volume(source.filesystem)
        except RefreshWaiting:
            raise
        except (GuestBackupError, ContainerHostError, OSError, ValueError, Stopped) as error:
            raise RefreshWaiting(str(error), "Storage operator") from error
        with closing(guest.session):
            yield guest

    @contextmanager
    def production_pbs(self, product: str) -> Generator[GuestBackup]:
        with self.own_backup() if product == CONTROL_PRODUCT else self.attached_backup(product) as guest:
            try:
                yield guest
            except GuestArchiveDamaged as error:
                raise ReplicaDamaged(str(error)) from error
            except GuestBackupError as error:
                raise RefreshWaiting(str(error), "Storage operator") from error

    @contextmanager
    def attached_backup(self, product: str) -> Generator[GuestBackup]:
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
            yield guest

    @staticmethod
    def docker_id(host: ContainerHost) -> object:
        return TypeAdapter(dict[str, object]).validate_python(host.system_information()).get("ID")

    def require_separate_production(self, host: ContainerHost) -> None:
        self.require_another_server(self.docker_id(host))

    def require_another_server(self, production_id: object) -> None:
        testing_id = self.docker_id(self.scratch)
        if not production_id or not testing_id or production_id == testing_id:
            raise RefreshWaiting("Testing and production must identify separate Docker hosts.", "Storage operator")

    def production_for_testing(self, product: str) -> RunningInstance:
        if product == CONTROL_PRODUCT:
            return self.own_production().serving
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

    def release_lanes(self, description: Product, source: ContainerHost, proxy: TraefikProxy) -> Lanes:
        if description.single_instance and source is not self.scratch:
            raise Stopped("A bot's production lane must stay on the host of its testing lane.")
        production = Lanes(source, proxy, lambda _product: description)
        production.release_start = self.store.release_permission
        return production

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
        if isinstance(proof, AdoptionInvitation):
            return self.move_adoption(target, accepted, proof.adoption, witness)
        try:
            return self.move_accepted_release(target, accepted, witness)
        except ReleaseRecoveryWaiting:
            raise
        except (Stopped, ContainerHostError, ProxyError) as error:
            if not accepted.switch_recorded or accepted.description.guest_backup_only:
                raise
            if isinstance(error, NeedsOperator):
                raise ReleaseRecoveryWaiting(str(error)) from error
            try:
                with self.production_lane(target.product, witness.generation) as production:
                    if production is None:
                        raise Waiting(str(error)) from error
                    route = production.read(ROUTES_ONLY).proxy.route_of(web_address_of(target.product, target.lane))
            except (Stopped, ContainerHostError, ProxyError) as unread:
                raise Waiting(str(unread)) from error
            self.require_closed_route(route, witness, error)
            raise ReleaseRecoveryWaiting(str(error)) from error

    def release_permission(
        self, source: ContainerHost, lane: LaneReading, accepted: AcceptedRelease, witness: Witness, verdict: Verdict
    ) -> tuple[str, Callable[[], str | None]]:
        recheck = partial(self.store.release_permission, witness.generation, starting=False)
        if not accepted.switch_recorded:
            if (accepted.first_production or accepted.description.guest_backup_only) and not accepted.description.single_instance:
                return "", partial(self.store.release_permission, witness.generation)
            return "", recheck
        if verdict is not Verdict.COMMITTED:
            reason = "The gate could not confirm the release. The route stays closed."
            raise ReleaseRecoveryWaiting(reason)
        if accepted.description.guest_backup_only:
            if not lane.route.in_maintenance and (refusal := recheck()):
                raise ReleaseRecoveryWaiting(refusal)
            return "", recheck
        with self.store.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", witness.generation)], limit=1).ensure_one()
            saved = str(row.release_write_position)
        database = saved.partition(" ")[0]
        pairs = [pair for pair in lane.data_sets if len(pair.databases) == 1 and pair.databases[0].container == database]
        if len(pairs) != 1:
            reason = "Could not identify the database used at the switch."
            raise ReleaseRecoveryWaiting(reason)

        def permission() -> str | None:
            if not can_reopen_database(saved, source.database_write_position(database)):
                return "Could not confirm the database that took production writes. The route stays closed."
            return recheck()

        if refusal := permission():
            raise ReleaseRecoveryWaiting(refusal)
        return pairs[0].data_set, permission

    @staticmethod
    def old_site_refusal(source: ContainerHost, lane: LaneReading, accepted: AcceptedRelease) -> str | None:
        if accepted.old_site and read_old_site(source, lane, accepted.invitation.build) != accepted.old_site:
            return "The old site or its route changed since the review. Request a new release review."
        return None

    def move_accepted_release(self, target: LaneBuild, accepted: AcceptedRelease, witness: Witness) -> MoveResult:
        proof = accepted.invitation
        connection = ProductionStorage.for_product(self.store, target.product)
        if connection is None:
            raise Stopped("Connect the production backup source before starting this release.")
        first = accepted.first_production
        with connection.open(self.scratch) as source:
            description = accepted.description
            proxy = replace(connection.proxy(source), prelaunch=accepted.prelaunch, first_live_release=accepted.first_live_release)
            production = self.release_lanes(description, source, proxy)
            address = web_address_of(target.product, target.lane)
            verdict = self.release_verdict(production, address, witness, first=first)
            lane = production.read(Scope(lane=(target.product, target.lane), storage=False)).lane(target.product, target.lane)
            placed, forward = self.release_permission(source, lane, accepted, witness, verdict)
            addresses = accepted.addresses
            production.proxy = replace(
                proxy,
                production_alias=addresses.alias if addresses else lane.route.alias,
                previous_alias=(addresses.alias if placed else addresses.previous_alias) if addresses else lane.route.alias,
            )
            serving, writes, closed_generation = self.release_source(accepted, lane, verdict, witness)
            original = self.store.released_product(serving, proof.registration) if serving else None
            candidate = target.model_copy(
                update={
                    "published": True,
                    "settings_revision": description.settings_revision,
                    "public_host": addresses.host if addresses else lane.route.public_host,
                }
            )
            destination_checks, destination_refusal = self.private_destination_proof(
                source, candidate, description, original, lane.route, verdict, witness, settings_only=accepted.settings_change
            )

            wait, reopened = self.store.release_backup_wait(witness.generation)
            save_wait = partial(self.store.record_release_backup_wait, witness.attempt)
            capture = self.release_capture(witness, wait, reopened=reopened)
            route = lane.route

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
                    in_maintenance=owns_maintenance(route, witness),
                ),
                save_wait,
            )

            recovery = ReleaseBackupRecovery(wait, reopened, save_wait)
            recovering = recovery.pending(route, verdict, witness, check_host_backup)
            if recovering is None and release_can_start(route, verdict, witness):
                self.require_release_close(self.old_site_refusal(source, lane, accepted))
                if addresses and (addresses.previous_host, addresses.previous_alias) != (route.public_host, route.alias):
                    raise Stopped("The serving production address changed. Request a new release review.")
                proof = self.require_release_start(
                    accepted,
                    serving,
                    witness.generation,
                    partial(check_host_backup, before_close=True),
                    resuming=(not reopened and route.installed_by.partition(" ")[0] == witness.generation)
                    or (description.single_instance and production.resuming_bot(serving, witness)),
                )

                self.store.end_other_backup(witness.attempt)

            def may_switch() -> str | None:
                current = production.read(Scope(lane=(target.product, target.lane), storage=False))
                return self.old_site_refusal(source, current.lane(target.product, target.lane), accepted) or forward()

            def verify(action: VerifyReleaseBackup) -> None:
                self.verify_release_copy(action, proof, check_host_backup, settings_only=accepted.settings_on_copy)
                recovery.verified(switching=action.switching)

            with recover_deferred_backup(production, candidate, serving.container if serving else "", witness, recovery):
                result = production.move_with_backup(
                    candidate,
                    witness.generation,
                    witness.attempt,
                    witness,
                    backup=(proof.registration, verify),
                    first_production=first and not placed,
                    placed_data=placed,
                    old_site=accepted.old_site,
                    public_address=accepted.public_address,
                    previous_public_host=addresses.previous_host if addresses else False,
                    check_website=not accepted.rollback,
                    requested_rollback=accepted.rollback,
                    closed_generation=closed_generation,
                    source_stays_closed=accepted.owns_closed_site,
                    replacing_unhealthy=accepted.rollback or accepted.temporary_hotfix,
                    first_live_release=accepted.first_live_release,
                    check_host_backup=check_host_backup,
                    recover_backup=recovering,
                    backup_capture=capture,
                    save_deferral=save_wait,
                    release_reopening=recovery.reopening,
                    resume_backup=recovery.resume if reopened else None,
                    check_idle=None if route.in_maintenance else partial(require_idle_storage, source),
                    original=original,
                    original_instance=(
                        serving
                        if serving is not None
                        and serving.build == accepted.baseline
                        and accepted.baseline_generation in (None, serving.generation)
                        else None
                    ),
                    writes=writes,
                    forward=may_switch if accepted.old_site else forward,
                    destination_checks=destination_checks,
                    destination_refusal=destination_refusal,
                    settings_only=accepted.settings_on_copy,
                )
            old_site = accepted.old_site
            if old_site and (result.outcome, result.container_receiving_visitors) == (
                Outcome.PUBLIC_CHECK_FAILED,
                old_site.container,
            ):
                self.store.record_old_site_back(witness.generation)
            return result

    def move_adoption(self, target: LaneBuild, accepted: AcceptedRelease, proof: Adoption, witness: Witness) -> MoveResult:
        connection = ProductionStorage.for_product(self.store, target.product)
        if connection is None:
            if accepted.switch_recorded:
                reason = "Reconnect the approved production source. The new data is kept."
                raise ReleaseRecoveryWaiting(reason)
            raise Stopped("Connect the production backup source before starting this adoption.")
        try:
            with connection.open(self.scratch) as source:
                proxy = replace(connection.proxy(source), production_alias=accepted.description.production_alias)
                production = Lanes(source, proxy, lambda _name: accepted.description)
                return self.adopt_on_host(production, source, target, accepted, proof, witness)
        except (ContainerHostError, ProxyError) as error:
            if accepted.switch_recorded:
                raise Waiting(f"The committed site could not be read. {error}") from error
            raise

    def adopt_on_host(
        self,
        production: Lanes,
        source: ContainerHost,
        target: LaneBuild,
        accepted: AcceptedRelease,
        proof: Adoption,
        witness: Witness,
    ) -> MoveResult:
        verdict = self.adoption_verdict(production, proof, accepted, witness)
        scope = Scope(lane=(target.product, "production"), storage=False)
        lane = production.read(scope).lane(target.product, "production")
        data_set = f"adopted-{witness.generation}"
        public_host = lane_public_host(proof.address)
        candidate = target.model_copy(update={"published": True, "settings_revision": proof.settings, "public_host": public_host})
        registration = accepted.invitation.registration
        _, writes = self.store.release_recovery(witness.generation)

        def read_permission() -> str | None:
            current = production.read(scope).lane(target.product, "production")
            self.check_adoption(source, current, proof, witness)
            stopped_pair(source_parts(source, proof, paused=True), proof)
            return self.store.release_permission(witness.generation, starting=False)

        check_legacy_backup = partial(self.check_legacy_backup, source, candidate, lane, accepted.invitation, proof, witness)
        save_wait = partial(self.store.record_release_backup_wait, witness.attempt)
        check_backup = release_backup_check(partial(check_legacy_backup, paused=False), save_wait)
        check_final_snapshot = partial(self.check_adoption_snapshot, partial(check_legacy_backup, paused=True), source, proof)

        try:
            destination_checks, destination_refusal = self.private_destination_proof(
                source, candidate, accepted.description, None, lane.route, verdict, witness, settings_only=False
            )
            production.require_release_close(destination_refusal)
            if verdict is Verdict.NONE:
                self.check_adoption(source, lane, proof, witness)
                if not owns_maintenance(lane.route, witness):
                    self.require_release_start(accepted, None, witness.generation, partial(check_backup, before_close=True))
                current = production.read(scope).lane(target.product, "production")
                self.check_adoption(source, current, proof, witness)
                self.pause_legacy(production, current, proof, witness)
                check_final_snapshot()
                self.place_live_pair(source, accepted.description, proof, data_set, witness)
            elif verdict is Verdict.COMMITTED and owns_maintenance(lane.route, witness):
                self.require_release_close(read_permission())
            result = production.move_with_backup(
                candidate,
                witness.generation,
                witness.attempt,
                witness,
                backup=(registration, lambda _action: check_final_snapshot()),
                first_production=True,
                placed_data=data_set,
                public_address=proof.address,
                previous_public_host=public_host,
                writes=writes,
                forward=read_permission,
                check_host_backup=check_final_snapshot,
                destination_checks=destination_checks,
            )
        except ReleaseRecoveryWaiting:
            raise
        except Cancelled:
            self.reopen_legacy(production, proof, witness)
            raise
        except CouldNotPutBack:
            self.end_legacy_recovery(production, proof, witness, cancelled=witness.cancel_asked())
        except (Stopped, ContainerHostError, GuestBackupError, ProxyError) as error:
            self.adoption_refused(production, proof, witness, verdict, error)
        if result.outcome in (Outcome.CHECK_FAILED, Outcome.NOT_UPDATED):
            self.reopen_legacy(production, proof, witness)
            raise ReturnedToLegacy(f"{result.error} The unchanged legacy site is back in service.")
        return result

    def adoption_refused(self, production: Lanes, proof: Adoption, witness: Witness, verdict: Verdict, error: Exception) -> Never:
        retry = isinstance(error, Waiting) and not isinstance(error, (NeedsOperator, RefreshWaiting))
        if retry:
            raise error
        address = web_address_of(proof.product, "production")
        try:
            route = production.read(ROUTES_ONLY).proxy.route_of(address)
            committed = verdict is Verdict.COMMITTED or self.release_verdict(production, address, witness) is Verdict.COMMITTED
        except (ContainerHostError, ProxyError) as unread:
            raise Waiting(f"The recovery cannot yet read the production route. {unread}") from error
        if committed:
            self.hold_committed_adoption(production, route, proof.product, witness, error)
        if verdict is not Verdict.NONE or not owns_maintenance(route, witness):
            raise error
        self.reopen_legacy(production, proof, witness)
        raise ReturnedToLegacy(f"{error} The unchanged legacy site is back in service.") from error

    def require_closed_route(self, route: LaneRoute, witness: Witness, error: Exception) -> None:
        if isinstance(error, RefreshWaiting):
            raise error
        if not owns_maintenance(route, witness):
            raise Waiting(f"The committed site will be checked again. {error}") from error
        if not is_loaded_as_written(route) or route.sends_visitors_to != BACK_SOON:
            raise Waiting("Waiting for Back soon to load before stopping the new site.") from error

    def hold_committed_adoption(
        self, production: Lanes, route: LaneRoute, product: str, witness: Witness, error: Exception
    ) -> Never:
        self.require_closed_route(route, witness, error)
        try:
            scope = Scope(lane=(product, "production"), storage=False)
            lane = production.read(scope).lane(product, "production")
            if lane.route.installed == route.installed and is_loaded_as_written(lane.route):
                self.stop_adoption_candidate(production, lane, witness)
        except (ContainerHostError, ProxyError) as stop:
            witness.tell("Stop the new site behind Back soon", str(stop))
        reason = f"{error} The new data is kept. Once this is fixed, choose Try again."
        raise ReleaseRecoveryWaiting(reason) from error

    def adoption_verdict(self, production: Lanes, proof: Adoption, accepted: AcceptedRelease, witness: Witness) -> Verdict:
        try:
            verdict = self.release_verdict(production, web_address_of(proof.product, "production"), witness)
        except (ContainerHostError, ProxyError) as error:
            raise Waiting(f"The release gate could not be read. {error}") from error
        if accepted.switch_recorded and verdict is not Verdict.COMMITTED:
            reason = "The gate could not confirm the new site's switch. The new data is kept."
            raise ReleaseRecoveryWaiting(reason)
        cancelled = witness.cancel_asked()
        if verdict is Verdict.ABANDONED or (cancelled and verdict is Verdict.NONE):
            self.end_legacy_recovery(production, proof, witness, cancelled=cancelled)
        return verdict

    def check_legacy_backup(
        self,
        source: ContainerHost,
        candidate: LaneBuild,
        lane: LaneReading,
        invitation: ReleaseInvitation,
        proof: Adoption,
        witness: Witness,
        *,
        paused: bool,
    ) -> None:
        parts = source_parts(source, proof, paused=paused)
        try:
            guest = self.bind_legacy_storage(source, accepted_layout(parts, proof))
            guest.snapshot_volumes()
            if not paused and guest.storage_busy():
                raise RefreshWaiting(OTHER_BACKUP, "Launchplane")
        except (GuestBackupError, OSError) as error:
            raise RefreshWaiting(str(error), "Storage operator") from error
        self.check_release_backup(
            source,
            candidate,
            lane,
            None,
            invitation,
            witness,
            first=True,
            first_database=True,
            in_maintenance=paused,
            snapshot=paused,
        )

    @staticmethod
    def check_adoption_snapshot(check: Callable[[], None], source: ContainerHost, proof: Adoption) -> None:
        try:
            check()
        except RefreshWaiting as error:
            if isinstance(error.__cause__, GuestSnapshotPending):
                rows = source_parts(source, proof, paused=True)
                stopped_pair(rows, proof)
                stopped = max(
                    TypeAdapter(AwareDatetime).validate_python(OBJECT.validate_python(row.get("State")).get("FinishedAt"))
                    for row in rows.values()
                )
                if datetime.now(UTC) - stopped <= timedelta(seconds=2 * REQUEST_TIMEOUT):
                    raise Waiting(str(error)) from error
            raise Stopped(str(error)) from error
        except GuestBackupTaskFailed as error:
            raise Stopped(str(error)) from error

    def end_legacy_recovery(self, production: Lanes, proof: Adoption, witness: Witness, *, cancelled: bool) -> Never:
        self.reopen_legacy(production, proof, witness)
        if cancelled:
            raise Cancelled(PutBack())
        raise ReturnedToLegacy("The adoption did not switch. The unchanged legacy site is back in service.")

    def check_adoption(self, source: ContainerHost, lane: LaneReading, proof: Adoption, witness: Witness) -> None:
        storage = source.lane_storage()
        if storage.overlay("adoption-receipt", proof.stage, "record") != proof.model_dump_json():
            raise Stopped("The live rehearsal changed. Request a new release review.")
        check_destination(source, proof)
        if any(part.generation != witness.generation for part in (*lane.instances, *lane.background_services, *lane.data_sets)):
            raise Stopped("Production has another managed instance or data set. Nothing was switched.")
        paused = owns_maintenance(lane.route, witness)
        if not paused:
            check_serving_route(lane, proof)
        source_parts(source, proof, paused=paused)

    def pause_legacy(self, production: Lanes, lane: LaneReading, proof: Adoption, witness: Witness) -> None:
        source = production.host
        if not isinstance(source, ContainerHost):
            raise NeedsOperator("The adoption needs the assigned Docker executor.")
        route = lane.route
        if not owns_maintenance(route, witness):
            self.require_release_close(self.store.release_permission(witness.generation))
            action = EditRoute(lane.web_address, BACK_SOON, route.installed, was=route.written, public_host=route.public_host)
            taken_and_told(action, production.take, witness, back=False)
        paused = production.read(ROUTES_ONLY).proxy.route_of(lane.web_address)
        if not owns_maintenance(paused, witness):
            raise Waiting("Launchplane could not pin the legacy maintenance route.")
        production.proxy.await_route(lane.web_address, BACK_SOON, enabled=True, public_host=paused.public_host)
        source_parts(source, proof, paused=True)
        for part in (*proof.jobs, proof.web, proof.database):
            witness.hold()
            self.legacy_restart_policy(source, part.container, RestartPolicy(name="no", retries=0))
            if part == proof.database:
                witness.hold()
                source.stop_database(part.container)
            else:
                source.stop_part(part.container, witness)
        stopped_pair(source_parts(source, proof, paused=True), proof)

    @staticmethod
    def legacy_restart_policy(source: ContainerHost, container: str, policy: RestartPolicy) -> None:
        with attempting("Setting the accepted legacy restart policy", source.address):
            restart: Any = {"Name": policy.name, "MaximumRetryCount": policy.retries}
            source.client.containers.get(container).update(restart_policy=restart)  # pyright: ignore[reportUnknownMemberType]

    @staticmethod
    def bind_legacy_storage(source: ContainerHost, legacy: StoppedPair) -> GuestBackup:
        guest = source.open_guest_backup()
        if guest is None:
            raise Stopped("Production needs the existing checked backup binding.")
        for folder in legacy.folders:
            guest.bind_folder(str(folder))
        return guest

    @staticmethod
    def place_live_pair(source: ContainerHost, product: Product, proof: Adoption, data_set: str, witness: Witness) -> None:
        storage = source.lane_storage()
        if product.database is None:
            raise Stopped("The accepted adoption has no database image.")
        parts = source_parts(source, proof, paused=True)
        legacy = stopped_pair(parts, proof)
        BedLanes.bind_legacy_storage(source, legacy)
        owner = f"{proof.product}/production"
        stopped_at = [OBJECT.validate_python(parts[part.container].get("State")).get("FinishedAt") for part in proof.parts]
        receipt = digest([proof.model_dump(mode="json"), witness.generation, stopped_at])
        ready = storage.overlay("adoption-begin", data_set, "record", owner, witness.generation, receipt)
        if ready != "ready":
            folder = storage.directory(data_set)
            fence_loader(source, folder / "incoming")
            witness.hold()
            storage.overlay("adoption-reset", data_set, "record", owner, witness.generation)
            load_stopped_pair(source, legacy, product.database.image, folder / "incoming", hold=witness.hold)
            latest = source_parts(source, proof, paused=True)
            if stopped_pair(latest, proof) != legacy or any(
                OBJECT.validate_python(parts[part.container].get("State")).get("FinishedAt")
                != OBJECT.validate_python(latest[part.container].get("State")).get("FinishedAt")
                for part in proof.parts
            ):
                raise Stopped("A legacy writer changed during the final load. Nothing was switched.")
            witness.hold()
            storage.overlay("adoption-finish", data_set, "record", owner, receipt, "files" if proof.keeps_files else "database")
        source.create_data_set_volume(proof.product, "production", data_set, generation=witness.generation)
        if proof.keeps_files:
            source.create_data_set_volume(proof.product, "production", data_set, files=True, generation=witness.generation)

    def reopen_legacy(self, production: Lanes, proof: Adoption, witness: Witness) -> None:
        if not isinstance(production.host, ContainerHost) or not isinstance(production.proxy, TraefikProxy):
            raise NeedsOperator("Could not confirm the production host for legacy recovery.")
        source, proxy = production.host, production.proxy
        address = web_address_of(proof.product, "production")
        witness.hold()
        try:
            verdict = production.gate(witness).abandon(address, witness.generation).verdict
        except (ContainerHostError, ProxyError) as error:
            raise Waiting(f"The release gate could not confirm legacy recovery. {error}") from error
        if verdict is not Verdict.ABANDONED:
            raise NeedsOperator("The adopted site may have taken writes. Keep its data and ask the Director to recover it.")
        scope = Scope(lane=(proof.product, "production"), storage=False)
        lane = production.read(scope).lane(proof.product, "production")
        route = lane.route
        public_host = lane_public_host(proof.address)
        reopened = (
            route.written == proof.web_name
            and route.installed_by.partition(" ")[0] == witness.generation
            and route.public_host == public_host
        )
        try:
            if not reopened and not owns_maintenance(route, witness):
                check_serving_route(lane, proof)
                return
            parts = source_parts(source, proof, paused=True, returning=witness.commanded("start"))
            self.stop_adoption_candidate(production, lane, witness)
            source.start_part(proof.database.container, witness)
            legacy = accepted_layout(parts, proof)
            self.await_legacy_database(source, proof.database.container, legacy.login, legacy.database)
            witness.hold()
            source.start_part(proof.web.container, witness)
            proxy.await_steady_http(proof.web_name, production.read_product(proof.product).health_path, proof.port)
            witness.hold()
            if (
                not reopened
                and proxy.edit(
                    address,
                    witness.generation,
                    witness.attempt,
                    route.installed.rstrip("\n"),
                    proof.web_name,
                    proof.port,
                    events=proof.events,
                    public_host=public_host,
                )
                == LOST
            ):
                raise ContainerHostRefused("The route changed during recovery. Check the site's serving route.")
            for part in proof.jobs:
                source.start_part(part.container, witness)
            restored = production.read(scope).lane(proof.product, "production").route
            if not is_loaded_as_written(restored) or restored.sends_visitors_to != proof.web_name:
                raise Waiting("Waiting for the unchanged legacy site's route to load.")
            for part in proof.parts:
                witness.hold()
                self.legacy_restart_policy(source, part.container, part.restart)
            witness.hold()
            self.retire_adoption_candidate(production, lane, witness)
        except (ContainerHostError, ProxyError, CheckFailed, ValueError) as error:
            raise NeedsOperator("The unchanged legacy site could not be verified for automatic recovery.") from error

    @staticmethod
    def stop_adoption_candidate(production: Lanes, lane: LaneReading, witness: Witness) -> None:
        if any(part.generation != witness.generation for part in (*lane.instances, *lane.background_services, *lane.data_sets)):
            raise ContainerHostRefused("An unexpected managed instance or data set prevents recovery.")
        for part in (*lane.background_services, *lane.instances):
            if part.state != InstanceState.STOPPED:
                production.host.stop_part(part.container, witness)
        for database in lane.databases:
            if database.state != InstanceState.STOPPED:
                production.host.stop_database(database.container)
        observed = production.read(Scope(lane=(lane.product, lane.lane), storage=False)).lane(lane.product, lane.lane)
        parts = (*observed.instances, *observed.background_services, *observed.databases)
        if any(part.state != InstanceState.STOPPED for part in parts):
            raise ContainerHostRefused("The fenced candidate could not be read back stopped.")

    @staticmethod
    def await_legacy_database(source: ContainerHost, container: str, login: str, database: str) -> None:
        deadline = source.clock() + 60
        while not source.run_in(container, ["pg_isready", "--username", login, "--dbname", database]).succeeded:
            if source.clock() >= deadline:
                raise ContainerHostRefused("The legacy database did not finish restarting.")
            source.sleep(1)

    @staticmethod
    def retire_adoption_candidate(production: Lanes, lane: LaneReading, witness: Witness) -> None:
        if not isinstance(production.host, ContainerHost):
            raise NeedsOperator("Could not confirm the executor for adoption cleanup.")
        for part in (*lane.background_services, *lane.instances):
            production.take(Retire(part.container), witness)
        description = production.read_product(lane.product)
        if description.database is not None:
            name = f"adopted-{witness.generation}"
            fence_loader(production.host, production.host.lane_storage().directory(name) / "incoming")
        production.host.discard_restores(lane.product, lane.lane, witness.generation)

    def private_destination_proof(
        self,
        host: ContainerHost,
        target: LaneBuild,
        description: Product,
        original: Product | None,
        route: LaneRoute,
        verdict: Verdict,
        witness: Witness,
        *,
        settings_only: bool,
    ) -> tuple[DestinationChecks, str | None]:
        unread = description.odoo_bundle is None if description.odoo else not description.private_names
        if unread or verdict is not Verdict.NONE or witness.cancel_asked():
            return {}, None
        try:
            # An earlier build of a website may not name a destination that the site names today.
            declared = self.store.product(target.product) if settings_only or description.odoo is None else None
            checks = self.changed_destinations(host, target, description, original, declared=declared, settings_only=settings_only)
            return checks, None
        except (Stopped, ContainerHostRefused, ProductError) as error:
            if not owns_maintenance(route, witness):
                raise
            return {}, str(error)

    @staticmethod
    def private_values(
        host: ContainerHost, target: LaneBuild, product: Product, *, validate_empty: bool = False
    ) -> dict[str, bytes]:
        aimed = target.model_copy(update={"run": product.run_for(target.lane)})
        if product.odoo_bundle is not None:
            return host.odoo_private_values(aimed, validate_empty=validate_empty, names=product.private_names)
        values = host.read_private_variables(aimed, {name: name for name in product.operator_names})
        return {name: value.encode() for name, value in values.items()}

    @staticmethod
    def changed_destinations(
        host: ContainerHost,
        target: LaneBuild,
        description: Product,
        previous: Product | None,
        *,
        declared: Product | None = None,
        settings_only: bool = False,
    ) -> DestinationChecks:
        # The host operator can edit a website's first files in place, so only a saved version shows what it served with.
        known = previous is not None and (previous.odoo is not None or previous.odoo_bundle is not None)
        old = BedLanes.private_values(host, target, previous) if previous and known else {}
        if previous is not None:
            old = {name: value for name, value in old.items() if previous.uses_of(name) == description.uses_of(name)}
        new = BedLanes.private_values(host, target, description, validate_empty=settings_only)
        destinations = dict(description.destinations)
        if declared is not None:
            # A check reads the settings its own build uses. On Keys, today's decides wherever it reads the same ones.
            for name, check in declared.destinations.items():
                same_use = settings_only and declared.uses_of(name) == description.uses_of(name)
                if same_use or destinations.get(name) is None:
                    destinations[name] = check
        checks: DestinationChecks = {}
        for name, check in destinations.items():
            if name not in new or compare_digest(old.get(name, b""), new[name]):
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
        snapshot: bool = True,
    ) -> None:
        try:
            if isinstance(proof, InvitationBackup) and source.address == self.scratch.address:
                raise RefreshWaiting("Testing and production need separate writable LXC storage.", "Storage operator")
            if isinstance(proof, InvitationBackup) or (first and not shared_bot_host):
                self.require_separate_production(source)
            guest = source.open_guest_backup()
            if guest is not None and (first_database or (serving is not None and serving.data_set is not None)):
                guest.bind_data_volume(source.lane_storage().filesystem())
            elif guest is not None and shared_bot_host:
                guest.bind_folder(source.bot_state_folder(target.product))
        except (GuestBackupError, ContainerHostError, OSError) as error:
            raise RefreshWaiting(str(error), "Storage operator") from error
        self.require_guest_release_backup(
            guest,
            target,
            lane,
            serving,
            proof.registration,
            witness,
            first=first,
            capture=capture,
            in_maintenance=in_maintenance,
            snapshot=snapshot,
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
        snapshot: bool = True,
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
        closed = in_maintenance or (first and lane.route.sends_visitors_to is None)
        site_state = "Production is closed." if closed else "Production still serves."
        try:
            if guest is None:
                raise RefreshWaiting("The release backup requires the Proxmox connection in the executor.", "Storage operator")
            check_guest_release_backup(
                guest,
                facts,
                partial(self.store.release_backup_task, witness.generation),
                partial(self.store.record_release_backup_task, witness.attempt),
                site_state,
            )
            if snapshot or facts.data_set:
                check_release_storage(guest, facts, in_maintenance=in_maintenance)
        except GuestBackupTaskFailed:
            raise
        except (GuestBackupError, OSError) as error:
            raise RefreshWaiting(str(error), "Storage operator") from error

    def release_source(self, accepted: AcceptedRelease, lane: LaneReading, verdict: Verdict, witness: Witness) -> ReleaseSource:
        original = accepted.temporary_hotfix and lane.route.in_maintenance and not owns_maintenance(lane.route, witness)
        if not original or verdict != Verdict.NONE or witness.cancel_asked():
            instance, writes = self.original_release_instance(
                lane, verdict, witness, first=accepted.first_production, old_site=accepted.old_site
            )
            return ReleaseSource(instance, writes, "")

        with self.store.transaction() as env:
            registration = self.store.registration(env, lane.product, accepted.invitation.registration)
            failed, instance = closed_release(registration, lane)
            if failed.stands not in (Stands.FAILED, Stands.CANCELLED, Stands.REPLACED):
                raise NeedsOperator("The failed release still owns production. Open its request.")
            previous = str(failed.generation)
        _, writes = self.store.release_recovery(witness.generation, instance.container)
        return ReleaseSource(instance, writes, previous)

    def original_release_instance(
        self,
        lane: LaneReading,
        verdict: Verdict,
        witness: Witness,
        *,
        first: bool = False,
        old_site: OldSite | None = None,
    ) -> tuple[RunningInstance | None, ReleaseWriteCheck]:
        if first:
            if verdict is Verdict.NONE and not lane.is_unopened(witness.generation, old_site):
                raise Stopped("Production is no longer empty. Request a new Prelaunch release from its serving build.")
            return None, self.store.release_recovery(witness.generation)[1]
        active = lane.active
        original, writes = self.store.release_recovery(
            witness.generation, active.container if verdict is Verdict.NONE and active else None
        )
        serving = active
        if verdict is Verdict.COMMITTED or lane.route.in_maintenance:
            candidates = [
                part
                for part in lane.instances
                if part.container == original and part.generation != witness.generation and not part.is_update
            ]
            serving = candidates[0] if len(candidates) == 1 else None
        if serving is None and verdict is not Verdict.COMMITTED and (lane.route.in_maintenance or not witness.cancel_asked()):
            raise NeedsOperator("The original instance could not be identified for recovery.")
        return serving, writes

    def verify_release_copy(
        self,
        action: VerifyReleaseBackup,
        proof: ReleaseInvitation,
        check_host_backup: Callable[[], None],
        *,
        settings_only: bool = False,
    ) -> None:
        if settings_only:
            check_host_backup()
            return
        if not isinstance(proof, (InvitationBackup, RollbackProof)):
            raise Stopped("The website release candidate has unexpected testing data.")
        if isinstance(proof, RollbackProof) or proof.snapshot is None:
            if not action.switching:
                check_host_backup()
            return
        if not proof.snapshot.is_from_production(action.facts):
            raise Stopped("Production changed after this version was checked on its data. Request the release again.")
        if action.switching:
            self.require_tested_release(proof)
        else:
            check_host_backup()
            self.require_invitation_backup(proof)

    @staticmethod
    def release_verdict(production: Lanes, address: str, witness: Witness, *, first: bool = False) -> Verdict:
        if first:
            route = production.read(ROUTES_ONLY).proxy.route_of(address)
            if not route.proxy_runs and route.file is None and route.loaded is None:
                return Verdict.NONE
        return production.gate(witness).verdict(address, witness.generation).verdict

    def require_release_start(
        self,
        accepted: AcceptedRelease,
        serving: RunningInstance | None,
        generation: str,
        check_host_backup: Callable[[], None],
        *,
        resuming: bool = False,
    ) -> ReleaseInvitation:
        invitation = accepted.invitation
        if (
            not (accepted.rollback or accepted.settings_change)
            and (odoo := accepted.description.odoo)
            and odoo.website_path
            and not accepted.public_address
        ):
            raise Stopped(PUBLIC_ADDRESS_REQUIRED)
        if (
            not accepted.first_production
            and not isinstance(invitation, AdoptionInvitation)
            and (
                serving is None
                or serving.build != accepted.baseline
                or (accepted.baseline_generation is not None and serving.generation != accepted.baseline_generation)
            )
        ):
            raise Stopped("Production changed since the release was reviewed.")
        self.require_release_close(self.store.release_permission(generation, starting=not resuming))
        untested = isinstance(invitation, InvitationBackup) and not (invitation.snapshot or resuming or accepted.temporary_hotfix)
        if untested and not accepted.retry:
            raise Stopped("This version has not passed on Testing with fresh production data. Request the release again.")
        stateless = isinstance(invitation, WebsiteInvitation) or (accepted.rollback and accepted.description.guest_backup_only)
        if stateless and not accepted.first_production and not accepted.settings_on_copy:
            if serving is None or serving.data_set is not None:
                raise Stopped("Production has a data set. Request a new release review.")
        elif accepted.rollback and (serving is None or not serving.data_set or accepted.description.database is None):
            raise Stopped("The rollback needs the data serving production and an earlier build that can use it.")
        elif (
            isinstance(invitation, InvitationBackup)
            and invitation.snapshot is not None
            and (serving is None or not invitation.snapshot.is_from_production(serving))
        ):
            raise Stopped("Production changed after this version was checked on its data. Request the release again.")
        check_host_backup()
        proof = invitation
        if isinstance(invitation, InvitationBackup) and (invitation.snapshot is not None or untested):
            proof = self.require_tested_release(
                invitation,
                retry_generation=generation if accepted.retry else None,
            )
            if serving is None or proof.snapshot is None or not proof.snapshot.is_from_production(serving):
                raise Stopped("Production changed after this version was checked on its data. Request the release again.")
        return proof

    def require_tested_release(
        self,
        proof: InvitationBackup,
        *,
        retry_generation: str | None = None,
    ) -> InvitationBackup:
        try:
            self.require_invitation_backup(proof)
            return proof
        except RefreshWaiting as waiting:
            if retry_generation is None:
                raise
            try:
                return self.retest_release(proof, retry_generation)
            except Stopped:
                raise waiting from None

    def retest_release(self, proof: InvitationBackup, generation: str) -> InvitationBackup:
        try:
            testing = self.testing_for_invitation(proof.product, proof.build)
        except RefreshWaiting:
            raise
        except Stopped as error:
            raise RefreshWaiting(
                "The release needs this build on Testing, checked on current production data.", "Testing operator"
            ) from error
        tested = self.tested_proof(testing, proof.registration, proof.build, datetime.now(UTC))
        if tested is None:
            raise RefreshWaiting("The release needs this build checked on current production data.", "Testing operator")
        proof = replace(tested, invited_at=proof.invited_at)
        self.require_invitation_backup(proof)
        self.store.bind_retry_backup(generation, proof)
        return proof

    def require_invitation_backup(self, proof: InvitationBackup) -> None:
        if (
            proof.snapshot is None
            or proof.snapshot.needs_refresh_at(proof.invited_at)
            or not self.store.can_use_replica(proof.registration, proof.snapshot)
        ):
            raise RefreshWaiting("The invitation's tested backup is no longer verified.", "Storage operator")

    @override
    def move(
        self, target: LaneBuild, generation: str, attempt: int, witness: Witness = NOBODY, *, recover_first: bool = False
    ) -> MoveResult:
        if PREVIEW.fullmatch(target.lane):
            return self.move_preview(target, generation, attempt, witness)
        self.store.check_writer_host(target.product)
        if target.lane == "production":
            accepted = self.store.accepted_release(generation)
            if accepted is None:
                raise Stopped("Production needs a recorded Client decision bound to its verified backup.")
            return self.accepted_move(target, accepted, witness)
        original = self.store.settings_before_testing_move(generation) if target.lane == "testing" else None
        if target.lane == "testing":
            if not witness.cancel_asked() and (tested := self.proven_testing(target, generation)):
                return unmoved(tested)
            target = target.model_copy(update={"public_host": self.store.configured_public_host(target.product, target.lane)})
        return self.move_with_backup(
            target, generation, attempt, witness, original=original, testing_settings_change=original is not None
        )

    def proven_testing(self, target: LaneBuild, generation: str) -> LaneReading | None:
        if not self.store.is_release_request(generation):
            return None
        testing = self.read(Scope(lane=(target.product, target.lane), storage=False)).lane(target.product, target.lane)
        active = testing.active
        if (
            active is None
            or active.build != target.build
            or active.other_image
            or not isinstance(active.generation, str)
            or not self.store.passed_on_testing(target.product, active.generation)
        ):
            raise Stopped("Testing isn't running this build, or it didn't pass there. Put it on Testing, then request the release.")
        self.require_fit_testing(testing, self.operation_product(target.product, generation))
        return testing

    @staticmethod
    def require_fit_testing(testing: LaneReading, product: Product) -> None:
        if unfit := unfit_to_serve(judge(testing, product, None)):
            raise Stopped(f"Testing runs this build, but something there is wrong: {'; '.join(unfit)}.")

    def move_preview(self, target: LaneBuild, generation: str, attempt: int, witness: Witness) -> MoveResult:
        try:
            address = web_address_of(target.product, target.lane)
            if witness.cancel_asked() and self.gate(witness).abandon(address, generation).verdict is Verdict.ABANDONED:
                try:
                    self.operation_product(target.product, generation)
                except MissingProductRegistration:
                    return self.put_back_preview(target, generation, attempt, witness)
                except ProductError as error:
                    raise CouldNotPutBack(str(error)) from error
            self.store.check_writer_host(target.product)
            public_host = self.store.configured_public_host(target.product, target.lane)
            target = target.model_copy(update={"public_host": public_host})
            if not witness.cancel_asked():
                lane = self.preview_lane(target, generation, witness)
                if lane.is_unopened(generation) and (result := self.new_preview(target, generation, attempt, witness)):
                    return result
            before = self.before_new_sign_in(target, generation)
            return self.move_with_backup(
                target,
                generation,
                attempt,
                witness,
                recover_first=target.published,
                original=before,
                testing_settings_change=before is not None,
            )
        except LoginRemovalRefused as error:
            problems = self.start_old_copy(target.product, target.lane, witness)
            raise LoginRemovalRefused(" ".join((str(error), *problems))) from error
        except (Cancelled, CouldNotPutBack) as error:
            removed, _ = self.discard_preview_restores(target.product, target.lane, generation, witness, putting_back=True)
            if isinstance(error, Cancelled):
                error.put_back.data_sets_kept = [name for name in error.put_back.data_sets_kept if name not in removed]
            if problems := self.start_old_copy(target.product, target.lane, witness):
                raise CouldNotPutBack(" ".join((str(error), *problems))) from error
            raise

    def take(self, action: Action, witness: Witness, *, behind_back_soon: bool = False) -> HostEvent:
        if isinstance(action, StartInstance) and PREVIEW.fullmatch(action.target.lane):
            old = self.routed_copy(action.target.product, action.target.lane)
            if old and old.state == InstanceState.RUNNING and takes_its_place(self.store, self.scratch, witness.generation):
                self.scratch.stop_part(old.container, witness)
        return super().take(action, witness, behind_back_soon=behind_back_soon)

    def routed_copy(self, product: str, name: str) -> RunningInstance | None:
        lane = self.read(Scope(lane=(product, name), storage=False)).lane(product, name)
        return next((part for part in lane.instances if part.container == lane.route.written), None)

    # An old copy that stopped for a new one serves again when the new one did not take its place.
    def start_old_copy(self, product: str, lane: str, witness: Witness) -> list[str]:
        try:
            old = self.routed_copy(product, lane)
            if old and old.state == InstanceState.STOPPED:
                witness.hold()
                self.scratch.start_part(old.container, witness)
        except ContainerHostRefused as error:
            return [f"Launchplane couldn't start the previous version again. {error}"]
        return []

    def discard_preview_restores(
        self, product: str, lane: str, generation: str, by: Witness, *, putting_back: bool = False
    ) -> tuple[set[str], list[str]]:
        refusals: list[str] = []
        if self.scratch.storage is None:
            return set(), refusals
        by.hold()
        if self.gate(by).verdict(web_address_of(product, lane), generation).verdict is Verdict.COMMITTED:
            return set(), refusals

        def tell_result(name: str, reason: str | None) -> None:
            deletion = f"delete restored data set {name}"
            if reason is not None:
                refusals.append(f"The restored data set {name} was kept: {reason}")
                by.tell(deletion, reason)
            else:
                by.tell(f"{deletion}{TO_PUT_BACK}" if putting_back else deletion, None)

        try:
            removed: set[str] = self.scratch.discard_restores(product, lane, generation, on_result=tell_result)
        except ContainerHostRefused as error:
            refusals.append(str(error))
            by.tell("read the preview restores", str(error))
            removed = set()
        return removed, refusals

    def preview_lane(self, target: LaneBuild, generation: str, witness: Witness) -> LaneReading:
        reading = self.read(
            Scope(lane=(target.product, target.lane)),
            select=partial(self.store.prove_preview, generation, target=target),
        )
        lane = reading.lane(target.product, target.lane)
        route = lane.route
        if isinstance(route.file, Unread):
            raise Stopped(str(route.file))
        if route.in_maintenance and not lane.instances and not witness.cancel_asked():
            self.gate(witness)
            action = EditRoute(lane.web_address, None, route.installed, BACK_SOON)
            if not isinstance(taken_and_told(action, self.take, witness, back=False), EditRoute):
                raise Stopped("The preview route changed. Retry the move.")
            self.proxy.await_route(lane.web_address, None)
            return replace(lane, route=LaneRoute(None, None))
        return lane

    def new_preview(self, target: LaneBuild, generation: str, attempt: int, witness: Witness) -> MoveResult | None:
        product = self.operation_product(target.product, generation)
        if product.odoo is None or (source := self.preview_source(target.product, witness)) is None:
            return None
        self.check_deployment_room(target.product, target.lane, product, witness)
        self.scratch.discard_restores(target.product, target.lane, generation)
        prepared = target.model_copy(update={"run": product.run, "settings_revision": product.settings_revision_for(target.lane)})

        def take(action: Action, by: Witness) -> HostEvent:
            if not isinstance(action, RestoreDataSet):
                return self.take(action, by)
            with self.store.turn(target.product, "testing") as held:
                # A refresh may have given Testing another copy or another sign-in since this preview was asked for.
                if (
                    held is None
                    or self.preview_source(target.product, witness) != source
                    or not held()
                    or self.store.take_testing_sign_in(generation)
                ):
                    raise RefreshWaiting(TESTING_IS_CHANGING, "Launchplane")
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
        *,
        private: bool = False,
    ) -> MoveResult:
        prefix = "refresh" if target.lane == "testing" else "preview"
        fresh = FreshNames(self.name_fresh(target).container, f"{prefix}-{generation}-{attempt}")

        def decide(judged: Judgement, done: tuple[HostEvent, ...], cancel: Cancel | None) -> Decision:
            move = self.release(judged, done, target, product, generation, attempt, witness, fresh=fresh)
            self.check_public_host(move, cancel)
            return decide_refresh(move, cancel, source, private=private)

        return settle(*self.judging(target.product, target.lane, product, Work.REFRESH), decide, take, witness)

    # A preview that began as a new site has no copied sign-in to change.
    def before_new_sign_in(self, target: LaneBuild, generation: str) -> Product | None:
        if (before := self.store.product_before_new_sign_in(generation)) is None:
            return None
        lane = self.read(Scope(lane=(target.product, target.lane))).lane(target.product, target.lane)
        found = lane.data_set(lane.active.data_set) if lane.active else None
        return before if found is not None and self.scratch.inspect_data(found).testing_copy else None

    def testing_is_changing(self, product: str) -> bool:
        with self.store.transaction() as env:
            return bool(records(env, MoveRequest).search_count(active_lane_request_domain(product, "testing"), limit=1))

    def preview_source(self, product: str, witness: Witness = NOBODY) -> Snapshot | None:
        from .hosts import lane_host

        with self.store.transaction() as env:
            host = lane_host(env, product, "testing")
        if host is not None and host.address != self.scratch.address:
            raise Stopped("Place this preview on the testing host to use its checked data.")
        self.gate(witness)
        changing = self.testing_is_changing(product)
        testing = self.read(Scope(lane=(product, "testing"), storage=False)).lane(product, "testing")
        data_set = serving_data_set(testing)
        if isinstance(data_set, Unread):
            # While a move or refresh switches Testing, it serves nothing to copy from. It may also have ended since the reading.
            if changing or self.testing_is_changing(product):
                raise RefreshWaiting(TESTING_IS_CHANGING, "Launchplane")
            raise Stopped(str(data_set))
        if data_set is not None:
            return self.scratch.lane_storage().testing_preview(product, self.store.product_registration(product), data_set)
        return None

    @override
    def refresh(self, request: Request, attempt: int, witness: Witness = NOBODY) -> MoveResult:
        if request.lane != "testing":
            raise Stopped("Only a product testing lane can refresh from a replica.")
        try:
            return self.refresh_testing(request, attempt, witness)
        except (Stopped, ContainerHostError, ProxyError) as error:
            try:
                retired = self.retire_refresh_candidate(request, attempt, witness)
            except (Stopped, ContainerHostError, ProxyError) as cleanup_error:
                # Keep the attempt working until the gate and the candidate are known.
                wait = NeedsOperator if any(isinstance(each, NeedsOperator) for each in (error, cleanup_error)) else Waiting
                raise wait(
                    f"{error} Could not confirm retirement of the unpublished testing copy. {cleanup_error}"
                ) from cleanup_error
            if not retired and isinstance(error, RefreshWaiting):
                raise Waiting(str(error)) from error
            unread = isinstance(error, (ContainerHostError, ProxyError)) and not isinstance(error, ContainerHostRefused)
            if retired and unread and request.work is Work.CHECK:
                # Its copy is gone, so a newer version or a fix may reach Testing before the next try.
                raise RefreshWaiting(str(error), "Testing operator") from error
            raise

    def retire_refresh_candidate(self, request: Request, attempt: int, witness: Witness) -> bool:
        lane = (request.product, request.lane, request.generation, attempt)
        if self.fence(*lane, witness).verdict is not Verdict.NONE:
            return False
        self.clean_up(*lane, witness, logins=False)
        self.scratch.discard_restores(request.product, request.lane, request.generation)
        return True

    def refresh_testing(self, request: Request, attempt: int, witness: Witness) -> MoveResult:
        product, lane, generation = request.product, request.lane, request.generation
        description = self.operation_product(product, generation)
        verdict = self.gate(witness).verdict(web_address_of(product, lane), generation).verdict
        reading = self.read(Scope(lane=(product, lane), storage=False)).lane(product, lane)
        active = reading.active
        if verdict is not Verdict.COMMITTED:
            self.scratch.discard_restores(product, lane, generation)
        needs_source = verdict is Verdict.NONE and not witness.cancel_asked()
        if needs_source:
            self.check_refresh_source(request, description, reading)
            if request.legacy_import is None and self.empty_prelaunch_source(request):
                return unchanged_refresh(reading, witness)
        if verdict is Verdict.COMMITTED:
            description = self.store.staged_refresh_settings(request, self.store.product(product))
        replica = self.refresh_backup(request, description, witness) if needs_source else None
        target = LaneBuild(
            product=product,
            lane=lane,
            build=(active.build if active else None) or "",
            run=description.run_for(lane),
            published=True,
            settings_revision=description.settings_revision_for(lane),
            public_host=None if description.single_instance else self.store.configured_public_host(product, lane),
        )
        return self.restore_testing_candidate(request, attempt, witness, target, description, replica)

    def restore_testing_candidate(
        self, request: Request, attempt: int, witness: Witness, target: LaneBuild, description: Product, replica: Snapshot | None
    ) -> MoveResult:
        generation = request.generation
        cancelled = None
        try:
            take = partial(self.take_refresh, request, replica, description.lane_settings())
            private = request.work is Work.CHECK
            result = self.restore_copy(target, description, generation, attempt, witness, replica, take, private=private)
        except Cancelled as error:
            cancelled = error
            raise
        finally:
            if self.gate(witness).verdict(web_address_of(target.product, target.lane), generation).verdict is not Verdict.COMMITTED:
                removed = self.scratch.discard_restores(target.product, target.lane, generation)
                if cancelled is not None:
                    cancelled.put_back.data_sets_kept = [name for name in cancelled.put_back.data_sets_kept if name not in removed]
        if result.outcome == Outcome.CHECKED and replica is not None:
            if not self.retire_refresh_candidate(request, attempt, witness):
                raise Waiting("The check was stopped before its copy was gone.")
            self.store.record_pass(request, replica, target.settings_revision)
        if result.outcome == Outcome.SWITCHED:
            self.confirm_refresh(request, result, witness)
        return result

    def refresh_backup(self, request: Request, description: Product, witness: Witness) -> Snapshot:
        self.check_deployment_room(request.product, request.lane, description, witness)
        return self.backup_for_refresh(request, witness)

    def check_refresh_source(self, request: Request, description: Product, reading: LaneReading) -> None:
        if request.work is not Work.CHECK:
            self.check_hold(request, self.store.refresh_hold(request.generation))
        if description.database is None:
            raise Stopped("This product has no testing data to refresh.")
        if not description.cleans_copies:
            raise Stopped("This product does not declare how to scrub a restored data set.")
        if request.legacy_import and (description.testing_settings or description.background_service):
            raise Stopped("Clear testing connections, settings and jobs before importing a legacy capture.")
        if isinstance(observed := serving_data_set(reading), Unread):
            raise Stopped(str(observed))
        if reading.route.in_maintenance:
            raise Stopped("End testing maintenance before requesting another refresh.")
        active = reading.active
        if active is None or not active.build or request.build not in (None, active.build):
            raise Stopped("Deploy the requested build to testing before requesting another refresh.")

    def empty_prelaunch_source(self, request: Request) -> bool:
        with self.store.transaction() as env:
            product = self.store.registration(env, request.product, request.product_id)
            if product["production_use"] != PRELAUNCH:
                return False
        storage = ProductionStorage.for_product(self.store, request.product)
        if storage is None:
            return False
        with storage.open(self.scratch, reading=True) as source:
            lane = (
                Lanes(source, storage.proxy(source), self.store.product)
                .read(Scope(lane=(request.product, "production"), storage=False))
                .lane(request.product, "production")
            )
            if not lane.is_unopened():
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
            raise Stopped(f"Testing's new route could not be confirmed. The displaced data set {name} was kept.")
        found = lane.data_set(name)
        if found is None:
            return
        if any(part.data_set == name for part in (*lane.instances, *lane.background_services)):
            raise Stopped(f"A part still uses the displaced testing data set {name}. It was kept.")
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
            raise Stopped(
                f"Testing serves its new data. Displaced data set {name} could not be retired or secured: {error}"
            ) from error

    def confirm_refresh(self, request: Request, result: MoveResult, witness: Witness) -> None:
        lane = self.scratch.read_for_move((request.product, request.lane))
        pair = next((each for each in lane.data_sets if each.data_set == result.data_set), None)
        if pair is None or pair.generation != request.generation or request.product_id is None:
            raise Stopped("Could not identify the testing copy that received visitors.")
        storage = self.scratch.lane_storage()
        replica = storage.restored_snapshot(pair.data_set)
        if replica is None or not replica.received or replica.facts.registration != request.product_id:
            raise Stopped("Could not verify which replica supplied the testing copy that received visitors.")
        if request.legacy_import is not None:
            if replica.facts.lane != LEGACY_SOURCE or replica.guid != request.legacy_import:
                raise Stopped("The switched testing copy did not come from this request's legacy capture.")
        elif not (self.store.can_use_replica(request.product_id, replica) or self.store.restore_failed(request.product_id, replica)):
            raise Stopped("The replica that supplied the testing copy no longer has a verified receipt.")
        self.finish_displaced(request, result, witness)
        if request.legacy_import is None:
            self.store.checked_replica(request.product_id, replica)

    def backup_for_refresh(self, request: Request, witness: Witness) -> Snapshot:
        registration = request.product_id
        if registration is None:
            raise Stopped("The refresh has no product registration.")
        if request.legacy_import is not None:
            try:
                return legacy_snapshot(IMPORT_DIRECTORY, request.legacy_import, request.product, registration, request.generation)
            except LegacyImportError as error:
                raise RefreshWaiting(str(error), "Storage operator") from error
        at = datetime.now(UTC)
        production = self.production_for_testing(request.product)
        with self.production_pbs(request.product) as guest:
            archives = guest.restorable_archives(registration)
            since = self.store.live_since(registration)
            found = [copy for copy in archives if copy.is_from_production(production) and (since is None or copy.created >= since)]
            # A seat's test key reaches a copy only through its data, so an earlier backup would lock out a new key.
            if request.product == CONTROL_PRODUCT and request.work is Work.REFRESH:
                found = [copy for copy in found if copy.created >= request.asked_at or copy.facts.generation == request.generation]
            copies = [copy for copy in found if not copy.needs_refresh_at(at)]
            for copy in copies:
                self.store.record_replica(registration, copy)
            if replica := self.store.eligible_replica(registration, copies):
                return replica
            recheck = self.store.replica_to_recheck(registration, copies, request.asked_at)
            if recheck is not None:
                return recheck
            if any(copy.facts.generation == request.generation for copy in copies):
                raise Stopped("The backup taken for this request failed its restore. Ask again to take another.")
            if any(copy.facts.generation == request.generation for copy in archives):
                raise Stopped(
                    "The backup taken for this request is too old or from before production changed. Ask again to take another."
                )
            self.request_refresh_archive(request, production, guest, witness)
        raise RefreshWaiting(BACKING_UP, "Lane worker")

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
            return self.restore_refresh_data(request, replica, action)
        if isinstance(action, Switch):
            return self.switch_refresh(request, replica, settings, action, witness)
        event = self.take(action, witness)
        if isinstance(action, Update) and isinstance(event, UpdateRefused):
            self.refused_restore_check(request, action, replica, witness)
        return event

    def serving_testing_data(self, product: str) -> str | None:
        found = serving_data_set(self.read(Scope(lane=(product, "testing"), storage=False)).lane(product, "testing"))
        return found if isinstance(found, str) else None

    def restore_refresh_data(self, request: Request, replica: Snapshot | None, action: RestoreDataSet) -> RestoreDataSet:
        if request.legacy_import is not None:
            try:
                with legacy_archive(IMPORT_DIRECTORY, action.snapshot) as archive:
                    self.scratch.restore_data_set(action, legacy=archive)
            except (LegacyImportError, GuestBackupError) as error:
                raise RefreshWaiting(str(error), "Storage operator") from error
            return action
        try:
            sharing = self.serving_testing_data(request.product)
            with self.production_pbs(request.product) as guest:
                self.scratch.restore_data_set(action, guest, sharing=sharing)
        except ReplicaDamaged:
            if request.product_id is not None and replica is not None:
                self.store.checked_replica(request.product_id, replica, "The replica could not be restored.")
            raise
        return action

    def switch_refresh(
        self, request: Request, replica: Snapshot | None, settings: dict[str, object], action: Switch, witness: Witness
    ) -> HostEvent:
        if request.legacy_import is not None:
            if replica is None or replica.facts.lane != LEGACY_SOURCE or replica.guid != request.legacy_import:
                raise Stopped("The testing copy's checked legacy source could not be confirmed.")
            self.bind_refresh_switch(request, settings)
            witness.hold()
            return self.take(action, witness)

        with self.store.turn(request.product, "production") as production:
            if production is None:
                raise RefreshWaiting("Production is being changed. Waiting to check testing's data source.", "Lane worker")
            if replica is None:
                raise Stopped("The testing copy's production source could not be confirmed.")
            if not replica.is_from_production(self.production_for_testing(request.product)):
                if replica.facts.generation == request.generation:
                    raise Stopped("Production changed during this refresh. Request a new testing refresh.")
                raise RefreshWaiting("Production changed. Testing needs a fresh copy.", "Lane worker")

            self.bind_refresh_switch(request, settings)
            witness.hold()
            if not production():
                raise Interrupted("The production turn was lost before switching testing.")
            return self.take(action, witness)

    def bind_refresh_switch(self, request: Request, settings: dict[str, object]) -> None:
        active = self.read(Scope(lane=(request.product, request.lane), storage=False)).lane(request.product, request.lane).active
        if active is None or active.data_set is None:
            raise Stopped("The current testing data could not be identified before switching. Check testing and retry.")
        with self.store.before_refresh_switch(request.lane_id) as (held, current):
            self.check_hold(request, held)
            if settings != current:
                raise RefreshWaiting("The testing settings changed while the copy was checked.", "Lane worker")
            self.store.bind_refresh_settings(request, settings, active.data_set)

    def refused_restore_check(self, request: Request, action: Update, replica: Snapshot | None, witness: Witness) -> None:
        witness.hold()
        failed = (
            request.legacy_import is None
            and action.container.endswith("-restore-check")
            and request.product_id is not None
            and replica is not None
        )
        if failed and request.product_id is not None and replica is not None:
            self.store.checked_replica(
                request.product_id, replica, "The restored database and files did not pass their check.", restore_failed=True
            )
        self.scratch.discard_restores(request.product, request.lane, request.generation, only=action.on_data.data_set)
        if failed and not request.build:
            raise RefreshWaiting("The restored copy failed its data check. Trying the next verified backup.", "Lane worker")

    @override
    def end_maintenance(self, product: str, lane: str, witness: Witness = NOBODY) -> MaintenanceResult:
        if lane == "production":
            raise Stopped("Reopen production through the gated release recovery.")
        self.store.check_writer_host(product)
        if PREVIEW.fullmatch(lane):
            self.preview_lane(LaneBuild(product=product, lane=lane, build=""), witness.generation, witness)
        return super().end_maintenance(product, lane, witness)

    def put_back_preview(self, target: LaneBuild, generation: str, attempt: int, witness: Witness) -> MoveResult:
        product = Product()

        def next_step(judged: Judgement, done: tuple[HostEvent, ...], _cancel: Cancel | None) -> Step[PutBack] | CannotPutBack:
            lane = judged.lane
            if BACK_SOON in lane.route.names and lane.route.installed_by.partition(" ")[0] == generation:
                return CannotPutBack("The preview registration is gone. Its original data stays in maintenance.")
            move = self.release(judged, done, target, product, generation, attempt, witness)
            return own_part_step(move, repairs=True) or put_back_or_what_is_left(judged, generation)

        return settle(*self.judging(target.product, target.lane, product, Work.MOVE), next_step, self.take, witness)

    @override
    def abandon(self, product: str, lane: str, generation: str) -> str | None:
        if lane == "production":
            with self.production_lane(product, generation) as production:
                return production.abandon(product, lane, generation) if production else None
        return super().abandon(product, lane, generation)

    @override
    def fence(self, product: str, lane: str, generation: str, attempt: int, by: Witness = NOBODY) -> Answer:
        if lane == "production":
            with self.production_lane(product, generation) as production:
                return production.fence(product, lane, generation, attempt, by) if production else Answer(Verdict.NONE)
        return super().fence(product, lane, generation, attempt, by)

    @override
    def is_closed(self, product: str, lane: str, generation: str) -> bool:
        if lane == "production":
            with self.production_lane(product, generation) as production:
                return production is None or production.is_closed(product, lane, generation)
        return super().is_closed(product, lane, generation)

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
                    and by.commanded("stop")
                    and (problem := self.restore_stopped_bot(production, product, generation, by, keep_closed=accepted.rollback))
                ):
                    left.append(problem)
                return left
        try:
            left = super().clean_up(product, lane, generation, attempt, by, logins=logins)
        except LoginRemovalRefused:
            if PREVIEW.fullmatch(lane):
                self.start_old_copy(product, lane, by)
            raise
        if PREVIEW.fullmatch(lane):
            _, refusals = self.discard_preview_restores(product, lane, generation, by)
            left.extend([*refusals, *self.start_old_copy(product, lane, by)])
        return left

    def restore_stopped_bot(
        self, production: Lanes, name: str, generation: str, by: Witness, *, keep_closed: bool = False
    ) -> str | None:
        original, _ = self.store.release_recovery(generation)
        if original not in by.commanded("stop"):
            return None
        lane = production.read(Scope(lane=(name, "production"), storage=False)).lane(name, "production")
        if keep_closed and lane.route.in_maintenance:
            return None
        previous = current_production(lane)
        if previous.container != original or (previous.state is InstanceState.RUNNING and original not in by.commanded("start")):
            return None
        if original in by.failed_bot_restarts:
            if previous.state is not InstanceState.STOPPED:
                raise NeedsOperator(
                    "The earlier production bot failed its heartbeat. Confirm whether it stopped before recovering it."
                )
            return "The previous version couldn't restart on today's data."
        try:
            self.recover_bot_writer(production, lane, previous, by)
        except Waiting:
            raise
        except (Stopped, ContainerHostRefused) as error:
            return f"Launchplane couldn't restart the previous version. {error}"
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
