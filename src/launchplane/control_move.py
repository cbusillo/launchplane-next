from collections.abc import Callable
from dataclasses import dataclass, replace

from launchplane.act import (
    Lanes,
    NeedsOperator,
    RefreshWaiting,
    ReleaseBackupRecovery,
    Scope,
    Stopped,
    Waiting,
    check_guest_release_backup,
    check_release_storage,
    recover_deferred_backup,
    release_backup_check,
    release_can_start,
)
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost
from launchplane.control_release import PRODUCT
from launchplane.docker_answers import ContainerHostError
from launchplane.guest_backup import GuestBackup, GuestBackupError, GuestBackupTaskFailed, GuestBackupUnavailable
from launchplane.host_backup import BackupRefusal
from launchplane.instance import LaneBuild, LaneRoute, RunningInstance, new_generation, web_address_of
from launchplane.judge import is_loaded_as_written
from launchplane.product import Product
from launchplane.steps import MoveResult, Outcome, VerifyReleaseBackup
from launchplane.telling import Witness


@dataclass(frozen=True)
class ControlBackupState:
    task: str | None = None
    capture: str | None = None
    refusal: BackupRefusal | None = None
    reopened: bool = False


@dataclass(frozen=True)
class ControlBackup:
    state: ControlBackupState
    record: Callable[[ControlBackupState], None]


@dataclass(frozen=True)
class ControlRelease:
    target: LaneBuild
    original: RunningInstance
    original_product: Product
    registration: int
    release_permission: Callable[[], str | None]


@dataclass(frozen=True)
class ControlResult:
    move: MoveResult
    archive: Snapshot | None


def control_backup_facts(lanes: Lanes, release: ControlRelease, witness: Witness, backup: ControlBackupState) -> BackupFacts:
    target = release.target
    original = release.original
    if not target.published or (target.product, target.lane) != (PRODUCT, "production"):
        reason = "The control release needs its qualified production build."
        raise Stopped(reason)
    lane = lanes.read(Scope(lane=(PRODUCT, "production"), storage=False)).lane(PRODUCT, "production")
    data = lane.data_set(original.data_set)
    if data is None or not original.build or not original.settings_revision or not target.settings_revision:
        reason = "The earlier control build, its data and the requested settings could not be identified."
        raise Stopped(reason)

    return BackupFacts(
        product=PRODUCT,
        lane="production",
        data_set=data.data_set,
        generation=witness.generation,
        build=original.build,
        settings_revision=original.settings_revision,
        files=bool(data.files),
        registration=release.registration,
        release_build=target.build,
        release_settings=target.settings_revision,
        capture=backup.capture,
    )


def check_open_control(lanes: Lanes, release: ControlRelease, route: LaneRoute, check: Callable[..., None]) -> None:
    if not is_loaded_as_written(route) or route.sends_visitors_to is None:
        reason = "Waiting for the control proxy to confirm which instance is serving."
        raise Waiting(reason)
    if route.sends_visitors_to != release.original.container:
        reason = "The installed control release changed before maintenance."
        raise Stopped(reason)
    lanes.require_release_close(release.release_permission())
    check(before_close=True)


def move_control_release(
    lanes: Lanes,
    release: ControlRelease,
    witness: Witness,
    protection: ControlBackup,
) -> ControlResult:
    backup = protection.state
    facts = control_backup_facts(lanes, release, witness, backup)
    archive: Snapshot | None = None

    def save(state: ControlBackupState) -> None:
        nonlocal backup
        protection.record(state)
        backup = state

    def check() -> None:
        nonlocal archive
        archive = check_control_backup(lanes, facts, lambda: backup.task, lambda task: save(replace(backup, task=task)))

    def save_wait(
        refusal: BackupRefusal | None, *, reopened: bool = False, resuming: bool = False, discard_capture: bool = False
    ) -> None:
        state = replace(backup, refusal=refusal, reopened=reopened and not resuming)
        if discard_capture:
            state = replace(state, task=None, capture=new_generation())
        save(state)

    recovery = ReleaseBackupRecovery(backup.refusal, backup.reopened, save_wait)
    check_once = release_backup_check(check, save_wait)
    address = web_address_of(PRODUCT, "production")
    verdict = lanes.gate(witness).verdict(address, witness.generation).verdict
    route = lanes.proxy.read().route_of(address)
    recovering = recovery.pending(route, verdict, witness, check_once)
    if recovering is None and release_can_start(route, verdict, witness):
        check_open_control(lanes, release, route, check_once)

    def verify(step: VerifyReleaseBackup) -> None:
        if step.facts != facts:
            reason = "The shared move asked for a different control release backup."
            raise Stopped(reason)
        check_once()
        recovery.verified(switching=step.switching)

    previous_permission = lanes.release_start
    lanes.release_start = lambda _generation: release.release_permission()
    try:
        with recover_deferred_backup(lanes, release.target, release.original.container, witness, recovery):
            result = lanes.move_with_backup(
                release.target,
                witness.generation,
                witness.attempt,
                witness,
                recover_first=witness.attempt > 1,
                backup=(release.registration, verify),
                check_host_backup=check_once,
                recover_backup=recovering,
                backup_capture=facts.capture,
                save_deferral=save_wait,
                release_reopening=recovery.reopening,
                resume_backup=recovery.resume if recovery.reopened else None,
                original=release.original_product,
                original_instance=release.original,
            )
    finally:
        lanes.release_start = previous_permission

    if archive is None and result.outcome in (Outcome.SWITCHED, Outcome.PUBLIC_CHECK_FAILED):
        archive = completed_archive(lanes, facts)
    return ControlResult(result, archive)


def check_control_backup(
    lanes: Lanes, facts: BackupFacts, read_task: Callable[[], str | None], record_task: Callable[[str], None]
) -> Snapshot:
    route = lanes.proxy.read().route_of(web_address_of(PRODUCT, "production"))
    closed = route.in_maintenance
    site_state = "Production is closed." if closed else "Production still serves."
    try:
        guest = bound_control_guest(lanes)
        archive = check_guest_release_backup(guest, facts, read_task, record_task, site_state)
        check_release_storage(guest, facts, in_maintenance=closed, site_state=site_state)
    except GuestBackupTaskFailed:
        raise
    except (ContainerHostError, GuestBackupError, OSError) as error:
        raise RefreshWaiting(str(error), "Storage operator") from error
    return archive


def bound_control_guest(lanes: Lanes) -> GuestBackup:
    guest = lanes.host.open_guest_backup()
    if guest is None:
        reason = "The control release needs its scoped Proxmox backup binding."
        raise RefreshWaiting(reason, "Storage operator")
    if isinstance(lanes.host, ContainerHost):
        guest.bind_data_volume(lanes.host.lane_storage().filesystem())
    return guest


def completed_archive(lanes: Lanes, facts: BackupFacts) -> Snapshot:
    try:
        observed = bound_control_guest(lanes).release_archive(facts)
    except GuestBackupUnavailable as error:
        reason = f"The move finished. Waiting to read the exact release archive: {error}"
        raise RefreshWaiting(reason, "Storage operator") from error
    except (ContainerHostError, GuestBackupError, OSError) as error:
        reason = f"The move finished. The exact release archive could not be read: {error}"
        raise NeedsOperator(reason) from error
    if observed is None:
        reason = "The move finished. The checked archive for its release record could not be confirmed."
        raise NeedsOperator(reason)
    return observed
