import argparse
import json
import re
import shlex
import sys
from collections.abc import Generator
from contextlib import contextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path

import docker

from launchplane.act import Lanes, NeedsOperator, RefreshWaiting, Stopped
from launchplane.container_host import ContainerHost
from launchplane.control_barrier import ControlDoor, loopback_proxy
from launchplane.control_history import history_script, read_control_script, shell_output
from launchplane.control_journal import ControlJournal, ControlRecord, finish_control_request
from launchplane.control_release import PRODUCT, write_control_record
from launchplane.guest_backup import GuestBackup, GuestBinding
from launchplane.instance import InstanceState, LaneBuild, RunningInstance, new_generation, web_address_of
from launchplane.judge import is_loaded_as_written
from launchplane.odoo import SERVER
from launchplane.product import Product
from launchplane.proxy import PROXY_NAME, TraefikProxy
from launchplane.record import RELEASE_HELD
from launchplane.worker import NOT_A_SUCCESS

DEPLOYMENT = Path("/control")
LANE = (PRODUCT, "production")
ADDRESS = web_address_of(*LANE)
REQUEST = DEPLOYMENT / "private" / "control-release.json"


@contextmanager
def control_turn() -> Generator[None]:
    legacy = DEPLOYMENT / "offline-backups"
    with (legacy / "release.lock").open("a") as release, (legacy / "upgrade.lock").open("a") as upgrade:
        try:
            flock(release, LOCK_EX | LOCK_NB)
            flock(upgrade, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            reason = "Another control release or data operation holds the installed control state."
            raise NeedsOperator(reason) from None
        if any((legacy / phase).exists() for phase in ("pending", "activating")):
            reason = "Finish the installed legacy recovery before using the shared control move."
            raise NeedsOperator(reason)
        yield


def control_proxy(host: ContainerHost) -> TraefikProxy:
    proxy = host.find_container(PROXY_NAME)
    if proxy is None:
        reason = "Adopt the control route on its private loopback proxy before starting a release."
        raise NeedsOperator(reason)
    bindings = proxy.attrs["HostConfig"]["PortBindings"]
    if len(bindings.get("443/tcp", [])) != 1:
        reason = "The control proxy does not have one private HTTPS listener."
        raise NeedsOperator(reason)
    proxy = TraefikProxy.on_control(host, int(bindings["443/tcp"][0]["HostPort"]))
    loopback_proxy(host, proxy)
    return proxy


def currently_serving(host: ContainerHost, proxy: TraefikProxy) -> RunningInstance:
    route = proxy.read().route_of(ADDRESS)
    if not is_loaded_as_written(route) or route.in_maintenance:
        reason = "The control route has no confirmed serving build. Resume its existing request."
        raise NeedsOperator(reason)
    seen = host.read_for_move(LANE)
    for part in seen.instances:
        if part.container == route.sends_visitors_to and part.state is InstanceState.RUNNING and not part.other_image:
            return part
    reason = "The control route does not point at a running installed build."
    raise NeedsOperator(reason)


def revision_of(host: ContainerHost, instance: RunningInstance) -> str:
    container = host.find_container(instance.container)
    image = container.image if container is not None else None
    revision = image.labels.get("org.opencontainers.image.revision") if image is not None else None
    if not revision or not re.fullmatch(r"[0-9a-f]{40}", revision):
        reason = "The serving control image did not report its full revision."
        raise NeedsOperator(reason)
    return revision


def backup_binding() -> GuestBackup:
    executor = DEPLOYMENT / "executor-tls"
    details = executor / "control"
    binding = GuestBinding.model_validate_json((details / "guest.json").read_bytes())
    guest = GuestBackup.connect(
        binding.origin, binding.node, binding.storage, binding.vmid, executor / "proxmox.token", details / "proxmox-ca.pem"
    )
    guest.check_guest(binding.hostname)
    return guest


def begin_control(host: ContainerHost, proxy: TraefikProxy, request: Path, args: argparse.Namespace) -> None:
    original = currently_serving(host, proxy)
    if revision_of(host, original) != args.serving:
        reason = "The serving control build changed after qualification. Request the release again."
        raise NeedsOperator(reason)
    image = host.client.images.get(args.image)
    expected = {
        "org.opencontainers.image.revision": args.revision,
        "launchplane.run-id": str(args.run),
        "launchplane.run-attempt": str(args.attempt),
    }
    if not expected.items() <= image.labels.items():
        reason = "The staged control image does not match the exact qualified publication."
        raise NeedsOperator(reason)
    description = read_control_script(original)
    installed = shell_output(host, original.container, [SERVER, "shell", "--no-http", "--log-level=error"], description)
    product = Product.model_validate(installed["description"])
    target = LaneBuild(
        product=PRODUCT,
        lane="production",
        build=args.image,
        published=True,
        public_host=proxy.read().route_of(ADDRESS).public_host,
        settings_revision=product.settings_revision,
    )
    write_control_record(
        request,
        ControlRecord(
            generation=new_generation(),
            revision=args.revision,
            publishing_run=args.run,
            publishing_attempt=args.attempt,
            target=target,
            original=original,
            original_product=product,
            registration=installed["registration"],
        ).model_dump_json(),
    )


def launch(host: ContainerHost, proxy: TraefikProxy, request: Path, origin: str) -> int:
    journal = ControlJournal(request)
    record = journal.record
    product = record.original_product
    if product.odoo is None:
        missing_odoo = "The adopted control registration must describe its Odoo build."
        raise NeedsOperator(missing_odoo)
    shell = shlex.split(product.odoo.shell)
    lanes = Lanes(host, proxy, lambda _product: product, control_door=ControlDoor(DEPLOYMENT, origin))

    def release_permission() -> str | None:
        serving = currently_serving(host, proxy)
        if serving.container != record.original.container:
            return "The installed control build changed before maintenance."
        hold = shell_output(
            host,
            serving.container,
            shell,
            "return {'held': bool(env['launchplane.product'].browse(input_args['product']).releases_held)}",
            {"product": record.registration},
        )
        return RELEASE_HELD if hold["held"] else None

    def publish(confirmed: ControlRecord) -> int:
        result = confirmed.result
        if result is None or result.move.container_receiving_visitors is None:
            reason = "The control move has no serving instance for its release record."
            raise NeedsOperator(reason)
        payload = confirmed.model_dump(
            mode="json",
            include={
                "generation",
                "registration",
                "original",
                "original_product",
                "revision",
                "publishing_run",
                "publishing_attempt",
                "verdict",
                "result",
            },
        )
        value = shell_output(host, result.move.container_receiving_visitors, shell, history_script, payload)
        return int(value["request"])

    number = finish_control_request(lanes, journal, release_permission, publish)
    if journal.record.result is None:
        missing_result = "The release record does not identify the result."
        raise NeedsOperator(missing_result)
    move = journal.record.result.move
    sys.stdout.write(f"Control release request {number}: {move.outcome}. Serving {move.container_receiving_visitors}.\n")
    if move.error:
        sys.stderr.write(move.error + "\n")
    return int(move.outcome in NOT_A_SUCCESS)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run or resume the requested release on an adopted control host.")
    subcommands = parser.add_subparsers(dest="action", required=True)
    subcommands.add_parser("state")
    start = subcommands.add_parser("start")
    for name in ("revision", "serving", "image"):
        start.add_argument(name)
    start.add_argument("run", type=int)
    start.add_argument("attempt", type=int)
    resume = subcommands.add_parser("resume")
    resume.add_argument("revision")
    args = parser.parse_args()
    host = ContainerHost(
        docker.DockerClient(base_url="unix:///var/run/docker.sock"), "/var/run/docker.sock", storage_root="/srv/launchplane/data"
    )
    try:
        proxy = control_proxy(host)
        if args.action == "state":
            pending = ControlJournal(REQUEST).record if REQUEST.is_file() else None
            if pending is not None and pending.request_id is None:
                sys.stdout.write(f"resume {pending.revision}\n")
            else:
                serving = revision_of(host, currently_serving(host, proxy))
                sys.stdout.write(f"start {serving}\n")
            return
        if not re.fullmatch(r"[0-9a-f]{40}", args.revision):
            parser.error("Request the full tested control revision.")
        with control_turn():
            active = ControlJournal(REQUEST).record if REQUEST.is_file() else None
            pending = active is not None and active.request_id is None
            if args.action == "start":
                if pending:
                    parser.error("Finish the existing control release before requesting another build.")
                begin_control(host, proxy, REQUEST, args)
            elif active is None or active.revision != args.revision:
                parser.error("The active control release changed. Read it again from the host.")
            host.connect_guest_backup = backup_binding
            settings = json.loads((DEPLOYMENT / "private/production-sign-in.json").read_text())
            status = launch(host, proxy, REQUEST, settings["web_base_url"].removeprefix("https://"))
            raise SystemExit(status)
    except RefreshWaiting as error:
        message = f"{error}\nNext actor is {error.actor}."
        raise SystemExit(message) from None
    except Stopped as error:
        raise SystemExit(str(error)) from None
    finally:
        host.close()


if __name__ == "__main__":
    main()
