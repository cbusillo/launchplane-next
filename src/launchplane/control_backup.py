import os
import subprocess
import sys
from configparser import ConfigParser, DuplicateOptionError, DuplicateSectionError, ParsingError
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from docker import DockerClient
from docker.errors import DockerException
from docker.models.containers import Container

from launchplane.backup import FRESHNESS, BackupFacts, ControlBackupStatus, Snapshot, read_control_backup_status
from launchplane.container_host import ContainerHost
from launchplane.control_release import PRODUCT
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, ReplicaDamaged, command_result
from launchplane.instance import new_generation
from launchplane.replication import BackupHost, ReplicaBase, receive_token, replicate, resume_guid
from launchplane.storage import Storage

DATA_SET = "launchplane-control"
PROJECT = "launchplane-odoo"
PGDATA = "/var/lib/postgresql/data"
ODOO_DATA = "/volumes/data"
FILESTORE = f"{ODOO_DATA}/filestore"
DATABASE = "launchplane_odoo"
SOCKET = "unix:///var/run/docker.sock"
STATUS = Path("private/control-backup-status/status.json")
UPGRADE_BUSY = 75


class BackupDeferred(ContainerHostRefused):
    pass


@dataclass(frozen=True)
class Destination:
    name: str
    base: ReplicaBase | None = None


def running(client: DockerClient, service: str) -> Container:
    labels = [f"com.docker.compose.project={PROJECT}", f"com.docker.compose.service={service}", "com.docker.compose.oneoff=False"]
    filters: dict[str, str | list[str] | bool] = {"label": labels}
    containers = client.containers.list(filters=filters)
    if len(containers) != 1:
        raise ContainerHostRefused(f"Could not identify the running production {service} container.")
    return containers[0]


def read(container: Container, *command: str) -> str:
    answer = command_result(container, list(command))
    if not answer.succeeded:
        raise ContainerHostRefused(f"Could not verify control storage with {command[0]} in {container.name}.")
    return answer.output


def require_mount(container: Container, source: Path, target: str) -> None:
    if source.resolve(strict=True) != source:
        raise ContainerHostRefused(f"The control mount for {target} resolves outside its assigned path.")
    found = source.stat()
    if read(container, "stat", "-Lc", "%d:%i", "--", target) != f"{found.st_dev}:{found.st_ino}":
        raise ContainerHostRefused(f"The running {container.name} uses a different mount for {target}.")


def require_database(database: Container, directory: Path) -> None:
    if not (directory / "PG_VERSION").is_file():
        raise ContainerHostRefused("The assigned control PGDATA has no PG_VERSION.")
    require_mount(database, directory, PGDATA)
    control = read(database, "env", "LC_ALL=C", "pg_controldata", PGDATA)
    stored = dict(line.split(":", 1) for line in control.splitlines() if ":" in line).get("Database system identifier", "").strip()
    live = read(
        database,
        "sh",
        "-ec",
        'export PGPASSWORD="$(cat /run/secrets/postgres_password)"; exec psql -XAtq -v ON_ERROR_STOP=1 -U postgres "$@"',
        "psql",
        "-h",
        "/var/run/postgresql",
        "-d",
        DATABASE,
        "-c",
        "SHOW data_directory; SELECT system_identifier FROM pg_control_system();",
    )
    if not stored.isdecimal() or live.splitlines() != [PGDATA, stored]:
        raise ContainerHostRefused("The assigned PGDATA is a different cluster from the running control database.")


def require_filestore(containers: tuple[Container, ...], directory: Path) -> None:
    for container in containers:
        config = ConfigParser(interpolation=None)
        try:
            config.read_string(read(container, "cat", "/etc/odoo.conf"))
        except (DuplicateOptionError, DuplicateSectionError, ParsingError) as error:
            raise ContainerHostRefused(f"Could not read the running {container.name} configuration.") from error
        if config.get("options", "data_dir", fallback="") != ODOO_DATA or config.get("options", "db_name", fallback="") != DATABASE:
            raise ContainerHostRefused(f"The running {container.name} is configured for a different control filestore.")
        require_mount(container, directory, FILESTORE)


def image_reference(client: DockerClient, container: Container, repository: str) -> str:
    image_id = str(container.attrs["Image"])
    image = client.images.get(image_id)
    digests: list[str] = image.attrs.get("RepoDigests") or []
    prefix = f"{repository}@sha256:"
    return next((digest for digest in digests if digest.removeprefix("docker.io/library/").startswith(prefix)), image_id)


def capture(host: BackupHost) -> Snapshot:
    storage = host.storage
    name = storage.name(DATA_SET)
    directory = Path(storage.directory(DATA_SET))
    children = storage.run("zfs", "list", "-H", "-r", "-t", "filesystem,volume", "-o", "name", name).splitlines()
    if children != [name] or not storage.mounted(storage.inventory(), f"{PRODUCT}/production", DATA_SET):
        raise ContainerHostRefused("Control backup needs one mounted ZFS data set without children.")
    database = running(host.client, "db")
    require_database(database, directory / "database")
    for part in ("database", "database/pg_wal", "filestore"):
        path = directory / part
        if path.is_symlink() or path.stat().st_dev != directory.stat().st_dev:
            raise ContainerHostRefused(f"Control {part} is on a different filesystem from the snapshot.")
    web = running(host.client, "odoo")
    require_filestore((web, running(host.client, "worker"), running(host.client, "reader")), directory / "filestore")
    return storage.capture(
        BackupFacts(
            product=PRODUCT,
            lane="production",
            data_set=DATA_SET,
            generation=new_generation(),
            build=image_reference(host.client, web, "ghcr.io/cbusillo/launchplane-next"),
            settings_revision="",
            files=True,
            database_build=image_reference(host.client, database, "postgres"),
        )
    )


def source_backups(storage: Storage) -> list[Snapshot]:
    name = storage.name(DATA_SET)
    return [
        snapshot
        for snapshot in storage.backups(PRODUCT)
        if snapshot.name.partition("@")[0] == name and snapshot.facts.lane == "production"
    ]


def guarded_capture(storage: Storage) -> Snapshot:
    answer = subprocess.run(
        ["./upgrade-offline", "--guard", sys.executable, "-m", "launchplane.control_backup", "capture"],
        capture_output=True,
        check=False,
        text=True,
    )
    if answer.returncode == UPGRADE_BUSY:
        raise BackupDeferred(answer.stderr.strip())
    if answer.returncode:
        raise ContainerHostRefused(answer.stderr.strip() or "The control snapshot did not complete.")
    return storage.read_backup(answer.stdout.strip())


def matching_head(target: Storage, names: list[str], captured: Snapshot, by_guid: dict[str, Snapshot]) -> Destination | None:
    for name in sorted(names, key=lambda value: value.partition("@")[2], reverse=True):
        try:
            copies = target.read_backups(name)
        except ContainerHostRefused:
            continue
        if len(copies) != 1 or not (copy := copies[0]).received:
            continue
        original = by_guid.get(copy.guid)
        if original is None or not original.matches(copy):
            continue
        try:
            target.require_readable_replica(name)
        except ReplicaDamaged:
            continue
        base = None if original.guid == captured.guid else ReplicaBase(original, copy)
        return Destination(name.partition("@")[0].rsplit("/", 1)[-1], base)
    return None


def choose_destination(target: Storage, lineage: str, captured: Snapshot, sources: list[Snapshot]) -> Destination:
    prefix = f"{target.root}/control-{lineage}-"
    inventory = target.inventory()
    heads: dict[str, str] = {}
    for name in sorted(inventory, reverse=True):
        data_set, separator, _ = name.partition("@")
        if separator and data_set.startswith(prefix):
            heads.setdefault(data_set, name)
    for name, item in inventory.items():
        if not name.startswith(prefix) or "@" in name or item.mounted != "no" or item.owner != f"{PRODUCT}/production":
            continue
        if name not in heads and resume_guid(target, receive_token(target, name)) == captured.guid:
            return Destination(name.rsplit("/", 1)[-1])
    found = matching_head(
        target,
        [name for root, name in heads.items() if inventory[root].mounted == "no"],
        captured,
        {snap.guid: snap for snap in sources if snap.facts.generation <= captured.facts.generation},
    )
    if found is not None:
        return found
    candidate = f"control-{lineage}-{captured.facts.generation}"
    if target.name(candidate) in inventory:
        candidate = f"{candidate}-{new_generation()}"
    return Destination(candidate)


def write_status(path: Path, status: ControlBackupStatus) -> None:
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as temp:
        temporary = Path(temp.name)
        temp.write(status.model_dump_json(exclude_none=True).encode())
        temp.flush()
        temporary.chmod(0o644)
        temporary.replace(path)


def snapshot_to_send(storage: Storage, latest: Snapshot | None, previous: ControlBackupStatus) -> Snapshot:
    if latest and latest.guid != previous.guid and datetime.now(UTC) - latest.created < FRESHNESS:
        return latest
    return guarded_capture(storage)


def send(source: BackupHost, target: BackupHost, previous: ControlBackupStatus) -> Snapshot:
    source_info: dict[str, object] = source.client.info()
    target_info: dict[str, object] = target.client.info()
    if not source_info.get("ID") or not target_info.get("ID") or source_info["ID"] == target_info["ID"]:
        raise ContainerHostRefused("Control backups need a receiver on a different Docker host.")
    origin = source.storage
    lineage = origin.run("zfs", "get", "-Hp", "-o", "value", "guid", origin.name(DATA_SET))
    if not lineage.isascii() or not lineage.isdecimal():
        raise ContainerHostRefused("The control data set did not report a ZFS GUID.")
    sources = source_backups(origin)
    captured = snapshot_to_send(origin, next(iter(sources), None), previous)
    destination = choose_destination(target.storage, lineage, captured, [captured, *sources])
    received = replicate(source, target, captured, destination.name, base=destination.base)
    sys.stdout.write(f"Received control snapshot {received.snapshot.name} intact ({received.bytes_sent} bytes).\n")
    return received.snapshot


def is_control_replica(target: Storage, copy: Snapshot) -> bool:
    return (
        copy.name.startswith(f"{target.root}/control-")
        and copy.received
        and (copy.facts.product, copy.facts.lane, copy.facts.data_set) == (PRODUCT, "production", DATA_SET)
    )


def restore(target: Storage, name: str, destination: str) -> BackupFacts:
    copy = target.read_backup(name)
    origin = target.inventory().get(name.partition("@")[0])
    if not is_control_replica(target, copy) or origin is None or origin.mounted != "no":
        raise ContainerHostRefused("The control replica is incomplete or is not an unmounted control backup.")
    target.restore(copy, "testing", destination, copy.facts.generation)
    return copy.facts


def main() -> None:
    try:
        run()
    except (ContainerHostError, DockerException, OSError, KeyError, ValueError) as error:
        sys.exit(str(error))


def source_host(client: DockerClient) -> BackupHost:
    return BackupHost(client, SOCKET, Storage.on(client, SOCKET, os.environ["LP_CONTROL_BACKUP_SOURCE"]))


def receiver() -> ContainerHost:
    return ContainerHost.connect(
        os.environ["LP_CONTROL_BACKUP_RECEIVER"],
        Path(os.environ["LP_CONTROL_BACKUP_CERTIFICATES"]),
        storage_root=os.environ["LP_CONTROL_BACKUP_TARGET"],
        role="executor",
    )


def send_and_report(source: BackupHost) -> None:
    previous = read_control_backup_status(STATUS) or ControlBackupStatus(intact=False)
    last_verified = previous.model_copy(update={"verified_at": previous.last_verified_at, "intact": False})
    intact = False
    try:
        connection = receiver()
        with closing(connection.client):
            target = BackupHost(connection.client, connection.address, connection.lane_storage())
            snapshot = send(source, target, previous)
            write_status(
                STATUS,
                ControlBackupStatus(guid=snapshot.guid, captured_at=snapshot.created, verified_at=datetime.now(UTC), intact=True),
            )
            intact = True
            now = datetime.now(UTC)
            source.storage.prune_snapshots(source_backups(source.storage), now)
            target.storage.prune_snapshots(
                [copy for copy in target.storage.backups(PRODUCT) if is_control_replica(target.storage, copy)], now
            )
    except BackupDeferred as error:
        write_status(STATUS, last_verified.model_copy(update={"deferred": True}))
        sys.stdout.write(f"Backup deferred for control upgrade. {error}\n")
    except ContainerHostError, DockerException, OSError, KeyError, ValueError:
        if not intact:
            write_status(STATUS, last_verified.model_copy(update={"deferred": False}))
        raise


def restore_from_config(name: str, destination: str) -> BackupFacts:
    if os.getenv("LP_CONTROL_BACKUP_RECEIVER"):
        target = receiver()
        with closing(target.client):
            return restore(target.lane_storage(), name, destination)
    with closing(DockerClient(base_url=SOCKET, timeout=15)) as client:
        return restore(Storage.on(client, SOCKET, os.environ["LP_CONTROL_BACKUP_TARGET"]), name, destination)


def run() -> None:
    match sys.argv[1:]:
        case ["restore", name, destination]:
            facts = restore_from_config(name, destination)
            sys.stdout.write(f"{facts.database_build or '-'} {facts.build}\n")
        case [] | ["capture"]:
            with closing(DockerClient(base_url=SOCKET, timeout=15)) as client:
                source = source_host(client)
                if sys.argv[1:]:
                    sys.stdout.write(f"{capture(source).name}\n")
                else:
                    send_and_report(source)
        case _:
            raise ValueError("Run control_backup or control_backup restore RECEIVED-SNAPSHOT PRIVATE-DATA-SET.")


if __name__ == "__main__":
    main()
