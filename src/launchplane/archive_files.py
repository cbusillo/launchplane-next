import hashlib
import io
import stat
import sys
import tarfile
from collections.abc import Buffer, Iterable, Iterator, Mapping
from pathlib import PurePosixPath
from typing import BinaryIO, Final

from launchplane.docker_answers import ContainerHostRefused
from launchplane.guest_backup import GuestArchiveDamaged

BLOCK_SIZE: Final = 256 * 1024
DATA_SET: Final = PurePosixPath("plain")
# A shared file is held in memory until its bytes are known to match. A larger one is written again instead.
LARGEST_SHARED: Final = 64 * 1024**2


def read_tar(reader: BinaryIO) -> tarfile.TarFile:
    # noinspection PyArgumentList
    return tarfile.open(  # pyright: ignore[reportCallIssue, reportUnknownVariableType]
        fileobj=reader, mode="r|", bufsize=BLOCK_SIZE, stream=True
    )


class ArchiveFiles(io.RawIOBase):
    def __init__(self, chunks: Iterable[bytes], shared: Mapping[str, str] | None = None) -> None:
        self.chunks = iter(chunks)
        self.unread = b""
        self.pending = bytearray()
        self.position = 0
        self.skipped_to = 0
        self.shared = shared or {}
        self.contents: dict[str, tuple[str, str]] = {}
        self.placed: dict[str, str] = {}

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer) -> int:
        if not self.unread:
            self.unread = next(self.chunks, b"")
            self.pending += self.unread
        view = memoryview(buffer).cast("B")
        size = min(len(view), len(self.unread))
        view[:size], self.unread = self.unread[:size], self.unread[size:]
        return size

    def drop(self, end: int) -> None:
        del self.pending[: end - self.position]
        self.position = end

    def forward(self, end: int) -> Iterator[bytes]:
        if self.skipped_to > self.position:
            self.drop(self.skipped_to)
        end = min(end, self.position + len(self.pending))
        if end > self.position:
            yield bytes(self.pending[: end - self.position])
            self.drop(end)

    def stream(self) -> Iterator[bytes]:
        try:
            with io.BufferedReader(self, buffer_size=BLOCK_SIZE) as reader, read_tar(reader) as archive:
                for member in archive:
                    yield from self.forward(member.offset)
                    yield from self.read_member(archive, member)
        except tarfile.TarError as error:
            reason = "The backed-up data set has an unreadable tar entry."
            raise GuestArchiveDamaged(reason) from error
        yield from self.forward(sys.maxsize)
        yield from self.chunks

    def is_shared(self, name: str, member: tarfile.TarInfo) -> bool:
        access = f"{member.uid}:{member.gid}:{stat.S_IMODE(member.mode):o}"
        return member.size <= LARGEST_SHARED and self.shared.get(name) == access

    def read_member(self, archive: tarfile.TarFile, member: tarfile.TarInfo) -> Iterator[bytes]:
        path = PurePosixPath(member.name)
        in_data_set = path.is_relative_to(DATA_SET) and path != DATA_SET
        name = str(path.relative_to(DATA_SET)) if in_data_set else None
        if member.isfile():
            yield from self.read_file(archive, member, name)
        elif name is not None and member.issym():
            self.contents[name] = ("link", member.linkname)
        elif name is not None and member.islnk():
            self.read_hard_link(name, PurePosixPath(member.linkname), archive.offset)

    def read_file(self, archive: tarfile.TarFile, member: tarfile.TarInfo, name: str | None) -> Iterator[bytes]:
        content = archive.extractfile(member)
        if content is None:
            reason = "The source archive did not provide a file's contents."
            raise GuestArchiveDamaged(reason)
        with content:
            if name is not None and self.is_shared(name, member):
                self.compare_shared(name, content.read(), archive.offset)
                return
            digest = hashlib.sha256()
            while block := content.read(BLOCK_SIZE):
                if name is not None:
                    digest.update(block)
                yield from self.forward(archive.offset)
        if name is not None:
            self.contents[name] = ("file", digest.hexdigest())

    def compare_shared(self, name: str, content: bytes, end: int) -> None:
        self.contents[name] = ("file", hashlib.sha256(content).hexdigest())
        if hashlib.sha1(content, usedforsecurity=False).hexdigest() == PurePosixPath(name).name:
            self.placed[name] = name
            self.skipped_to = end

    def read_hard_link(self, name: str, path: PurePosixPath, end: int) -> None:
        target = str(path.relative_to(DATA_SET)) if path.is_relative_to(DATA_SET) else ""
        linked = self.contents.get(target)
        if linked is None:
            reason = "The copy could not check a hard link to a file outside the restored data set or missing from the archive."
            raise ContainerHostRefused(reason)
        self.contents[name] = linked
        if saved := self.placed.get(target):
            self.placed[name] = saved
            self.skipped_to = end
