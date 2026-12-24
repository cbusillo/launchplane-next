import os
import re
import shutil
from hashlib import file_digest, sha1
from pathlib import Path


class PairError(ValueError):
    pass


def copy_filestore(source: Path, destination: Path) -> None:
    destination.mkdir(parents=True)
    for folder in (destination, destination.parent, destination.parent.parent):
        os.chown(folder, 1000, 1000)
    for path in source.iterdir():
        if path.name in {"checklist", "upload"} and path.is_dir() and not path.is_symlink():
            continue
        if not re.fullmatch(r"[0-9a-f]{2}", path.name) or path.is_symlink() or not path.is_dir():
            raise PairError("The captured filestore contains an unexpected path.")
        bucket = destination / path.name
        bucket.mkdir()
        os.chown(bucket, 1000, 1000)
        for item in path.iterdir():
            if not re.fullmatch(path.name + r"[0-9a-f]{38}", item.name) or item.is_symlink() or not item.is_file():
                raise PairError("The captured filestore contains an unexpected file.")
            copied = bucket / item.name
            shutil.copyfile(item, copied)
            os.chown(copied, 1000, 1000)


def verify_attachments(filestore: Path, attachments: list[tuple[str, str]]) -> None:
    for name, checksum in attachments:
        if not re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{40}", name):
            raise PairError("A loaded attachment has an invalid filestore path.")
        path = filestore / name
        try:
            with path.open("rb") as stream:
                actual = file_digest(stream, lambda: sha1(usedforsecurity=False)).hexdigest()
        except OSError as error:
            raise PairError(f"Attachment {name} is missing from the paired filestore.") from error
        if actual != checksum:
            raise PairError(f"Attachment {name} does not match the paired filestore.")
