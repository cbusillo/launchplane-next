import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

OVERLAY_METADATA = ("user.overlay.", "trusted.overlay.")
SUPPORTED_METADATA = {"opaque", "origin", "whiteout", "impure", "uuid"}
type Operation = Literal["delete", "file", "directory", "opaque"]


class MergeReceipt(TypedDict):
    snapshot: str
    expected: str
    finished: bool


class CopyError(RuntimeError):
    pass


def run(*arguments: str) -> None:
    result = subprocess.run(arguments, capture_output=True, text=True, check=False)  # noqa: S603 fixed commands below
    if result.returncode:
        raise CopyError(f"{arguments[0]} failed while preparing or folding the copy: {result.stderr.strip()}")


def overlay_path(path: Path) -> str:
    name = str(path)
    if not path.is_absolute() or path != path.resolve() or any(character in name for character in ",:\\\n"):
        raise CopyError(f"The overlay requires a canonical mount path: {path}")
    return name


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

    @contextmanager
    def locked(self) -> Generator[None]:
        if self.base.is_relative_to(self.attempt) or self.attempt.is_relative_to(self.base):
            raise CopyError("The candidate and its base must be in separate directories.")
        for path in (self.base, self.attempt):
            overlay_path(path)
        self.attempt.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.attempt / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def mount(self) -> None:
        with self.locked():
            self.mount_candidate()

    def mount_candidate(self) -> None:
        work = self.attempt / "work"
        for path in (self.upper, work, self.view):
            overlay_path(path)
        if not self.base.is_dir() or self.receipt.exists():
            raise CopyError("The base is missing or this copy has already begun merging.")
        if self.view.is_mount():
            raise CopyError("A filesystem is already mounted at the copy's mount path.")
        if self.base.stat().st_dev != self.attempt.stat().st_dev:
            raise CopyError("The copy and base must share the filesystem used to merge them.")
        is_new = not self.upper.exists()
        for path in (self.upper, work, self.view):
            path.mkdir(parents=True, exist_ok=True)
        if is_new:
            metadata(self.base, self.upper)
        options = f"lowerdir={self.base},upperdir={self.upper},workdir={work},userxattr,index=off,redirect_dir=nofollow,metacopy=off"
        run("mount", "-t", "overlay", "overlay", "-o", options, str(self.view))

    def merge(self, verified_snapshot: str) -> None:
        with self.locked():
            self.merge_candidate(verified_snapshot)

    def merge_candidate(self, verified_snapshot: str) -> None:
        receipt = self.merge_receipt(verified_snapshot)
        if receipt["finished"]:
            return
        if self.view.is_mount():
            run("umount", str(self.view))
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

    def merge_receipt(self, snapshot: str) -> MergeReceipt:
        if not snapshot:
            raise CopyError("A checked LXC snapshot is required before merging the copy.")
        if self.receipt.exists():
            saved: MergeReceipt = json.loads(self.receipt.read_text())
            if saved["snapshot"] != snapshot:
                raise CopyError("The merge belongs to another snapshot.")
            return saved
        if not self.view.is_mount():
            raise CopyError("The candidate must be mounted before recording the data to merge.")
        receipt: MergeReceipt = {"snapshot": snapshot, "expected": self.digest(self.view), "finished": False}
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
    if not path.is_symlink() and path.is_dir():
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
        if operation == "opaque" or destination.is_symlink() or not destination.is_dir():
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
    if not destination.is_symlink() and destination.is_dir():
        remove(destination)
    staged.replace(destination)
    staged.unlink(missing_ok=True)


def describe(path: Path, operation: Operation, links: dict[tuple[int, int], str]) -> list[object]:
    if operation == "delete":
        if path.exists() or path.is_symlink():
            raise CopyError(f"The deleted path {path} is still present.")
        return []
    info = path.lstat()
    values: list[object] = [info.st_mode, info.st_uid, info.st_gid, info.st_mtime_ns]
    values.append({name: value.hex() for name, value in visible(attributes(path)).items()})
    if stat.S_ISREG(info.st_mode):
        with path.open("rb") as stream:
            values.append(hashlib.file_digest(stream, "sha256").hexdigest())
        values.append(links.setdefault((info.st_dev, info.st_ino), str(len(links))))
    elif stat.S_ISLNK(info.st_mode):
        values.append(os.readlink(path))  # noqa: PTH115
    elif operation == "opaque":
        values.append(sorted(child.name for child in path.iterdir()))
    return values
