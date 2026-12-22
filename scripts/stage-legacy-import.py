import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
from datetime import UTC, datetime
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from pydantic import TypeAdapter

from launchplane.data_set import DATA_PATH, DATABASE_NAME, SET_UP_SCRIPT
from launchplane.guest_backup import Archive
from launchplane.legacy_import import CheckedCapture, LegacyImportError

LOAD_POSTGRES = f"""\
initdb -A trust >/dev/null
pg_ctl -o "-c listen_addresses=" -w start >/dev/null
trap "pg_ctl -m fast -w stop >/dev/null" EXIT
{SET_UP_SCRIPT}
pg_restore --no-owner --no-acl --role=app --exit-on-error --single-transaction --dbname={DATABASE_NAME}
"""
LOAD = 'install -d -m 0700 -o postgres -g postgres "$PGDATA" && exec gosu postgres bash -ec ' + shlex.quote(LOAD_POSTGRES)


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


def load_database(dump: Path, database: Path, image: str) -> None:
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
        LOAD,
    ]
    with dump.open("rb", buffering=0) as source:
        if source.read(5) != b"PGDMP":
            raise LegacyImportError("Supply a PostgreSQL custom-format dump of the captured Odoo database.")
        source.seek(0)
        result = subprocess.run(  # noqa: S603
            command, stdin=source, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
        )
    if result.returncode:
        raise LegacyImportError(
            "The isolated PostgreSQL load failed. Check the dump, its extensions and the testing database image."
        )


def copy_filestore(source: Path, destination: Path) -> None:
    destination.mkdir(parents=True)
    for folder in (destination, destination.parent, destination.parent.parent):
        os.chown(folder, 1000, 1000)
    for path in source.iterdir():
        if path.name == "checklist":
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


def stage(arguments: argparse.Namespace) -> str:
    archive = newest_checked(arguments.catalog, arguments.volume, arguments.guest)
    if arguments.destination.resolve() != arguments.destination or not arguments.destination.is_dir():
        raise LegacyImportError("The import destination must be the absolute private staging directory.")
    started = monotonic()
    with TemporaryDirectory(prefix=".legacy-", dir=arguments.destination) as pending:
        work = Path(pending)
        package = work / "bundle"
        database = work / "plain/database"
        database.mkdir(parents=True)
        load_database(arguments.dump.resolve(strict=True), database, arguments.image)
        loaded = monotonic() - started
        copy_filestore(arguments.filestore.resolve(strict=True), work / "plain/files/filestore" / DATABASE_NAME)
        package.mkdir()
        with tarfile.open(package / "plain.tar", "w") as stream:
            stream.add(work / "plain", arcname="plain")
        with (package / "plain.tar").open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        receipt = (
            CheckedCapture(
                registration=arguments.registration,
                guest=arguments.guest,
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
        package.rename(arguments.destination / name)
    print(f"PostgreSQL load took {loaded:.1f}s. Filestore and packaging took {monotonic() - started - loaded:.1f}s.")  # noqa: T201
    return name


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage a checked legacy Odoo backup on an isolated testing host.")
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--volume", required=True)
    parser.add_argument("--guest", type=int, required=True)
    parser.add_argument("--registration", type=int, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--dump", type=Path, required=True)
    parser.add_argument("--filestore", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    os.umask(0o022)
    try:
        print(stage(parser.parse_args()))  # noqa: T201
    except LegacyImportError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
