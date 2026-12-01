import hashlib
import json
import shutil
import sys
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, TemporaryFile
from typing import IO
from zipfile import ZipFile


def attachment_error(
    attachments: Iterable[tuple[str, str]], open_file: Callable[[str], AbstractContextManager[IO[bytes]]]
) -> str | None:
    for path, checksum in attachments:
        try:
            with open_file(path) as stream:
                digest = hashlib.sha1(usedforsecurity=False)
                while chunk := stream.read(1_048_576):
                    digest.update(chunk)
        except (OSError, KeyError) as _error:
            return "An attachment in the control backup has no readable file."
        if digest.hexdigest() != checksum:
            return "A control backup attachment failed its checksum."
    return None


def check(archive_path: Path, expected: Path) -> None:
    with ZipFile(archive_path) as archive:
        if not {"dump.sql", "manifest.json"}.issubset(archive.namelist()) or archive.testzip() is not None:
            raise SystemExit("The paired control backup is incomplete.")
        reason = attachment_error(json.loads(expected.read_text()), lambda path: archive.open(f"filestore/{path}"))
        if reason:
            raise SystemExit(reason)


def dump(archive_path: Path, server_version: int) -> None:
    with ZipFile(archive_path) as archive, archive.open("dump.sql") as sql:
        if server_version < 170_000:
            for line in sql:
                if line != b"SET transaction_timeout = 0;\n":
                    sys.stdout.buffer.write(line)
                if line.startswith(b"SET row_security = "):
                    break
        shutil.copyfileobj(sql, sys.stdout.buffer)


def restore_files(destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryFile() as spool, TemporaryDirectory(dir=destination.parent) as directory:
        # noinspection PyTypeChecker
        shutil.copyfileobj(sys.stdin.buffer, spool)
        stage = Path(directory)
        incoming = stage / "filestore"
        incoming.mkdir()
        with ZipFile(spool) as archive:
            for entry in archive.infolist():
                if not entry.filename.startswith("filestore/"):
                    continue
                relative = PurePosixPath(entry.filename).relative_to("filestore")
                if ".." in relative.parts:
                    raise SystemExit("The control backup contains an invalid filestore path.")
                archive.extract(entry, stage)
        previous = stage / "previous"
        if destination.exists():
            destination.rename(previous)
        try:
            incoming.rename(destination)
        except OSError:
            if previous.exists():
                previous.rename(destination)
            raise


def main(args: list[str]) -> None:
    match args:
        case ["check", archive, expected]:
            check(Path(archive), Path(expected))
        case ["dump", archive, version]:
            dump(Path(archive), int(version))
        case ["restore-files", destination]:
            restore_files(Path(destination))
        case _:
            raise SystemExit("Use check, dump or restore-files.")


if __name__ == "__main__":
    main(sys.argv[1:])
