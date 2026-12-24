import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
from contextlib import closing
from datetime import UTC, datetime
from hashlib import file_digest, sha1, sha256
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

import docker
from pydantic import AwareDatetime, TypeAdapter

from launchplane.adoption import AdoptionSource, record_adoption
from launchplane.container_host import ContainerHost
from launchplane.data_set import DATA_PATH, DATABASE_NAME, PSQL, SET_UP_COMPLETE, SET_UP_SCRIPT
from launchplane.docker_answers import ContainerHostError
from launchplane.guest_backup import Archive
from launchplane.legacy_import import CheckedCapture, LegacyImportError
from launchplane.overlay_copy import pair_digest
from launchplane.storage import DATA

LOAD_POSTGRES = f"""\
initdb -A trust >/dev/null
pg_ctl -o "-c listen_addresses=" -w start >/dev/null
trap "pg_ctl -m fast -w stop >/dev/null" EXIT
{SET_UP_SCRIPT}
pg_restore --no-owner --no-acl --role=app --exit-on-error --single-transaction --dbname={DATABASE_NAME}
printf '%s\\n' "$PGDATA"
"""
ATTACHMENT_SQL = """\
SELECT coalesce(json_agg(json_build_array(store_fname, checksum)), '[]')
FROM (SELECT DISTINCT store_fname, checksum FROM ir_attachment WHERE store_fname <> '') AS files;
"""
READ_ATTACHMENTS = f"""\
{PSQL} --dbname={DATABASE_NAME} <<'SQL'
{ATTACHMENT_SQL}
SQL
touch "$PGDATA/{SET_UP_COMPLETE}"
"""


def load_command(*, production: bool) -> str:
    script = LOAD_POSTGRES + (READ_ATTACHMENTS if production else "")
    return 'install -d -m 0700 -o postgres -g postgres "$PGDATA" && exec gosu postgres bash -ec ' + shlex.quote(script)


def newest_checked(catalog: Path, volume: str, guest: int) -> Archive:
    prefix, separator, capture = volume.rpartition("/")
    if not separator or not capture or not prefix.endswith(f":backup/ct/{guest}"):
        raise LegacyImportError("Select a PBS LXC archive for the source guest.")
    rows = TypeAdapter(list[dict[str, object]]).validate_python(json.loads(catalog.read_text()))
    checked: list[Archive] = []
    for row in rows:
        identifier = row.get("volid")
        if not isinstance(identifier, str) or not identifier.startswith(f"{prefix}/"):
            continue
        entry = Archive.model_validate({"vmid": guest} | row)
        if entry.vmid == guest and entry.size > 0 and entry.verification and entry.verification.state == "ok":
            checked.append(entry)
    chosen = max(checked, key=lambda candidate: (candidate.ctime, candidate.volid), default=None)
    if chosen is None or chosen.volid != volume:
        raise LegacyImportError("Restore the newest checked capture of the source guest before staging an import.")
    return chosen


def load_database(dump: Path, database: Path, image: str, *, production: bool = False) -> list[tuple[str, str]]:
    command = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--network=none",
        "--entrypoint=bash",
        "--mount",
        f"type=bind,source={database},target={DATA_PATH}",
        image,
        "-ec",
        load_command(production=production),
    ]
    with dump.open("rb", buffering=0) as source:
        if source.read(5) != b"PGDMP":
            raise LegacyImportError("Supply a PostgreSQL custom-format dump of the captured Odoo database.")
        source.seek(0)
        result = subprocess.run(  # noqa: S603
            command, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False
        )
    if result.returncode:
        raise LegacyImportError("The isolated PostgreSQL load failed. Check the dump, its extensions and the database image.")
    data_directory, _, rows = result.stdout.partition(b"\n")
    check_loaded_cluster(database, PurePosixPath(os.fsdecode(data_directory)), production=production)
    if production:
        try:
            return TypeAdapter(list[tuple[str, str]]).validate_json(rows)
        except ValueError as error:
            raise LegacyImportError("Could not read the file-backed attachments from the loaded database.") from error
    return []


def check_loaded_cluster(database: Path, data_directory: PurePosixPath, *, production: bool) -> None:
    mount = PurePosixPath(DATA_PATH)
    if not data_directory.is_relative_to(mount):
        raise LegacyImportError("The database image keeps PostgreSQL outside its managed data mount.")
    cluster = database / data_directory.relative_to(mount)
    if not cluster.resolve().is_relative_to(database) or not (cluster / "global/pg_control").is_file():
        raise LegacyImportError("PostgreSQL did not leave a cluster in the managed data mount. Check the database image.")
    if production and not (cluster / SET_UP_COMPLETE).is_file():
        raise LegacyImportError("The staged database setup did not complete.")


def copy_filestore(source: Path, destination: Path) -> None:
    destination.mkdir(parents=True)
    for folder in (destination, destination.parent, destination.parent.parent):
        os.chown(folder, 1000, 1000)
    for path in source.iterdir():
        if path.name in {"checklist", "upload"} and path.is_dir() and not path.is_symlink():
            continue
        if not re.fullmatch(r"[0-9a-f]{2}", path.name) or path.is_symlink() or not path.is_dir():
            raise LegacyImportError("The captured filestore contains an unexpected path.")
        bucket = destination / path.name
        bucket.mkdir()
        os.chown(bucket, 1000, 1000)
        for item in path.iterdir():
            if not re.fullmatch(path.name + r"[0-9a-f]{38}", item.name) or item.is_symlink() or not item.is_file():
                raise LegacyImportError("The captured filestore contains an unexpected file.")
            copied = bucket / item.name
            shutil.copyfile(item, copied)
            os.chown(copied, 1000, 1000)


def verify_attachments(filestore: Path, attachments: list[tuple[str, str]]) -> None:
    for name, checksum in attachments:
        if not re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{40}", name):
            raise LegacyImportError("A loaded attachment has an invalid filestore path.")
        path = filestore / name
        try:
            with path.open("rb") as stream:
                actual = file_digest(stream, lambda: sha1(usedforsecurity=False)).hexdigest()
        except OSError as error:
            raise LegacyImportError(f"Attachment {name} is missing from the paired filestore.") from error
        if actual != checksum:
            raise LegacyImportError(f"Attachment {name} does not match the paired filestore.")


def stage(arguments: argparse.Namespace) -> str:
    archive = newest_checked(arguments.catalog, arguments.volume, arguments.guest)
    if arguments.destination.resolve() != arguments.destination or not arguments.destination.is_dir():
        raise LegacyImportError("The import destination must be the absolute private staging directory.")
    if arguments.production_pair and arguments.destination.stat().st_mode & 0o077:
        raise LegacyImportError("The production staging directory must be private to its operator.")
    if arguments.production_pair:
        fence = arguments.writers_stopped_at
        if fence is None or not fence.timestamp() < archive.ctime <= datetime.now(UTC).timestamp():
            raise LegacyImportError("Stage production only from the checked archive taken after the writers stopped.")
    started = monotonic()
    with TemporaryDirectory(prefix=".legacy-", dir=arguments.destination) as pending:
        work = Path(pending)
        database = work / "plain/database"
        database.mkdir(parents=True)
        attachments = load_database(
            arguments.dump.resolve(strict=True), database, arguments.image, production=arguments.production_pair
        )
        loaded = monotonic() - started
        filestore = work / "plain/files/filestore" / DATABASE_NAME
        copy_filestore(arguments.filestore.resolve(strict=True), filestore)
        if arguments.production_pair:
            verify_attachments(filestore, attachments)
            capture = sha256(archive.volid.encode()).hexdigest()[:16]
            name = f"live-{capture}-{uuid4().hex}"
            plain = work / "plain"
            plain.chmod(0o700)
            adoption = getattr(arguments, "adoption", None)
            if adoption:
                name = publish_adoption(work, adoption, archive, arguments.registration, arguments.destination)
            else:
                publish_pair(plain, arguments.destination / name)
        else:
            name = package_for_testing(work, arguments.destination, arguments.registration, archive)
    print(f"PostgreSQL load took {loaded:.1f}s. Filestore and staging took {monotonic() - started - loaded:.1f}s.")  # noqa: T201
    return name


def publish_adoption(work: Path, configuration: Path, archive: Archive, registration: int, destination: Path) -> str:
    if destination != Path(DATA):
        raise LegacyImportError("An adoption pair must be staged on the delegated production data mount.")
    source = AdoptionSource.model_validate_json(configuration.read_bytes())
    capture = CheckedCapture(
        registration=registration,
        guest=archive.vmid,
        volume=archive.volid,
        capture=datetime.fromtimestamp(archive.ctime, UTC),
        archive_sha256=pair_digest(work / "plain"),
    )
    with closing(docker.from_env()) as client:
        proof = record_adoption(ContainerHost(client, "local"), source, capture)
    (work / "checked.json").write_text(proof.model_dump_json())
    publish_pair(work, destination / proof.stage)
    return proof.stage


def publish_pair(plain: Path, destination: Path) -> None:
    try:
        subprocess.run(["sync", "-f", plain], check=True)  # noqa: S603, S607
        plain.rename(destination)
        subprocess.run(["sync", "-f", destination], check=True)  # noqa: S603, S607
    except (OSError, subprocess.CalledProcessError) as error:
        raise LegacyImportError("Could not publish the staged data. Check the staging mount before retrying.") from error


def package_for_testing(work: Path, destination: Path, registration: int, archive: Archive) -> str:
    package = work / "bundle"
    package.mkdir()
    with tarfile.open(package / "plain.tar", "w") as stream:
        stream.add(work / "plain", arcname="plain")
    with (package / "plain.tar").open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    receipt = (
        CheckedCapture(
            registration=registration,
            guest=archive.vmid,
            volume=archive.volid,
            capture=datetime.fromtimestamp(archive.ctime, UTC),
            archive_sha256=digest,
        )
        .model_dump_json()
        .encode()
    )
    (package / "checked.json").write_bytes(receipt)
    for private_file in package.iterdir():
        private_file.chmod(0o600)
        os.chown(private_file, 1000, 1000)
    package.chmod(0o700)
    os.chown(package, 1000, 1000)
    name = sha256(receipt).hexdigest()
    package.rename(destination / name)
    return name


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage a checked legacy Odoo database and filestore on an isolated host.")
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--volume", required=True)
    parser.add_argument("--guest", type=int, required=True)
    parser.add_argument("--registration", type=int, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--dump", type=Path, required=True)
    parser.add_argument("--filestore", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--production-pair", action="store_true", help="Write a detached pair without issuing a testing receipt.")
    parser.add_argument("--writers-stopped-at", help="Time the source writers stopped, in ISO 8601 with a UTC offset.")
    parser.add_argument("--adoption", type=Path, help="Bind the production pair to the stopped site and its saved route.")
    arguments = parser.parse_args()
    if arguments.adoption and not arguments.production_pair:
        parser.error("--adoption requires --production-pair")
    os.umask(0o022)
    try:
        if arguments.writers_stopped_at is not None:
            arguments.writers_stopped_at = TypeAdapter(AwareDatetime).validate_python(arguments.writers_stopped_at)
        print(stage(arguments))  # noqa: T201
    except (ContainerHostError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
