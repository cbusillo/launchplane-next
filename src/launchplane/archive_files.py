import hashlib
import io
import tarfile
from collections.abc import Buffer, Iterable, Iterator
from pathlib import PurePosixPath
from typing import BinaryIO, Final

from launchplane.docker_answers import ContainerHostRefused
from launchplane.guest_backup import GuestArchiveDamaged

BLOCK_SIZE: Final = 256 * 1024
DATA_SET: Final = PurePosixPath("plain")


def read_tar(reader: BinaryIO) -> tarfile.TarFile:
    # noinspection PyArgumentList
    return tarfile.open(  # pyright: ignore[reportCallIssue, reportUnknownVariableType]
        fileobj=reader, mode="r|", bufsize=BLOCK_SIZE, stream=True
    )


class ArchiveFiles(io.RawIOBase):
    def __init__(self, chunks: Iterable[bytes]) -> None:
        self.chunks = iter(chunks)
        self.unread = b""
        self.pending: list[bytes] = []
        self.contents: dict[str, tuple[str, str]] = {}

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer) -> int:
        if not self.unread:
            self.unread = next(self.chunks, b"")
            if self.unread:
                self.pending.append(self.unread)
        view = memoryview(buffer).cast("B")
        size = min(len(view), len(self.unread))
        view[:size], self.unread = self.unread[:size], self.unread[size:]
        return size

    def forward(self) -> Iterator[bytes]:
        pending, self.pending = self.pending, []
        yield from pending

    def stream(self) -> Iterator[bytes]:
        try:
            with io.BufferedReader(self, buffer_size=BLOCK_SIZE) as reader, read_tar(reader) as archive:
                for member in archive:
                    yield from self.forward()
                    yield from self.read_member(archive, member)
        except tarfile.TarError as error:
            reason = "The backed-up data set has an unreadable tar entry."
            raise GuestArchiveDamaged(reason) from error
        yield from self.forward()
        yield from self.chunks

    def read_member(self, archive: tarfile.TarFile, member: tarfile.TarInfo) -> Iterator[bytes]:
        path = PurePosixPath(member.name)
        in_data_set = path.is_relative_to(DATA_SET) and path != DATA_SET
        name = str(path.relative_to(DATA_SET)) if in_data_set else ""
        if member.isfile():
            content = archive.extractfile(member)
            if content is None:
                reason = "The source archive did not provide a file's contents."
                raise GuestArchiveDamaged(reason)
            digest = hashlib.sha256()
            with content:
                while block := content.read(BLOCK_SIZE):
                    if in_data_set:
                        digest.update(block)
                    yield from self.forward()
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
            self.contents[name] = linked
