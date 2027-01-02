import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Generator, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final, Literal, TypedDict

OVERLAY_METADATA: Final = ("user.overlay.", "trusted.overlay.")
SUPPORTED_METADATA: Final = frozenset({"opaque", "origin", "whiteout", "impure", "uuid"})
DATA_SET_NAME: Final = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*")
MOUNT_OPTIONS: Final = ("userxattr", "index=off", "redirect_dir=nofollow", "metacopy=off")
STORED_FILE: Final = re.compile(r"[0-9a-f]{40}")
SHARING_AT_ONCE: Final = 4
type Operation = Literal["delete", "file", "directory", "opaque"]
type Kind = Literal["file", "folder", "link", "other"]


class MergeReceipt(TypedDict):
    snapshot: str
    expected: str
    finished: bool


class RestoredFiles(TypedDict):
    files: dict[str, tuple[str, str]]
    placed: dict[str, str]


class CopyError(RuntimeError):
    pass


# A path's own questions, such as exists(), also answer no when the disk could not answer.
def kind_of(path: Path) -> Kind | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError, NotADirectoryError:
        return None
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "folder"
    return "link" if stat.S_ISLNK(mode) else "other"


def run(*arguments: str) -> None:
    result = subprocess.run(arguments, capture_output=True, text=True, check=False)  # noqa: S603 fixed commands below
    if result.returncode:
        raise CopyError(f"{arguments[0]} failed while preparing or folding the copy: {result.stderr.strip()}")


def overlay_path(path: Path) -> str:
    name = str(path)
    if not path.is_absolute() or path != path.resolve() or any(character in name for character in ",:\\\n"):
        raise CopyError(f"The overlay requires a canonical mount path: {path}")
    return name


def mount_info(path: Path) -> str | None:
    command = ("/usr/bin/findmnt", "--mountpoint", str(path), "--noheadings", "--output", "FSTYPE,OPTIONS")
    found = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603 fixed command above
    if found.returncode == 1 and not (found.stdout or found.stderr):
        return None
    if found.returncode:
        raise CopyError(f"The mount at {path} could not be read.")
    return found.stdout.strip()


@dataclass(frozen=True)
class Overlay:
    base: Path
    attempt: Path

    @property
    def upper(self) -> Path:
        return self.attempt / "upper"

    @property
    def view(self) -> Path:
        return self.attempt / "view"

    @property
    def receipt(self) -> Path:
        return self.attempt / "merge.json"

    @property
    def abandoned(self) -> Path:
        return self.attempt / "abandoned"

    @property
    def work(self) -> Path:
        return self.attempt / "work"

    @property
    def layers(self) -> tuple[str, ...]:
        return f"lowerdir={self.base}", f"upperdir={self.upper}", f"workdir={self.work}"

    @contextmanager
    def locked(self) -> Generator[None]:
        if self.base.is_relative_to(self.attempt) or self.attempt.is_relative_to(self.base):
            raise CopyError("The candidate and its base must be in separate directories.")
        for path in (self.base, self.attempt):
            overlay_path(path)
        self.attempt.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_file = self.attempt / "lock"
        with lock_file.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def prepare_layers(self) -> None:
        for path in (self.upper, self.work, self.view):
            overlay_path(path)
        if kind_of(self.base) != "folder" or kind_of(self.receipt) is not None or kind_of(self.abandoned) is not None:
            raise CopyError("The base is missing or this copy has already been taken out of use.")
        if self.base.stat().st_dev != self.attempt.stat().st_dev:
            raise CopyError("The copy and base must share the filesystem used to merge them.")
        is_new = kind_of(self.upper) is None
        for path in (self.upper, self.work):
            path.mkdir(exist_ok=True)
        if is_new:
            metadata(self.base, self.upper)

    def is_mounted(self, view: Path) -> bool:
        info = mount_info(view)
        if info is None:
            return False
        try:
            kind, options = info.split(maxsplit=1)
        except ValueError as error:
            raise CopyError("The mounted copy could not be read.") from error
        if kind != "overlay" or not set(self.layers).issubset(options.split(",")):
            raise CopyError("The mounted copy does not match the expected layers.")
        return True

    def discard(self) -> None:
        with self.locked():
            if kind_of(self.receipt) is not None:
                raise CopyError("The merge already started. Finish recovering it before using the base.")
            self.abandoned.touch()
            run("sync", "-f", str(self.attempt))
            for path in (self.view, self.work, self.upper):
                remove(path)

    def materialize(self, *, check_files: bool = False) -> None:
        with self.locked():
            if kind_of(self.attempt / "plain") is not None:
                return
            stage = self.attempt / "materializing"
            remove(stage)
            stage.mkdir()
            run("cp", "-a", "--reflink=auto", "--", f"{self.base}/.", str(stage))
            if check_files:
                check_file_copy(self.base, stage)
            run("sync", "-f", str(stage))
            remove(self.view)
            stage.replace(self.view)
            (self.attempt / "plain").touch()
            run("sync", "-f", str(self.attempt))

    def merge(self, verified_snapshot: str) -> None:
        with self.locked():
            self.merge_candidate(verified_snapshot)

    def merge_candidate(self, verified_snapshot: str) -> None:
        receipt = self.merge_receipt(verified_snapshot)
        if receipt["finished"]:
            return
        staged = self.attempt / "replacement"
        links: dict[tuple[int, int], Path] = {}
        entries = changes(self.upper)
        for path, operation in entries:
            source = self.upper / path
            destination = self.base / path
            apply(source, destination, operation, staged, links)
        for path, operation in reversed(entries):
            if operation in ("directory", "opaque"):
                metadata(self.upper / path, self.base / path)
        if self.digest(self.base) != receipt["expected"]:
            raise CopyError("The merged files differ from the checked candidate. The site must stay closed.")
        run("sync", "-f", str(self.base))
        receipt["finished"] = True
        self.save(receipt)

    def merge_receipt(self, snapshot: str, view: Path | None = None) -> MergeReceipt:
        if not snapshot:
            raise CopyError("A checked LXC snapshot is required before merging the copy.")
        if kind_of(self.receipt) is not None:
            saved: MergeReceipt = json.loads(self.receipt.read_text())
            if saved["snapshot"] != snapshot:
                raise CopyError("The merge belongs to another snapshot.")
            return saved
        if view is None or not self.is_mounted(view):
            raise CopyError("The candidate must be mounted before recording the data to merge.")
        receipt: MergeReceipt = {"snapshot": snapshot, "expected": self.digest(view), "finished": False}
        self.save(receipt)
        return receipt

    def digest(self, root: Path) -> str:
        digest = hashlib.sha256()
        links: dict[tuple[int, int], str] = {}
        for path, operation in changes(self.upper):
            digest.update(json.dumps([str(path), describe(root / path, operation, links)], sort_keys=True).encode())
        return digest.hexdigest()

    def save(self, receipt: MergeReceipt) -> None:
        staged = self.receipt.with_suffix(".pending")
        with staged.open("w") as stream:
            json.dump(receipt, stream)
            stream.flush()
            os.fsync(stream.fileno())
        staged.replace(self.receipt)
        run("sync", "-f", str(self.attempt))


def attributes(path: Path) -> dict[str, bytes]:
    return {name: os.getxattr(path, name, follow_symlinks=False) for name in os.listxattr(path, follow_symlinks=False)}


def visible(values: dict[str, bytes]) -> dict[str, bytes]:
    return {name: value for name, value in values.items() if not name.startswith(OVERLAY_METADATA)}


def operation_of(path: Path) -> Operation:
    mode = path.lstat()
    flags = {name.split(".", 2)[2]: value for name, value in attributes(path).items() if name.startswith(OVERLAY_METADATA)}
    if flags.keys() - SUPPORTED_METADATA:
        raise CopyError(f"The copy has unsupported overlay metadata at {path}.")
    if (stat.S_ISCHR(mode.st_mode) and mode.st_rdev == 0) or "whiteout" in flags:
        if "whiteout" in flags and (not stat.S_ISREG(mode.st_mode) or mode.st_size):
            raise CopyError(f"The overlay deletion marker at {path} is invalid.")
        return "delete"
    if stat.S_ISDIR(mode.st_mode):
        opaque = flags.get("opaque")
        if opaque not in (None, b"x", b"y"):
            raise CopyError(f"The overlay directory marker at {path} is invalid.")
        return "opaque" if opaque == b"y" else "directory"
    if stat.S_ISREG(mode.st_mode) or stat.S_ISLNK(mode.st_mode):
        return "file"
    raise CopyError(f"The copy contains an unsupported file type at {path}.")


def changes(upper: Path, relative: Path = Path()) -> list[tuple[Path, Operation]]:
    source = upper / relative
    operation = operation_of(source)
    if operation not in ("directory", "opaque"):
        return [(relative, operation)]
    children = [entry for child in sorted(source.iterdir()) for entry in changes(upper, relative / child.name)]
    if relative == Path() and operation != "directory":
        raise CopyError("The root of the copy cannot be replaced.")
    return [(relative, operation), *children]


def remove(path: Path) -> None:
    if kind_of(path) == "folder":
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def metadata(source: Path, destination: Path) -> None:
    info = source.lstat()
    os.chown(destination, info.st_uid, info.st_gid, follow_symlinks=False)
    if not stat.S_ISLNK(info.st_mode):
        destination.chmod(stat.S_IMODE(info.st_mode))
    have, want = attributes(destination), visible(attributes(source))
    for name in have.keys() - want.keys():
        os.removexattr(destination, name, follow_symlinks=False)
    for name, value in want.items():
        if have.get(name) != value:
            os.setxattr(destination, name, value, follow_symlinks=False)
    os.utime(destination, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)


def apply(
    source: Path,
    destination: Path,
    operation: Operation,
    staged: Path,
    links: dict[tuple[int, int], Path],
) -> None:
    if operation == "delete":
        remove(destination)
        return
    if operation in ("directory", "opaque"):
        if operation == "opaque" or kind_of(destination) != "folder":
            remove(destination)
            destination.mkdir()
        return
    info = source.lstat()
    link = (info.st_dev, info.st_ino)
    staged.unlink(missing_ok=True)
    if stat.S_ISLNK(info.st_mode):
        staged.symlink_to(os.readlink(source))  # noqa: PTH115
    elif link in links:
        os.link(links[link], staged)
    else:
        shutil.copyfile(source, staged)
        if info.st_nlink > 1:
            links[link] = destination
    metadata(source, staged)
    if kind_of(destination) == "folder":
        remove(destination)
    staged.replace(destination)
    staged.unlink(missing_ok=True)


def describe(path: Path, operation: Operation, links: dict[tuple[int, int], str]) -> list[object]:
    if operation == "delete":
        if kind_of(path) is not None:
            raise CopyError(f"The deleted path {path} is still present.")
        return []
    info = path.lstat()
    values: list[object] = [
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_mtime_ns,
        {name: value.hex() for name, value in visible(attributes(path)).items()},
    ]
    if stat.S_ISREG(info.st_mode):
        with path.open("rb") as stream:
            values.append(hashlib.file_digest(stream, "sha256").hexdigest())
        values.append(links.setdefault((info.st_dev, info.st_ino), str(len(links))))
    elif stat.S_ISLNK(info.st_mode):
        values.append(os.readlink(path))  # noqa: PTH115
    elif operation == "opaque":
        values.append(sorted(child.name for child in path.iterdir()))
    return values


def mark_owner(folder: Path, owner: str) -> None:
    overlay_path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    mark = folder / "owner"
    try:
        with mark.open("x") as stream:
            stream.write(owner)
    except FileExistsError:
        if mark.read_text() != owner:
            raise CopyError("The data set belongs to a different lane.") from None


def remove_data_set(folder: Path, owner: str) -> None:
    overlay_path(folder)
    if kind_of(folder) is None:
        return
    require_owner(folder, owner)
    for path in (folder, folder / "view", folder / "plain"):
        if mount_info(path):
            raise CopyError("The data set still has a mounted filesystem.")
    receipt = folder / "merge.json"
    if kind_of(receipt) is not None and not json.loads(receipt.read_text())["finished"]:
        raise CopyError("The data set still has a merge to finish.")
    remove(folder)


def require_owner(folder: Path, owner: str) -> None:
    overlay_path(folder)
    marker = folder / "owner"
    if kind_of(marker) != "file" or marker.read_text() != owner:
        raise CopyError("The data set belongs to a different lane.")


def parts_of(overlay: Overlay) -> tuple[Overlay, ...]:
    path = overlay.attempt / "parts"
    if kind_of(path) is None:
        return ()
    return tuple(Overlay(overlay.base / part, overlay.attempt / part) for part in checked_parts(path.read_text().split()))


def checked_parts(parts: list[str]) -> list[str]:
    if parts != ["database"] and parts != ["database", "files"]:
        raise CopyError("The copy must contain its database and the product's files when present.")
    return parts


def prepare_native(overlay: Overlay, owner: str, parts: list[str]) -> None:
    with overlay.locked():
        require_owner(overlay.base.parent, owner)
        mark_owner(overlay.attempt, owner)
        if (existing := parts_of(overlay)) and [part.base.name for part in existing] != parts:
            raise CopyError("The prepared copy has different data volumes.")
        for name in checked_parts(parts):
            part = Overlay(overlay.base / name, overlay.attempt / name)
            with part.locked():
                part.prepare_layers()
        (overlay.attempt / "parts").write_text("\n".join(parts))
        run("sync", "-f", str(overlay.attempt))


def copy_state(overlay: Overlay) -> str:
    if kind_of(overlay.attempt / "sealed") is not None:
        parts = parts_of(overlay)
        try:
            receipts = [json.loads(part.receipt.read_text()) for part in parts if kind_of(part.receipt) == "file"]
            if parts and len(receipts) == len(parts) and all(receipt["finished"] for receipt in receipts):
                return "merged"
        except (ValueError, KeyError, TypeError) as error:
            raise CopyError("The data set's merge receipt could not be read.") from error
        return "sealed"
    if kind_of(overlay.attempt / "plain") == "file":
        return "plain"
    return "mounted" if parts_of(overlay) else "absent"


def discard_native(overlay: Overlay) -> None:
    with overlay.locked():
        if kind_of(overlay.attempt / "sealed") is not None:
            raise CopyError("The merge has started and must finish before using the base.")
        for part in parts_of(overlay):
            if kind_of(part.receipt) is not None and json.loads(part.receipt.read_text())["finished"]:
                raise CopyError("The merge has started and must finish before using the base.")
            part.receipt.unlink(missing_ok=True)
            part.discard()
        (overlay.attempt / "parts").unlink(missing_ok=True)


def seal_all(overlay: Overlay, snapshot: str) -> None:
    with overlay.locked():
        parts = parts_of(overlay)
        if not parts or any(
            kind_of(part.receipt) != "file" or json.loads(part.receipt.read_text())["snapshot"] != snapshot for part in parts
        ):
            raise CopyError("The checked overlay volumes do not belong to the same snapshot.")
        pending = overlay.attempt / "seal-pending"
        pending.write_text(snapshot)
        run("sync", "-f", str(overlay.attempt))
        pending.replace(overlay.attempt / "sealed")
        run("sync", "-f", str(overlay.attempt))


def seal_native(overlay: Overlay, name: str, snapshot: str) -> None:
    part = next((each for each in parts_of(overlay) if each.base.name == name), None)
    if part is None:
        raise CopyError("The checked overlay volume is missing.")
    with part.locked():
        part.merge_receipt(snapshot, Path("/release-view"))


def merge_native(overlay: Overlay) -> None:
    with overlay.locked():
        parts = parts_of(overlay)
        seal = overlay.attempt / "sealed"
        if not parts or kind_of(seal) != "file" or not all(kind_of(part.receipt) == "file" for part in parts):
            raise CopyError("The overlay has no complete record of the checked data to merge.")
        snapshot = seal.read_text()
        for part in parts:
            part.merge(snapshot)


def operate_copy(command: str, overlay: Overlay, details: list[str]) -> None:
    match command, details:
        case "native", [owner, *parts]:
            prepare_native(overlay, owner, parts)
        case "materialize", [owner, *parts] if parts in ([], ["files"]):
            require_owner(overlay.base.parent, owner)
            mark_owner(overlay.attempt, owner)
            overlay.materialize(check_files=bool(parts))
        case "discard", []:
            discard_native(overlay)
        case "seal", [name, snapshot]:
            seal_native(overlay, name, snapshot)
        case "seal-all", [snapshot]:
            seal_all(overlay, snapshot)
        case "merge", []:
            merge_native(overlay)
        case "state", []:
            print(copy_state(overlay))  # noqa: T201 state is the guest command's result
        case _:
            raise CopyError("The overlay copy command or its arguments are invalid.")


def restore_attempts(directory: Path, owner: str, generation: str) -> None:
    for entry in sorted(directory.iterdir()):
        if kind_of(entry) != "folder" or not DATA_SET_NAME.fullmatch(entry.name):
            continue
        marker = entry / "restore-generation"
        if kind_of(marker) == "file" and marker.read_text() == generation and (entry / "owner").read_text() == owner:
            print(entry.name)  # noqa: T201 restore attempts are the guest command's result


def prepare_restore(folder: Path, owner: str, generation: str) -> None:
    overlay_path(folder)
    if kind_of(folder) is not None:
        require_owner(folder, owner)
        marker = folder / "restore-generation"
        if kind_of(marker) != "file" or marker.read_text() != generation or kind_of(folder / "plain") is not None:
            raise CopyError("The restore destination already contains data from another operation.")
    else:
        with TemporaryDirectory(prefix=".restore-", dir=folder.parent) as temporary:
            pending = Path(temporary) / "owned"
            mark_owner(pending, owner)
            (pending / "restore-generation").write_text(generation)
            pending.rename(folder)
    incoming = folder / "incoming"
    overlay_path(incoming)
    remove(folder / "shared")
    remove(incoming)
    incoming.mkdir(mode=0o700)


def finish_restore(folder: Path, owner: str, receipt: str, parts: tuple[str, ...]) -> None:
    require_owner(folder, owner)
    incoming = folder / "incoming"
    plain = incoming / "plain"
    if (
        kind_of(plain) != "folder"
        or {path.name for path in plain.iterdir()} != set(parts)
        or any(kind_of(plain / part) != "folder" for part in parts)
        or kind_of(folder / "plain") is not None
    ):
        raise CopyError("The checked archive did not restore the expected database and file directories.")
    plain.rename(folder / "plain")
    (folder / "restore.json").write_text(receipt)
    incoming.rmdir()
    run("sync", "-f", str(folder))


def file_entries(root: Path) -> Iterator[Path]:
    for path in root.iterdir():
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode) or stat.S_ISREG(mode):
            yield path
        elif stat.S_ISDIR(mode):
            yield from file_entries(path)


def file_content(path: Path) -> tuple[str, str]:
    if kind_of(path) == "link":
        return "link", os.readlink(path)  # noqa: PTH115
    with path.open("rb") as stream:
        return "file", hashlib.file_digest(stream, "sha256").hexdigest()


def check_file_contents(destination: Path, expected: Iterable[tuple[str, tuple[str, str]]]) -> None:
    mismatch = "A copied file is missing or has different bytes. Retry the copy."
    try:
        entries = {str(path.relative_to(destination)): path for path in file_entries(destination)}
        for name, content in expected:
            path = entries.pop(name, None)
            if path is None or file_content(path) != content:
                raise CopyError(mismatch)
        if entries:
            raise CopyError(mismatch)
    except OSError:
        reason = "Could not read the files while checking the copy. Retry the copy."
        raise CopyError(reason) from None


def check_file_copy(source: Path, destination: Path) -> None:
    expected = ((str(path.relative_to(source)), file_content(path)) for path in file_entries(source))
    check_file_contents(destination, expected)


def check_restored_files(folder: Path) -> None:
    manifest = folder / "restore-files.json"
    restored: RestoredFiles = json.loads(manifest.read_text())
    for name, saved in restored["placed"].items():
        path = folder / "plain" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        os.link(folder.parent / "shared" / saved, path)
    remove(folder.parent / "shared")
    check_file_contents(folder / "plain", ((name, (kind, value)) for name, (kind, value) in restored["files"].items()))
    manifest.unlink()


def stored_name(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, lambda: hashlib.sha1(usedforsecurity=False)).hexdigest()


def share_folder(saved: Path, target: Path) -> list[tuple[str, Path]]:
    target.mkdir(parents=True)
    run("cp", "-a", "--reflink=auto", "--", f"{saved}/.", str(target))
    shared: list[tuple[str, Path]] = []
    for path in list(target.iterdir()):
        if kind_of(path) == "file" and STORED_FILE.fullmatch(path.name) and stored_name(path) == path.name:
            info = path.lstat()
            shared.append((f"{info.st_uid}:{info.st_gid}:{stat.S_IMODE(info.st_mode):o}", path))
        else:
            remove(path)
    return shared


# Odoo names a stored file by its contents, so a saved one that still matches its name need not be written again.
def share_saved_files(source: Path, folder: Path, owner: str) -> dict[str, list[str]]:
    require_owner(source, owner)
    require_owner(folder, owner)
    saved, staged = source / "preview" / "plain", folder / "shared"
    folders = sorted((saved / "files" / "filestore").glob("*/[0-9a-f][0-9a-f]"))
    shared: dict[str, list[str]] = {}
    with ThreadPoolExecutor(SHARING_AT_ONCE) as copies:
        for found in copies.map(share_folder, folders, [staged / each.relative_to(saved) for each in folders]):
            for access, path in found:
                shared.setdefault(access, []).append(str(path.relative_to(staged)))
    return shared


def save_preview(folder: Path, owner: str, receipt: str) -> None:
    require_owner(folder, owner)
    target = folder / "preview"
    if kind_of(target) is not None:
        previous = json.loads((target / "receipt.json").read_text())
        if previous["facts"] != json.loads(receipt)["facts"]:
            raise CopyError("The checked preview source already belongs to another build.")
        return
    pending = folder / "preview-pending"
    remove(pending)
    pending.mkdir(mode=0o700)
    run("cp", "-a", "--reflink=auto", "--", str(folder / "plain"), str(pending / "plain"))
    if json.loads(receipt)["facts"]["files"]:
        check_file_copy(folder / "plain", pending / "plain")
    (pending / "receipt.json").write_text(receipt)
    run("sync", "-f", str(pending))
    pending.rename(target)
    run("sync", "-f", str(folder))


def preview_origin_file(folder: Path, testing: str) -> Path:
    return folder / f"source-restore-{testing}.json"


def carry_preview_origin(source: Path, folder: Path) -> None:
    try:
        origin = restore_marker(source / "restore.json")
        if origin:
            with TemporaryDirectory(prefix=".preview-origin-", dir=folder) as directory:
                receipt = Path(directory) / "restore.json"
                receipt.write_text(origin)
                receipt.replace(preview_origin_file(folder, source.name))
    except OSError, UnicodeError:
        return


def restore_preview(source: Path, folder: Path, owner: str, receipt: str) -> None:
    require_owner(folder, owner)
    require_owner(source, f"{owner.partition('/')[0]}/testing")
    saved = source / "preview"
    overlay_path(saved)
    if (saved / "receipt.json").read_text() != receipt:
        raise CopyError("The checked preview source changed before its copy was made.")
    run("cp", "-a", "--reflink=auto", "--", str(saved / "plain"), str(folder / "incoming" / "plain"))
    if json.loads(receipt)["facts"]["files"]:
        check_file_copy(saved / "plain", folder / "incoming" / "plain")
    carry_preview_origin(source, folder)


def start_adoption(folder: Path, owner: str, generation: str, receipt: str) -> str:
    overlay_path(folder)
    if kind_of(folder / "plain") is not None:
        require_owner(folder, owner)
        if restore_marker(folder / "adoption-origin") != receipt:
            raise CopyError("The loaded pair belongs to another adoption.")
        return "ready"
    if kind_of(folder) is not None:
        require_owner(folder, owner)
        if restore_marker(folder / "restore-generation") != generation:
            raise CopyError("The load folder belongs to another adoption.")
    return "pending"


def finish_adoption(folder: Path, owner: str, receipt: str, parts: set[str]) -> None:
    require_owner(folder, owner)
    plain = folder / "incoming" / "plain"
    if (
        kind_of(folder / "plain") is not None
        or kind_of(plain) != "folder"
        or {entry.name for entry in plain.iterdir()} != parts
        or any(kind_of(part) != "folder" for part in plain.iterdir())
    ):
        raise CopyError("The isolated loader did not leave the expected database and file directories.")
    (folder / "adoption-origin").write_text(receipt)
    run("sync", "-f", str(folder))
    plain.rename(folder / "plain")
    run("sync", "-f", str(folder))


FOLDER_COMMANDS: Final = frozenset({"prepare", "owner", "remove", "keep", "kept"})
ADOPTION_COMMANDS: Final = frozenset(
    {"adoption-profile", "adoption-receipt", "adoption-begin", "adoption-reset", "adoption-finish", "adoption-stage"}
)
RESTORE_COMMANDS: Final = frozenset(
    {
        "restored",
        "preview-source",
        "save-preview",
        "restore-attempts",
        "restore-prepare",
        "restore-finish",
        "restore-preview",
        "restore-share",
        "check-restored-files",
    }
)


@dataclass(frozen=True)
class FolderRead:
    owner: str
    state: str | None
    receipt: str
    error: str | None = None
    source_receipt: str = ""


def folder_owner(folder: Path) -> str:
    mark = folder / "owner"
    return mark.read_text() if kind_of(mark) == "file" and kind_of(folder / "plain") == "folder" else ""


def restore_marker(marker: Path) -> str:
    return marker.read_text() if kind_of(marker) == "file" else ""


def uses_restore_receipt(source: str) -> bool:
    return source.startswith(("refresh-", "preview-"))


def preview_source_receipt(directory: Path, source: str, receipt: str) -> str:
    if not source.startswith("preview-") or not receipt:
        return ""
    try:
        saved = json.loads(receipt)
        facts = saved["facts"]
        testing = facts["data_set"]
        if facts["lane"] != "testing" or not testing.startswith("refresh-") or not DATA_SET_NAME.fullmatch(testing):
            return ""
        if origin := restore_marker(preview_origin_file(directory / source, testing)):
            return origin
        folder = directory / testing
        if kind_of(folder) != "folder" or folder_owner(folder).strip() != f"{facts['product']}/testing":
            return ""
        return restore_marker(folder / "restore.json")
    except AttributeError, KeyError, OSError, TypeError, ValueError:
        return ""


def read_folder(directory: Path, source: str, destination: str | None) -> FolderRead:
    if not DATA_SET_NAME.fullmatch(source) or (destination is not None and not DATA_SET_NAME.fullmatch(destination)):
        raise CopyError("The overlay needs valid data set names.")
    folder = directory / source
    receipt = restore_marker(folder / "restore.json") if uses_restore_receipt(source) else ""
    origin = preview_source_receipt(directory, source, receipt)
    if destination is None:
        return FolderRead(folder_owner(folder).strip(), None, receipt, source_receipt=origin)
    if source == destination:
        raise CopyError("The overlay cannot copy a data set onto itself.")
    return FolderRead("", copy_state(Overlay(folder / "plain", directory / destination)), receipt, source_receipt=origin)


def read_inventory_folder(directory: Path, source: str, destination: str | None) -> FolderRead:
    try:
        return read_folder(directory, source, destination)
    except (CopyError, OSError, UnicodeError) as error:
        return FolderRead("", None, "", str(error))


def operate_adoption(command: str, folder: Path, details: list[str]) -> None:
    match command, details:
        case "adoption-profile" | "adoption-receipt", []:
            overlay_path(folder)
            name = "source.json" if command == "adoption-profile" else "checked.json"
            print(restore_marker(folder / name))  # noqa: T201
        case "adoption-begin", [owner, generation, receipt]:
            print(start_adoption(folder, owner, generation, receipt))  # noqa: T201
        case "adoption-reset", [owner, generation]:
            prepare_restore(folder, owner, generation)
            (folder / "incoming" / "plain" / "database").mkdir(parents=True)
        case "adoption-finish", [owner, receipt, parts] if parts in ("database", "files"):
            finish_adoption(folder, owner, receipt, {"database", parts})
        case "adoption-stage", [receipt]:
            overlay_path(folder)
            marker = folder / "checked.tmp"
            marker.write_text(receipt)
            run("sync", "-f", str(marker))
            marker.rename(folder / "checked.json")
            run("sync", "-f", str(folder))
        case _:
            raise CopyError("The adoption storage command or its arguments are invalid.")


def operate_folder(command: str, directory: Path, source: str, destination: str, details: list[str]) -> None:
    folder = directory / source
    match command, details:
        case "prepare", [owner] if destination in ("database", "files"):
            mark_owner(folder, owner)
            (folder / "plain" / destination).mkdir(parents=True, exist_ok=True)
        case "owner", []:
            print(folder_owner(folder))  # noqa: T201 owner is the guest command's result
        case "remove", [owner]:
            remove_data_set(directory / source, owner)
        case "keep", [owner]:
            require_owner(folder, owner)
            (folder / "keep").touch()
        case "kept", []:
            print("no" if kind_of(directory / source / "keep") is None else "yes")  # noqa: T201 guest state
        case _:
            raise CopyError("The data set command or its arguments are invalid.")


def operate_restore(command: str, directory: Path, source: str, destination: str, details: list[str]) -> None:
    folder = directory / source
    match command, details:
        case "restored" | "preview-source", []:
            marker = folder / ("restore.json" if command == "restored" else "preview/receipt.json")
            print(restore_marker(marker))  # noqa: T201 the guest command's result
        case "restore-attempts", [owner, generation]:
            restore_attempts(directory, owner, generation)
        case "restore-prepare", [owner, generation]:
            prepare_restore(folder, owner, generation)
        case "check-restored-files", []:
            check_restored_files(folder / "incoming")
        case "restore-finish", [owner, receipt, parts] if parts in ("database", "files"):
            finish_restore(folder, owner, receipt, ("database", "files") if parts == "files" else ("database",))
        case "save-preview", [owner, receipt]:
            save_preview(folder, owner, receipt)
        case "restore-preview", [owner, receipt]:
            restore_preview(folder, directory / destination, owner, receipt)
        case "restore-share", [owner]:
            print(json.dumps(share_saved_files(folder, directory / destination, owner)))  # noqa: T201 the guest command's result
        case _:
            raise CopyError("The data set command or its arguments are invalid.")


def main(arguments: list[str]) -> None:
    command, root, source, destination, *details = arguments
    if not all(DATA_SET_NAME.fullmatch(name) for name in (source, destination)):
        raise CopyError("The overlay needs valid data set names.")
    directory = Path(root)
    if command == "inventory" and len(details) == 1:
        locations: list[tuple[str, str | None]] = json.loads(details[0])
        print(json.dumps([asdict(read_inventory_folder(directory, base, copy)) for base, copy in locations]))  # noqa: T201
        return
    if command == "room" and not details:
        disk = shutil.disk_usage(directory)
        print(disk.free, disk.total)  # noqa: T201
        return
    if command in ADOPTION_COMMANDS:
        operate_adoption(command, directory / source, details)
        return
    if command in FOLDER_COMMANDS:
        operate_folder(command, directory, source, destination, details)
        return
    if command in RESTORE_COMMANDS:
        operate_restore(command, directory, source, destination, details)
        return
    if command == "filesystem" and not details:
        filesystem = subprocess.run(  # noqa: S603 fixed command below
            ("/usr/bin/findmnt", "--target", root, "--noheadings", "--output", "SOURCE"),
            capture_output=True,
            text=True,
            check=False,
        )
        if filesystem.returncode or not filesystem.stdout.strip():
            raise CopyError("The mounted data filesystem could not be identified.")
        print(filesystem.stdout.strip())  # noqa: T201 guest storage source
        return
    if source == destination:
        raise CopyError("The overlay cannot copy a data set onto itself.")
    operate_copy(command, Overlay(directory / source / "plain", directory / destination), details)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (CopyError, OSError, ValueError) as failure:
        raise SystemExit(str(failure)) from failure
