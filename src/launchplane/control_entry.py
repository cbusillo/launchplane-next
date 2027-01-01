import argparse
import json
import re
import shlex
import sys
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from os import EX_TEMPFAIL
from pathlib import Path
from socket import gethostname
from time import sleep
from typing import Final

import docker
from pydantic import BaseModel, JsonValue, TypeAdapter

from launchplane.act import Cancelled, CouldNotPutBack, Lanes, NeedsOperator, RefreshWaiting, Scope, Stopped, Waiting
from launchplane.container_host import ANSWER_TIMEOUT_SECONDS, DOCKER_API_VERSION, ContainerHost
from launchplane.control_barrier import BarrierBusy, BarrierUnproven, ControlDoor, loopback_port, loopback_proxy, nginx_door
from launchplane.control_handoff import ControlHandoff, FinishedControlMove, PendingControlMove
from launchplane.control_move import ControlBackupState, ControlResult
from launchplane.control_release import PRODUCT, TESTING_COPIES, save_control_file
from launchplane.control_roles import ControlRoles
from launchplane.control_source import SERVING_FILE, ControlSource, control_backup
from launchplane.docker_answers import NO_REPLY, ContainerHostError, ContainerHostRefused, attempting
from launchplane.down_alert import Door
from launchplane.guest_backup import GuestBackup
from launchplane.instance import InstanceState, LaneReading, RunningInstance, Verdict, new_generation, web_address_of
from launchplane.judge import is_loaded_as_written
from launchplane.odoo import SERVER
from launchplane.proxy import PROXY, PROXY_NAME, ProxyError, TraefikProxy
from launchplane.proxy_swap import (
    FAILED,
    WENT_BACK,
    Answers,
    SwapFailed,
    failed_proxy,
    is_current,
    replace_proxy,
    runs_as,
    settle,
    wanted_proxy,
)
from launchplane.record import RELEASE_HELD
from launchplane.secret_boundary import cleaned
from launchplane.steps import MoveResult, Outcome
from launchplane.storage import DATA
from launchplane.telling import NOBODY, Witness
from launchplane.worker import NOT_A_SUCCESS

DOCKER_SOCKET: Final = "unix:///var/run/docker.sock"
DEPLOYMENT: Final = Path("/control")
LANE: Final = (PRODUCT, "production")
ADDRESS: Final = web_address_of(*LANE)
STATE: Final = DEPLOYMENT / "private/control-release.json"
SOURCE: Final = DEPLOYMENT / "private/host-backups" / SERVING_FILE
SOURCE_LIFETIME: Final = timedelta(minutes=10)
# A server with many images takes several seconds to list them or to remove a large one.
IMAGE_SECONDS: Final = 60
REPLY: Final = "CONTROL-REQUEST "
HOST_RETRY: Final = (Waiting, ContainerHostError, ProxyError, *NO_REPLY)
REQUEST_UNANSWERED: Final = (
    BarrierUnproven,
    Stopped,
    CouldNotPutBack,
    ContainerHostError,
    ProxyError,
    OSError,
    ValueError,
    *NO_REPLY,
)


class Publication(BaseModel, extra="forbid", frozen=True):
    revision: str
    run: int
    attempt: int
    build: str


class ControlPermission(BaseModel, extra="forbid", frozen=True):
    refusal: str | None
    cancelled: bool


class ControlCancelRequestedError(Exception):
    pass


@dataclass(frozen=True)
class InstalledControl:
    host: ContainerHost
    proxy: TraefikProxy
    door: ControlDoor

    def serving(self) -> RunningInstance:
        found = self.read_lane()
        active = found.active
        if self.door.closed.exists() or not is_loaded_as_written(found.route) or found.route.in_maintenance or active is None:
            reason = "The control proxy has no confirmed serving instance. Resume the existing release."
            raise Waiting(reason)
        if active.state is not InstanceState.RUNNING or active.other_image:
            reason = "The serving control image could not be verified."
            raise NeedsOperator(reason)
        return active

    def read_lane(self) -> LaneReading:
        return Lanes(self.host, self.proxy).read(Scope(lane=LANE, storage=False)).lane(*LANE)

    # A look that gets no answer must not keep the wait itself from being recorded.
    def is_working(self) -> bool:
        with suppress(*REQUEST_UNANSWERED):
            return self.read_lane().web_address_failure is None and nginx_door(self.door.hostname, self.door.port) is Door.ANSWERING
        return False

    def request(self, container: str, action: str, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        data = json.dumps(payload)
        code = (
            "import json\nfrom odoo.addons.launchplane.control_request import host_request\n"
            "from launchplane.act import RefreshWaiting, Stopped\nfrom launchplane.record import Refused\n"
            "try:\n"
            f"    value = host_request(env, {action!r}, json.loads({data!r}))\n"
            "    env.cr.commit()\n"
            "    reply = {'value': value}\n"
            "except RefreshWaiting as error:\n"
            "    reply = {'why': str(error), 'actor': error.actor}\n"
            "except (Refused, Stopped) as error:\n"
            "    reply = {'why': str(error)}\n"
            f"print({REPLY!r} + json.dumps(reply))\n"
        )
        command = shlex.join([SERVER, "shell", "--no-http", "--log-level=error"])
        process = self.host.run_in(container, ["sh", "-ec", f"printf %s {shlex.quote(code)} | {command}"])
        matches = [line.removeprefix(REPLY) for line in process.output.splitlines() if line.startswith(REPLY)]
        if not process.succeeded or len(matches) != 1:
            reason = "The serving Odoo process could not confirm its control release request."
            raise Waiting(reason)
        reply = TypeAdapter(dict[str, JsonValue]).validate_json(matches[0])
        if why := reply.get("why"):
            if actor := reply.get("actor"):
                raise RefreshWaiting(str(why), str(actor))
            raise Stopped(str(why))
        return TypeAdapter(dict[str, JsonValue]).validate_python(reply["value"])

    def clean(self, value: str) -> str:
        return cleaned(value, self.host.secrets_seen())


def check_publication(host: ContainerHost, publication: Publication) -> None:
    image = host.client.images.get(publication.build)
    expected = {
        "org.opencontainers.image.revision": publication.revision,
        "launchplane.run-id": str(publication.run),
        "launchplane.run-attempt": str(publication.attempt),
    }
    if not expected.items() <= image.labels.items():
        reason = "The candidate image does not match the qualified publication."
        raise Stopped(reason)


def prepare(control: InstalledControl, publication: Publication | None, serving_revision: str) -> None:
    if STATE.exists():
        reason = "The control site already has a release to resume."
        raise Stopped(reason)
    try:
        original = control.serving()
    except Waiting as error:
        if publication is None:
            reason = "The host record is missing and the earlier control route is not open."
            raise NeedsOperator(reason) from error
        raise
    container = control.host.find_container(original.container)
    image = container.image if container is not None else None
    if image is None or image.labels.get("org.opencontainers.image.revision") != serving_revision:
        reason = "The working control build changed after qualification."
        raise Stopped(reason)
    original_facts: dict[str, JsonValue] = original.model_dump(mode="json")
    original_facts.update(size_mark=original.size_mark, events=original.events)
    payload: dict[str, JsonValue] = {
        "original": original_facts,
        "working_image": image.id,
        "hostname": control.door.hostname,
    }
    if publication is None:
        received = control.request(original.container, "recover", payload)
        if not received:
            return
        if received.get("blocked"):
            reason = "The control administrator needs to reconcile the missing host record with the serving release."
            raise NeedsOperator(reason)
    else:
        check_publication(control.host, publication)
        received = control.request(original.container, "begin", payload | {"build": publication.build, "run": publication.run})
    handoff = ControlHandoff.model_validate(received["handoff"])
    gate = control.proxy.gate
    if gate.verdict(ADDRESS, handoff.generation).verdict not in (Verdict.NONE, Verdict.ABANDONED):
        reason = "The saved control release has already switched. Its host record is needed to finish it safely."
        control.request(
            original.container, "wait", {"generation": handoff.generation, "reason": reason, "actor": "Control administrator"}
        )
        raise NeedsOperator(reason)
    handoff = handoff.model_copy(
        update={
            "attempt": gate.recovery_attempt(ADDRESS, handoff.generation),
            "backup": ControlBackupState(capture=new_generation()),
        }
    )
    save_control_file(STATE, handoff.model_dump_json())
    SOURCE.unlink(missing_ok=True)
    if publication is None:
        sys.stdout.write(
            f"Recovered control request {received['request']} for {handoff.build}. Ask again for another build when it ends.\n"
        )
    sys.stdout.write(f"Control release request {received['request']} is saved.\n")


def backup_binding() -> GuestBackup:
    return control_backup(DEPLOYMENT / "executor-tls", gethostname())


def publish_source(control: InstalledControl) -> None:
    if STATE.exists():
        return
    try:
        serving = control.serving()
    except Waiting, Stopped:
        SOURCE.unlink(missing_ok=True)
        raise
    at = datetime.now(UTC)
    docker_facts = TypeAdapter(dict[str, object]).validate_python(control.host.system_information())
    source = ControlSource(
        checked_at=at,
        valid_until=at + SOURCE_LIFETIME,
        docker=str(docker_facts.get("ID") or ""),
        hostname=str(docker_facts.get("Name") or ""),
        filesystem=control.host.lane_storage().filesystem(),
        serving=serving,
    )
    save_control_file(SOURCE, source.model_dump_json(), mode=0o644)


def terminal_stop(control: InstalledControl, pending: PendingControlMove, error: Stopped | Cancelled | ContainerHostRefused) -> None:
    handoff = pending.handoff
    if handoff.finished is not None:
        reason = f"{handoff.finished.move.error or 'The release attempt ended.'} Clean-up stopped: {error}"
        raise NeedsOperator(reason) from error
    try:
        active = control.serving()
    except Waiting as unavailable:
        reason = f"The earlier control site did not confirm it reopened. {error}"
        if isinstance(error, ContainerHostRefused):
            raise Waiting(reason) from unavailable
        raise NeedsOperator(reason) from unavailable
    verdict = control.proxy.gate.verdict(ADDRESS, handoff.generation).verdict
    expected = Verdict.ABANDONED if isinstance(error, Cancelled) else Verdict.NONE
    if verdict is not expected or active.recovery_key != handoff.original.recovery_key:
        reason = f"The host did not confirm the earlier route and gate. {error}"
        raise NeedsOperator(reason) from error
    result = MoveResult(
        product=PRODUCT,
        lane="production",
        build=handoff.build,
        web_address=ADDRESS,
        outcome=Outcome.NOT_UPDATED if isinstance(error, Cancelled) else Outcome.CHECK_FAILED,
        container_receiving_visitors=active.container,
        data_set=active.data_set,
        error=control.clean(str(error)),
    )
    pending.save(handoff.model_copy(update={"finished": FinishedControlMove(result)}))


def resume(control: InstalledControl) -> int:
    SOURCE.unlink(missing_ok=True)
    pending = PendingControlMove(STATE, control.clean)
    handoff = pending.handoff
    control.host.connect_guest_backup = backup_binding
    fetch_own_proxy(control.host, handoff)
    lanes = Lanes(control.host, control.proxy, lambda _product: handoff.description, control_door=control.door)
    cancelled = False

    def permission(generation: str) -> str | None:
        nonlocal cancelled
        reply = control.request(handoff.original.container, "permission", {"generation": generation})
        decision = ControlPermission.model_validate(reply)
        if decision.cancelled:
            cancelled = True
            raise ControlCancelRequestedError
        return decision.refusal

    witness = Witness(cancel_asked=lambda: cancelled)

    def move() -> tuple[ControlResult, Verdict]:
        try:
            try:
                return pending.move(lanes, witness, permission=permission)
            except ControlCancelRequestedError:
                return pending.move(lanes, witness, permission=permission)
        except Waiting:
            raise
        except (Stopped, Cancelled, ContainerHostRefused) as failure:
            terminal_stop(control, pending, failure)
            return pending.move(lanes, witness, permission=permission)

    try:
        result, verdict = move()
        value = record_result(control, handoff.generation, result, verdict)
        if value["request"] is None:
            cancelled = True
            pending.save(pending.handoff.model_copy(update={"finished": None}))
            result, verdict = move()
            value = record_result(control, handoff.generation, result, verdict)
            if value["request"] is None:
                reason = "The control gate has not confirmed the cancellation."
                raise Waiting(reason)
    except REQUEST_UNANSWERED as error:
        record_wait(control, handoff, error)
        raise
    STATE.unlink()
    sys.stdout.write(f"Control release request {value['request']}: {result.move.outcome}.\n")
    remove_old_images(control.host, handoff, result.move.outcome)
    return int(result.move.outcome in NOT_A_SUCCESS)


# The release is done and recorded, so an image that stays only takes room until the next one.
def remove_old_images(host: ContainerHost, handoff: ControlHandoff, outcome: Outcome) -> None:
    if outcome is not Outcome.SWITCHED:
        return
    host.client.api.timeout = IMAGE_SECONDS
    removed, left = 0, False
    try:
        unused = host.images.unused({handoff.build.partition("@")[0]})
        for image in unused:
            if image in (handoff.build, handoff.original.build):
                continue
            try:
                with attempting("Removing an old image", host.address):
                    host.client.images.remove(image)
                removed += 1
            except ContainerHostRefused:
                left = True
    except ContainerHostError:
        left = True
    sys.stdout.write(f"Removed {removed} old images.\n")
    if left:
        sys.stderr.write("Some old images could not be removed. The next release tries again.\n")


def record_result(control: InstalledControl, generation: str, result: ControlResult, verdict: Verdict) -> dict[str, JsonValue]:
    try:
        serving = control.serving()
        went_back = control.host.find_container(WENT_BACK)
        value = control.request(
            serving.container,
            "finish",
            {
                "generation": generation,
                "result": TypeAdapter(ControlResult).dump_python(result, mode="json"),
                "verdict": verdict,
                "proxy_went_back": went_back is not None,
            },
        )
        if went_back is not None:
            went_back.rename(FAILED)
        return value
    except ContainerHostRefused as error:
        raise Waiting(str(error)) from error


def next_action(error: Exception) -> tuple[bool, str]:
    if isinstance(error, RefreshWaiting):
        return True, error.actor
    retry = isinstance(error, HOST_RETRY) and not isinstance(error, (NeedsOperator, ContainerHostRefused))
    return retry, "Launchplane" if retry else "Control administrator"


def record_wait(control: InstalledControl, handoff: ControlHandoff, error: Exception) -> None:
    try:
        serving = control.serving()
        _, actor = next_action(error)
        waits: dict[str, JsonValue] = {
            "generation": handoff.generation,
            "reason": control.clean(str(error)),
            "actor": actor,
            "works": serving.build == handoff.build and control.is_working(),
        }
        control.request(serving.container, "wait", waits)
    except REQUEST_UNANSWERED:
        sys.stderr.write("Could not record the control wait in Odoo. The host still has the saved release.\n")


def journal_reason(error: Exception, action: str) -> str:
    match error:
        case BarrierUnproven():
            reason = "The control write barrier could not be verified."
        case CouldNotPutBack():
            reason = "The cancelled control release could not be fully removed."
        case RefreshWaiting(actor="Storage operator"):
            reason = "The outside release backup could not be confirmed."
        case RefreshWaiting() if str(error) in (RELEASE_HELD, TESTING_COPIES):
            reason = str(error)
        case RefreshWaiting(actor="Control administrator"):
            reason = "The control service could not confirm its return from maintenance."
        case RefreshWaiting():
            reason = "The control release is waiting for the release storage to finish."
        case NeedsOperator():
            reason = "The control site could not confirm a safe way to resume."
        case _ if action == "prepare":
            reason = "The host refused to prepare the release. Check the installed site, qualification and any active request."
        case _:
            reason = "The host could not confirm the control release step. Check the saved release and which build is serving."
    return reason


def control_guest() -> ContainerHost:
    client = docker.DockerClient(base_url=DOCKER_SOCKET, version=DOCKER_API_VERSION, timeout=ANSWER_TIMEOUT_SECONDS)
    return ContainerHost(client, DOCKER_SOCKET, storage_root=str(DATA))


def read_own_answers(proxy: TraefikProxy) -> Answers:
    seen = proxy.read()
    if not seen.runs:
        reason = "The proxy is not running."
        raise ProxyError(reason)
    route = dict(seen.enabled_routes()).get(ADDRESS)
    names = frozenset({ADDRESS, *((route.public_host,) if route and route.public_host else ())})
    good = frozenset(name for name in names if route and proxy.why_control_health_fails(name, route.container) is None)
    return Answers(seen.loaded, good, names - good)


# The door opens next, so one proxy must stand alone and serve Launchplane by now. Until it does, the release keeps Back
# soon up and asks again. Nothing else is stopped for it.
def await_own_proxy(host: ContainerHost, proxy: TraefikProxy) -> None:
    reason = "The proxy does not serve the control site yet after its update."
    try:
        settle(host)
        proxy.start()
        for _ in range(20):
            if not read_own_answers(proxy).bad:
                return
            sleep(0.5)
    except (ContainerHostError, ProxyError) as error:
        raise BarrierBusy(reason) from error
    raise BarrierBusy(reason)


# The running build brings its own proxy, so each one arrives with the update after the build that made it. One that did
# not work is not tried again until there is another. The release goes on either way, but never past a half-finished swap.
def update_own_proxy(host: ContainerHost, proxy: TraefikProxy) -> None:
    try:
        with attempting("Reading the proxy", host.address):
            running, failed = host.client.containers.get(PROXY_NAME), failed_proxy(host)
            wanted = wanted_proxy(running)
        if is_current(running) or (failed is not None and runs_as(failed, wanted)) or not host.images.has_image(wanted.image):
            return
        before = read_own_answers(proxy)
        if not before.bad:
            replace_proxy(host, before, partial(read_own_answers, proxy))
    except SwapFailed as failure:
        sys.stderr.write(f"The new proxy did not work, so the old one is back: {failure}\n")
        await_own_proxy(host, proxy)
    except ContainerHostError, ProxyError:
        sys.stderr.write("The host did not answer during the proxy update, so it is undone or finished now.\n")
        await_own_proxy(host, proxy)


# Before the first attempt the site is open, so a slow download keeps nobody waiting. Without the image the old proxy stays.
def fetch_own_proxy(host: ContainerHost, handoff: ControlHandoff) -> None:
    if not handoff.attempt:
        with suppress(ContainerHostError):
            host.images.ensure(PROXY.image)


def installed_control(host: ContainerHost, *, resuming: bool) -> InstalledControl:
    if resuming:
        settle(host)
    proxy = host.find_container(PROXY_NAME)
    if proxy is None:
        reason = "Adopt the control site on its private loopback route before releasing it."
        raise Stopped(reason)
    private = TraefikProxy.on_control(host, loopback_port(proxy))
    if resuming and proxy.status != "running":
        loopback_proxy(host, private, require_running=False)
        host.start_part(PROXY_NAME, NOBODY)
    loopback_proxy(host, private)
    settings = TypeAdapter(dict[str, JsonValue]).validate_json((DEPLOYMENT / "private/production-sign-in.json").read_bytes())
    hostname = str(settings["web_base_url"]).removeprefix("https://")
    return InstalledControl(host, private, ControlDoor(DEPLOYMENT, hostname, update_proxy=partial(update_own_proxy, host, private)))


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare or resume a qualified release of the local control site.")
    commands = parser.add_subparsers(dest="action", required=True)
    stage = commands.add_parser("prepare")
    stage.add_argument("serving")
    stage.add_argument("revision")
    stage.add_argument("run", type=int)
    stage.add_argument("attempt", type=int)
    stage.add_argument("build")
    commands.add_parser("recover").add_argument("serving")
    commands.add_parser("resume")
    commands.add_parser("publish")
    args = parser.parse_args()
    if args.action == "resume" and not STATE.exists():
        return
    host: ContainerHost | None = None
    try:
        connected = control_guest()
        host = connected
        run_entry(connected, args)
    except (BarrierUnproven, Stopped, CouldNotPutBack, OSError, ValueError, *HOST_RETRY) as error:
        retry, actor = next_action(error) if args.action == "resume" else (False, "Control administrator")
        sys.stderr.write(f"{journal_reason(error, args.action)} Next actor is {actor}.\n")
        raise SystemExit(EX_TEMPFAIL if retry else 1) from None
    finally:
        if host is not None:
            host.close()


def run_entry(host: ContainerHost, args: argparse.Namespace) -> None:
    new, installed = sys.stdin.read().splitlines()
    host.control_roles, host.earlier_control_roles = (ControlRoles.model_validate_json(roles) for roles in (new, installed))
    control = installed_control(host, resuming=args.action == "resume")
    if args.action == "resume":
        raise SystemExit(resume(control))
    if args.action == "publish":
        publish_source(control)
        return
    if args.action == "recover":
        prepare(control, None, args.serving)
        return
    publication = Publication(revision=args.revision, run=args.run, attempt=args.attempt, build=args.build)
    if not re.fullmatch(r"[0-9a-f]{40}", publication.revision):
        reason = "Supply the full qualified control revision."
        raise Stopped(reason)
    prepare(control, publication, args.serving)


if __name__ == "__main__":
    main()
