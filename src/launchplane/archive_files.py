import hashlib
import io
import stat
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


def end_of(member: tarfile.TarInfo) -> int:
    return member.offset_data + -(-member.size // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE


class ArchiveFiles(io.RawIOBase):
    def __init__(self, chunks: Iterable[bytes], shared: Mapping[str, str] | None = None) -> None:
        self.chunks = iter(chunks)
        self.unread = b""
        self.pending = bytearray()
        self.position = 0
        self.skipped_to = 0
        self.shared = shared or {}
        self.contents: dict[str, tuple[str, str]] = {}

    @property
    def unused(self) -> list[str]:
        return [name for name in self.shared if name not in self.contents]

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

    def take(self, end: int) -> bytes:
        size = end - self.position
        taken = bytes(self.pending[:size])
        del self.pending[:size]
        self.position = end
        return taken

    def forward(self, end: int) -> Iterator[bytes]:
        if self.skipped_to > self.position:
            self.take(self.skipped_to)
        if end > self.position:
            yield self.take(end)

    def stream(self) -> Iterator[bytes]:
        try:
            with io.BufferedReader(self, buffer_size=BLOCK_SIZE) as reader, read_tar(reader) as archive:
                for member in archive:
                    yield from self.forward(member.offset)
                    yield from self.read_member(archive, member)
        except tarfile.TarError as error:
            reason = "The backed-up data set has an unreadable tar entry."
            raise GuestArchiveDamaged(reason) from error
        yield from self.forward(self.position + len(self.pending))
        yield from self.chunks

    def is_shared(self, name: str, member: tarfile.TarInfo) -> bool:
        access = f"{member.uid}:{member.gid}:{stat.S_IMODE(member.mode):o}"
        return member.size <= LARGEST_SHARED and self.shared.get(name) == access

    def compare_shared(self, name: str, member: tarfile.TarInfo, content: bytes) -> None:
        same = hashlib.sha1(content, usedforsecurity=False).hexdigest() == PurePosixPath(name).name
        self.contents[name] = ("shared" if same else "file", hashlib.sha256(content).hexdigest())
        if same:
            self.skipped_to = end_of(member)

    def read_member(self, archive: tarfile.TarFile, member: tarfile.TarInfo) -> Iterator[bytes]:
        path = PurePosixPath(member.name)
        in_data_set = path.is_relative_to(DATA_SET) and path != DATA_SET
        name = str(path.relative_to(DATA_SET)) if in_data_set else ""
        if member.isfile():
            content = archive.extractfile(member)
            if content is None:
                reason = "The source archive did not provide a file's contents."
                raise GuestArchiveDamaged(reason)
            with content:
                if self.is_shared(name, member):
                    self.compare_shared(name, member, content.read())
                    return
                digest, read = hashlib.sha256(), member.offset_data
                while block := content.read(BLOCK_SIZE):
                    digest.update(block)
                    read += len(block)
                    yield from self.forward(read)
            if in_data_set:
                self.contents[name] = ("file", digest.hexdigest())
        elif in_data_set and member.issym():
            self.contents[name] = ("link", member.linkname)
        elif in_data_set and member.islnk():
            target = PurePosixPath(member.linkname)
            linked = self.contents.get(str(target.relative_to(DATA_SET))) if target.is_relative_to(DATA_SET) else None
            if linked is None:
                reason = "The copy could not check a hard link to a file outside the restored data set or missing from the archive."
                raise ContainerHostRefused(reason)
            self.contents[name] = ("file" if linked[0] == "shared" else linked[0], linked[1])
