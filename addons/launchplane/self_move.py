import hashlib
import json
import os
import subprocess
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Event
from typing import cast, override
from uuid import uuid4

import requests
from odoo.modules import db
from odoo.tools import config
from pydantic import TypeAdapter

from launchplane.act import (
    ROUTES_ONLY,
    Cancelled,
    HostBackupWaiting,
    Lanes,
    NeedsOperator,
    RefreshWaiting,
    ReleaseWriteCheck,
    Scope,
    Stopped,
    Waiting,
    settle,
)
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost
from launchplane.control_gate import gate
from launchplane.control_release import (
    ADDRESS,
    HEALTH_PATH,
    ROOT,
    backup_name,
    is_control,
    private_web_url,
    read_route,
    route_file,
    route_text,
    web_name,
)
from launchplane.docker_answers import ContainerHostError, ReplicaDamaged
from launchplane.gate import Answer
from launchplane.guest_backup import GuestBackup, GuestBackupError, GuestBackupTaskFailed
from launchplane.host_backup import BackupRefusal
from launchplane.instance import (
    BACK_SOON,
    LaneBuild,
    LaneReading,
    LaneRoute,
    RunningInstance,
    Unread,
    Verdict,
    WrittenRoute,
    data_volume_name,
    web_address_of,
)
from launchplane.judge import Judgement, Work, is_loaded_as_written, serving_data_set
from launchplane.plan import Step, own_part_step, too_late_to_cancel
from launchplane.product import Product, ProductError
from launchplane.proxy import TraefikProxy
from launchplane.record import RELEASE_HELD, Asked, Interrupted, Request
from launchplane.refreshing import Decision
from launchplane.refreshing import decide as decide_refresh
from launchplane.steps import (
    Action,
    Cancel,
    CannotPutBack,
    DeleteDataSet,
    Done,
    FreshNames,
    Initialize,
    MaintenanceResult,
    MoveResult,
    Outcome,
    PutBack,
    RestoreDataSet,
    SavePreviewSource,
    Sent,
    Switch,
    Update,
    UpdateRefused,
    VerifyReleaseBackup,
)
from launchplane.steps import Event as HostEvent
from launchplane.telling import NOBODY, Said, Witness

from .backup_work import ProductionStorage, clear_unpublished_copy, production_lanes
from .backups import AcceptedRelease, InvitationBackup, tested_backup
from .requests import PREVIEW
from .store import RequestStore


def publish_backup(unsealed: Path, archive: Path) -> None:
    try:
        os.link(unsealed, archive)
    except FileExistsError:
        return
    descriptor = os.open(archive.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def snapshot(archive: Path, witness: Witness) -> None:
    if archive.is_file():
        return
    unsealed = archive.parent / f".{archive.stem}.{uuid4()}.partial"
    try:
        with unsealed.open("xb") as stream:
            # noinspection PyUnnecessaryCast
            [database] = cast(list[str], config["db_name"])
            db.dump(database, stream)  # pyright: ignore[reportUnknownMemberType]
            stream.flush()
            os.fsync(stream.fileno())
        witness.hold()
        publish_backup(unsealed, archive)
    except (OSError, subprocess.SubprocessError) as error:
        raise Stopped("Could not finish the Odoo control database and filestore backup.") from error
    finally:
        unsealed.unlink(missing_ok=True)


def identity(host: str) -> str | None:
    try:
        reply = requests.get(private_web_url(host) + HEALTH_PATH, timeout=3, allow_redirects=False)
        return reply.json()["build"] if reply.status_code == 200 else None
    except requests.RequestException, ValueError, KeyError:
        return None


def check_cancel(generation: str, witness: Witness) -> None:
    witness.hold()
    if witness.cancel_asked() and gate().abandon(ADDRESS, generation).verdict == Verdict.ABANDONED:
        raise Cancelled(PutBack())


def switch(build: str, web: str, generation: str, attempt: int, witness: Witness) -> None:
    check_cancel(generation, witness)
    if identity(web) != build:
        raise Waiting("The private control candidate must answer again before switching.")
    key = backup_name(generation, build)
    receipt = json.loads((ROOT / "results" / f"{key}.json").read_text())
    try:
        with (ROOT / "sealed" / f"{key}.zip").open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError as error:
        raise Stopped("The verified control backup is no longer readable.") from error
    if checksum != receipt["archive_sha256"]:
        raise Stopped("The control backup changed after verification.")
    sent = witness.write("switch the control address", Sent(web_address=ADDRESS, to=web))
    check_cancel(generation, witness)
    verdict = gate().switch(ADDRESS, generation, attempt, web, route_text(web, generation, attempt), route_file())
    if verdict.verdict == Verdict.ABANDONED:
        raise Cancelled(PutBack())
    if verdict != Answer(Verdict.COMMITTED, web):
        raise Waiting(f"The control gate did not commit {build}.")
    sent(Said.CHANGED, None)


def prepare(build: str, web: str, generation: str, witness: Witness) -> None:
    key = backup_name(generation, build)
    archive = ROOT / "backups" / f"{key}.zip"
    snapshot(archive, witness)
    receipt = ROOT / "results" / f"{key}.json"
    until = time.monotonic() + 180
    while time.monotonic() < until:
        check_cancel(generation, witness)
        if receipt.exists():
            result = json.loads(receipt.read_text())
            if reason := result.get("refused"):
                raise Stopped(str(reason))
            if result["build"] != build:
                raise Stopped("The checked image does not match the requested control build.")
            if identity(web) == build:
                return
        time.sleep(0.25)
    raise Waiting("Awaiting a verified restore and a healthy private control candidate.")


class ControlResult(MoveResult):
    backup: str | None


def finish_handoff(build: str, web: str, generation: str, witness: Witness, stopping: Event | None) -> None:
    if gate().verdict(ADDRESS, generation) != Answer(Verdict.COMMITTED, web):
        raise Stopped("The control gate names a different candidate.")
    until = time.monotonic() + 60
    while os.environ.get("LAUNCHPLANE_CONTROL_SLOT") != generation or identity("lp-control-proxy") != build:
        witness.hold()
        if time.monotonic() >= until:
            raise Waiting("The gate committed. Waiting for the selected control web and executor.")
        if stopping is None:
            time.sleep(0.2)
        elif stopping.wait(0.2):
            raise Interrupted("The control gate committed. Its selected executor will finish the request.")
    route = read_route(Path(route_file()))
    if route.web != web or route.generation != generation:
        raise Waiting("The selected web and the control route stamp must agree.")
    written = WrittenRoute(web, route.written_at, route.text, f"{route.generation} {route.attempt}")
    witness.look(LaneRoute(None, written), [])


def move_control(target: LaneBuild, generation: str, attempt: int, witness: Witness, stopping: Event | None = None) -> MoveResult:
    build = target.build
    web = web_name(generation)
    verdict = gate().verdict(ADDRESS, generation)
    if verdict.verdict == Verdict.ABANDONED:
        raise Cancelled(PutBack())
    if verdict.verdict == Verdict.NONE and identity("lp-control-proxy") == build:
        selected = read_route(Path(route_file()))
        if os.environ.get("LAUNCHPLANE_CONTROL_SLOT") != selected.generation:
            raise Waiting("The serving control web is waiting for its matching executor.")
        web = selected.web
        outcome = Outcome.UNCHANGED
    else:
        if verdict.verdict == Verdict.NONE:
            check_cancel(generation, witness)
            prepare(build, web, generation, witness)
            switch(build, web, generation, attempt, witness)
        finish_handoff(build, web, generation, witness, stopping)
        outcome = Outcome.SWITCHED
    return ControlResult(
        backup=backup_name(generation, build) if outcome == Outcome.SWITCHED else None,
        product=target.product,
        lane=target.lane,
        build=build,
        web_address=ADDRESS,
        outcome=outcome,
        container_receiving_visitors=web,
    )


class InvitationRefresh(RefreshWaiting):
    def __init__(self, asked: Asked) -> None:
        super().__init__("Testing needs a verified backup restore before its invitation.", "Lane worker")
        self.asked = asked


def release_backup_check(check: Callable[[], None], record_wait: Callable[[BackupRefusal], None]) -> Callable[..., None]:
    checked = False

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


class BedLanes(Lanes):
    stopping: Event | None = None

    def __init__(self, host: ContainerHost, proxy: TraefikProxy, store: RequestStore) -> None:
        super().__init__(host, proxy, store.product, read_move_product=store.product_for_move)
        self.store = store
        self.scratch = host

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

    def testing_for_invitation(self, product: str, build: str) -> LaneReading:
        testing = self.read(Scope(lane=(product, "testing"), web_addresses=True)).lane(product, "testing")
        data_set = serving_data_set(testing)
        if isinstance(data_set, Unread):
            raise RefreshWaiting(str(data_set), "Testing operator")
        if (failure := testing.web_address_failure) and failure.unconfirmed:
            raise RefreshWaiting(failure.why, "Testing operator")
        active = testing.active
        if active is None or active.build != build or active.other_image or data_set is None or failure:
            raise Stopped("The requested build must pass testing before its invitation.")
        return testing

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
                info = TypeAdapter(dict[str, object])
                production_id = info.validate_python(host.system_information()).get("ID")
                testing_id = info.validate_python(self.scratch.system_information()).get("ID")
                if not production_id or not testing_id or production_id == testing_id:
                    raise RefreshWaiting("Testing and production must identify separate Docker hosts.", "Storage operator")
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
            serving = lane.active
            if (
                not is_loaded_as_written(lane.route)
                or serving is None
                or not serving.data_set
                or not serving.build
                or serving.other_image
                or not serving.settings_revision
            ):
                raise RefreshWaiting("The production data source could not be confirmed.", "Production operator")
            return serving

    def accepted_move(
        self,
        target: LaneBuild,
        accepted: AcceptedRelease,
        witness: Witness,
    ) -> MoveResult:
        proof = accepted.invitation
        if (
            target.lane != "production"
            or target.product != proof.product
            or target.build != proof.build
            or self.store.product_registration(target.product) != proof.registration
        ):
            raise Stopped("The backup proof belongs to a different release.")
        connection = ProductionStorage.for_product(self.store, target.product)
        if connection is None:
            raise Stopped("Connect the production backup source before starting this release.")
        with connection.open(self.scratch) as source:
            description = accepted.description
            production = Lanes(source, connection.proxy(source), lambda _product: description)
            address = web_address_of(target.product, target.lane)
            route, verdict = self.release_route(production, address, witness.generation)
            lane = production.read(Scope(lane=(target.product, target.lane), storage=False)).lane(target.product, target.lane)
            serving, writes = self.original_release_instance(lane, route, verdict, witness)
            original = self.store.released_product(serving, proof.registration) if serving else None
            description = (
                description.model_copy(update={"sizing": original.sizing})
                if original and serving and serving.build == target.build
                else description
            )
            candidate = target.model_copy(update={"published": True, "settings_revision": description.settings_revision})

            wait, reopened = self.store.release_backup_wait(witness.generation)
            save_wait = partial(self.store.record_release_backup_wait, witness.attempt)

            check_host_backup = release_backup_check(
                lambda: self.check_release_backup(source, candidate, lane, serving, proof, witness),
                save_wait,
            )

            recovering = (wait if not reopened else None) or self.interrupted_backup_wait(route, verdict, witness, check_host_backup)
            if recovering is None and self.release_can_start(route, verdict, witness):
                proof = self.require_release_start(
                    accepted, serving, witness.generation, partial(check_host_backup, before_close=True)
                )

            def verify(action: VerifyReleaseBackup) -> None:
                self.verify_release_testing(action, proof, check_host_backup)
                if reopened and not action.switching:
                    save_wait(None)

            try:
                return production.move_with_backup(
                    candidate,
                    witness.generation,
                    witness.attempt,
                    witness,
                    backup=(proof.registration, verify),
                    check_host_backup=check_host_backup,
                    recover_backup=recovering,
                    resume_backup=partial(save_wait, wait, resuming=True) if reopened else None,
                    original=original,
                    writes=writes,
                    forward=partial(self.store.release_permission, witness.generation),
                )
            except HostBackupWaiting as error:
                if error.recovered:
                    restored = production.read(Scope(lane=(target.product, target.lane))).lane(target.product, target.lane)
                    witness.hold()
                    clear_unpublished_copy(source, restored, serving.container if serving else "", witness.generation)
                    save_wait(error.refusal, reopened=True)
                raise

    def check_release_backup(
        self,
        source: ContainerHost,
        target: LaneBuild,
        lane: LaneReading,
        serving: RunningInstance | None,
        proof: InvitationBackup,
        witness: Witness,
    ) -> None:
        try:
            guest = source.open_guest_backup()
            if guest is not None:
                guest.bind_data_volume(source.lane_storage().filesystem())
        except (GuestBackupError, ContainerHostError, OSError) as error:
            raise RefreshWaiting(str(error), "Storage operator") from error
        self.require_guest_release_backup(guest, target, lane, serving, proof.registration, witness)

    def require_guest_release_backup(
        self,
        guest: GuestBackup | None,
        target: LaneBuild,
        lane: LaneReading,
        serving: RunningInstance | None,
        registration: int,
        witness: Witness,
    ) -> None:
        data = lane.data_set(serving.data_set) if serving else None
        if serving is None or (data is None and serving.data_set is not None) or not serving.build or not serving.settings_revision:
            raise Stopped("The serving build and its data could not be identified for the PBS backup.")
        facts = BackupFacts(
            product=target.product,
            lane=target.lane,
            data_set=data.data_set if data is not None else "",
            generation=witness.generation,
            build=serving.build,
            settings_revision=serving.settings_revision,
            files=data is not None and bool(data.files),
            registration=registration,
            release_build=target.build,
            release_settings=target.settings_revision,
        )
        try:
            if guest is None:
                raise RefreshWaiting("The release backup requires the Proxmox connection in the executor.", "Storage operator")
            task = self.store.release_backup_task(witness.generation)
            result = guest.check_backup(task, facts) if task else guest.start_backup(facts)
            if isinstance(result, str):
                self.store.record_release_backup_task(witness.attempt, result)
            if isinstance(result, Snapshot) and data is None:
                name = f"lp-{witness.generation}"
                queued = guest.snapshot(name, facts)
                if queued and guest.task(queued).status != "stopped":
                    raise RefreshWaiting("The release is waiting for its LXC snapshot. Production still serves.", "Launchplane")
                guest.check_snapshot(name, facts, queued)
        except GuestBackupTaskFailed:
            raise
        except (GuestBackupError, OSError) as error:
            raise RefreshWaiting(str(error), "Storage operator") from error
        if not isinstance(result, Snapshot):
            raise RefreshWaiting("The release is waiting for its PBS backup. Production still serves.", "Launchplane")

    @staticmethod
    def interrupted_backup_wait(
        route: LaneRoute, verdict: Verdict, witness: Witness, check_host_backup: Callable[[], None]
    ) -> BackupRefusal | None:
        if (
            verdict is Verdict.NONE
            and route.in_maintenance
            and route.installed_by.partition(" ")[0] == witness.generation
            and not witness.cancel_asked()
        ):
            try:
                check_host_backup()
            except HostBackupWaiting as error:
                return error.refusal
        return None

    @staticmethod
    def release_can_start(route: LaneRoute, verdict: Verdict, witness: Witness) -> bool:
        owns_maintenance = route.in_maintenance and route.installed_by.partition(" ")[0] == witness.generation
        return verdict is Verdict.NONE and not owns_maintenance and not witness.cancel_asked()

    def original_release_instance(
        self, lane: LaneReading, route: LaneRoute, verdict: Verdict, witness: Witness
    ) -> tuple[RunningInstance | None, ReleaseWriteCheck]:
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
    def release_route(production: Lanes, address: str, generation: str) -> tuple[LaneRoute, Verdict]:
        route = production.read(ROUTES_ONLY).proxy.route_of(address)
        if not route.proxy_runs:
            raise RefreshWaiting("Production's proxy is not answering.", "Production operator")
        return route, production.proxy.gate.verdict(address, generation).verdict

    def require_release_start(
        self, accepted: AcceptedRelease, serving: RunningInstance | None, generation: str, check_host_backup: Callable[[], None]
    ) -> InvitationBackup:
        if (
            serving is None
            or serving.build != accepted.baseline
            or (
                accepted.baseline_generation is not None
                and (serving.generation != accepted.baseline_generation or serving.data_set != accepted.baseline_data_set)
            )
        ):
            raise Stopped("Production changed since the release was reviewed.")
        with self.store.release_permission(generation) as refusal:
            if refusal == RELEASE_HELD:
                raise RefreshWaiting(refusal, "Control administrator")
            if refusal:
                raise Stopped(refusal)
        check_host_backup()
        proof = self.require_tested_release(accepted.invitation, retry_generation=generation if accepted.retry else None)
        if not proof.snapshot.is_from_production(serving):
            raise Stopped("The checked testing data predates the production release. Refresh testing and request a new review.")
        return proof

    def require_tested_release(self, proof: InvitationBackup, *, retry_generation: str | None = None) -> InvitationBackup:
        try:
            self.require_invitation_backup(proof)
            return proof
        except RefreshWaiting as waiting:
            if retry_generation is None:
                raise
            try:
                testing = self.testing_for_invitation(proof.product, proof.build)
            except Stopped:
                raise waiting from None
        tested, _ = self.tested_proof(testing, proof.registration, proof.build, datetime.now(UTC))
        if tested is None:
            raise RefreshWaiting("The refreshed testing copy needs a verified backup.", "Testing operator")
        proof = replace(tested, invited_at=proof.invited_at)
        self.require_invitation_backup(proof)
        self.store.bind_retry_backup(retry_generation, proof)
        return proof

    def require_invitation_backup(self, proof: InvitationBackup) -> None:
        with self.production_pbs(proof.product) as guest:
            found = next((copy for copy in guest.checked_archives(proof.registration) if copy.name == proof.snapshot.name), None)
        if (
            found is None
            or not proof.snapshot.matches(found)
            or found.needs_refresh_at(proof.invited_at)
            or not self.store.can_use_replica(proof.registration, found)
        ):
            raise RefreshWaiting("The invitation's tested backup is no longer verified.", "Storage operator")

    @override
    def move(
        self, target: LaneBuild, generation: str, attempt: int, witness: Witness = NOBODY, *, recover_first: bool = False
    ) -> MoveResult:
        if is_control(target.product, target.lane):
            return move_control(target, generation, attempt, witness, self.stopping)
        if target.lane == "production":
            accepted = self.store.accepted_release(generation)
            if accepted is None:
                raise Stopped("Production needs a recorded Client decision bound to its verified backup.")
            return self.accepted_move(target, accepted, witness)
        preview = bool(PREVIEW.fullmatch(target.lane))
        if preview and witness.cancel_asked():
            address = web_address_of(target.product, target.lane)
            if self.gate(witness).abandon(address, generation).verdict is Verdict.ABANDONED:
                try:
                    self.operation_product(target.product, generation)
                except ProductError:
                    return self.put_back_preview(target, generation, attempt, witness)
        elif preview:
            route = self.preview_route(target, generation)
            if route.file is None and route.loaded is None:
                inherited = self.new_preview(target, generation, attempt, witness)
                if inherited is not None:
                    return inherited
        return super().move(target, generation, attempt, witness, recover_first=preview and target.published)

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
        with self.store.turn(target.product, "testing") as held:
            if held is None:
                raise Waiting("Testing is changing. The preview will use its data after that move finishes.")
            holds_turn: Callable[[], bool] = held
            source = self.testing_source(target.product)
            if source is None:
                return None
            self.check_deployment_room(target.product, target.lane, product, witness)
            self.scratch.discard_restores(target.product, target.lane, generation)
            prepared = target.model_copy(update={"run": product.run, "settings_revision": product.settings_revision})
            fresh = FreshNames(self.name_fresh(prepared).container, f"preview-{generation}-{attempt}")

            def decide(judged: Judgement, done: tuple[HostEvent, ...], cancel: Cancel | None) -> Decision:
                if not holds_turn():
                    raise Waiting("The preview lost its turn to read testing data.")
                move = self.release(judged, done, prepared, product, generation, attempt, witness, fresh=fresh)
                return decide_refresh(move, cancel, source)

            def take(action: Action, by: Witness) -> HostEvent:
                if isinstance(action, RestoreDataSet):
                    self.scratch.restore_data_set(action)
                    return action
                return self.take(action, by)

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
        if verdict is Verdict.COMMITTED:
            description = self.store.staged_refresh_settings(request, self.store.product(product))
        else:
            self.check_deployment_room(product, lane, description, witness)
            self.scratch.discard_restores(product, lane, generation)
        replica: Snapshot | None = None
        if verdict is Verdict.NONE and not witness.cancel_asked():
            replica = self.refresh_source(request, description, reading, witness)
        target = LaneBuild(
            product=product,
            lane=lane,
            build=(active.build if active else None) or "",
            run=description.run,
            published=True,
            settings_revision=description.settings_revision,
        )
        fresh = FreshNames(self.name_fresh(target).container, f"refresh-{generation}-{attempt}")

        def decide(judged: Judgement, done: tuple[HostEvent, ...], cancel: Cancel | None) -> Decision:
            move = self.release(judged, done, target, description, generation, attempt, witness, fresh=fresh)
            return decide_refresh(move, cancel, replica)

        cancelled = None
        try:
            result = settle(
                *self.judging(product, lane, description, Work.REFRESH),
                decide,
                partial(self.take_refresh, request, replica, description.lane_settings()),
                witness,
            )
        except Cancelled as error:
            cancelled = error
            raise
        finally:
            if self.gate(witness).verdict(reading.web_address, generation).verdict is not Verdict.COMMITTED:
                removed = self.scratch.discard_restores(product, lane, generation)
                if cancelled is not None:
                    cancelled.put_back.data_sets_kept = [name for name in cancelled.put_back.data_sets_kept if name not in removed]
        if result.outcome == Outcome.PUBLIC_CHECK_FAILED:
            raise NeedsOperator(result.error or "Testing's new route has not yet passed its public check.")
        if result.outcome == Outcome.SWITCHED:
            self.confirm_refresh(request, result, witness)
        return result

    def refresh_source(self, request: Request, description: Product, reading: LaneReading, witness: Witness) -> Snapshot:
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
        return self.backup_for_refresh(request, witness)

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
            with self.store.before_refresh_switch(request.lane_id) as (held, current):
                self.check_hold(request, held)
                if settings != current:
                    raise RefreshWaiting("The testing settings changed while the copy was checked.", "Lane worker")
                active = (
                    self.read(Scope(lane=(request.product, request.lane), storage=False)).lane(request.product, request.lane).active
                )
                if active is None or active.data_set is None:
                    raise Waiting("The current testing data could not be identified before switching.")
                self.store.bind_refresh_settings(request, settings, active.data_set)
                if replica is None:
                    raise Stopped("The testing copy's production source could not be confirmed.")
                if not replica.is_from_production(self.production_for_testing(request.product)):
                    if replica.facts.generation == request.generation:
                        raise Stopped("Production changed during this refresh. Request a new testing refresh.")
                    raise RefreshWaiting("Production changed. Testing needs a fresh copy.", "Lane worker")

                def hold_both() -> None:
                    witness.hold()
                    if not production():
                        raise Interrupted("The production turn was lost before switching testing.")

                hold_both()
                return self.take(action, replace(witness, hold=hold_both))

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
        if lane != "production":
            return super().end_maintenance(product, lane, witness)
        connection = ProductionStorage.for_product(self.store, product)
        if connection is None:
            raise NeedsOperator("Connect the production host to end its maintenance.")
        with connection.open(self.scratch) as host:
            return production_lanes(connection, host, self.store, product).end_maintenance(product, lane, witness)

    def put_back_preview(self, target: LaneBuild, generation: str, attempt: int, witness: Witness) -> MoveResult:
        product = Product()

        def next_step(judged: Judgement, done: tuple[HostEvent, ...], _cancel: Cancel | None) -> Step[PutBack] | CannotPutBack:
            lane = judged.lane
            if BACK_SOON in lane.route.names and lane.route.installed_by.partition(" ")[0] == generation:
                raise NeedsOperator("Restore the preview registration before bringing its original data back from maintenance.")
            move = self.release(judged, done, target, product, generation, attempt, witness)
            return own_part_step(move, repairs=True) or Done(PutBack())

        return settle(*self.judging(target.product, target.lane, product, Work.MOVE), next_step, self.take, witness)

    @override
    def abandon(self, product: str, lane: str, generation: str) -> str | None:
        if is_control(product, lane):
            return too_late_to_cancel(ADDRESS) if gate().abandon(ADDRESS, generation).verdict == Verdict.COMMITTED else None
        if lane == "production":
            with self.production_lane(product, generation) as production:
                return production.abandon(product, lane, generation) if production else None
        return super().abandon(product, lane, generation)

    @override
    def fence(self, product: str, lane: str, generation: str, attempt: int, by: Witness = NOBODY) -> Answer:
        if is_control(product, lane):
            return gate().fence(ADDRESS, generation, attempt)
        if lane == "production":
            with self.production_lane(product, generation) as production:
                return production.fence(product, lane, generation, attempt, by) if production else Answer(Verdict.NONE)
        return super().fence(product, lane, generation, attempt, by)

    @override
    def clean_up(self, product: str, lane: str, generation: str, attempt: int, by: Witness = NOBODY, *, logins: bool) -> list[str]:
        if is_control(product, lane):
            return []
        if lane == "production":
            with self.production_lane(product, generation) as production:
                return production.clean_up(product, lane, generation, attempt, by, logins=logins) if production else []
        return super().clean_up(product, lane, generation, attempt, by, logins=logins)

    @contextmanager
    def production_lane(self, product: str, generation: str) -> Generator[Lanes | None]:
        accepted = self.store.accepted_release(generation)
        reopening = accepted is None and self.store.is_production_reopen(product, generation)
        if not reopening and (accepted is None or accepted.invitation.product != product):
            yield None
            return
        connection = ProductionStorage.for_product(self.store, product)
        if connection is None:
            raise NeedsOperator("Connect the production host so Launchplane can confirm the request.")
        with connection.open(self.scratch) as host:
            if accepted is None:
                yield production_lanes(connection, host, self.store, product)
            else:
                description = accepted.description
                yield Lanes(host, connection.proxy(host), lambda _product: description)
