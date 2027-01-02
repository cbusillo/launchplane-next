"""Pictures that Claude sends its user, and those the user pastes in the terminal.

Each file is first named in the conversation, as an event like every other line. A picture's content follows by
itself, once Launchplane has confirmed that event. So a picture that can't be sent holds nothing up, and the chat
says that it's missing.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import logging
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit, urlunsplit

import aiohttp

Json = dict[str, Any]
logger = logging.getLogger(__name__)

SEND_TOOL = "SendUserFile"
FEATURE = "pictures"
LARGEST = 10 * 1024 * 1024
# What waits for its turn stays in memory. A picture beyond this is named, and the chat says that it's missing.
MOST_WAITING = 50 * 1024 * 1024
# An update of Launchplane takes a few minutes. It takes a picture up to ten minutes after its line.
TRIES = (0, 2, 10, 30, 60, 120)
UPLOAD_SECONDS = 60
PASTED = "[Image #"
NOT_IN_A_NAME = re.compile(r"[^A-Za-z0-9_-]")


class SentFile(NamedTuple):
    file_name: str
    # Empty for a file that is no picture, is too large or can't be read.
    content: bytes


class Upload(NamedTuple):
    session_id: str
    name: str
    content: bytes


def is_a_picture(content: bytes) -> bool:
    signatures = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")
    return content.startswith(signatures) or (content[:4] == b"RIFF" and content[8:12] == b"WEBP")


def files_sent(tool_input: Json | None, attached: object) -> tuple[list[tuple[str, str]], str]:
    """Each file of a finished call with its checksum, and the caption. An older Claude Code reports no checksum."""
    given = tool_input or {}
    caption = given.get("caption")
    files = given.get("files")
    found = [(each, "") for each in files if isinstance(each, str) and each] if isinstance(files, list) else []
    if isinstance(attached, list):
        found = [
            (str(each["path"]), str(each.get("content_sha256") or ""))
            for each in attached
            if isinstance(each, dict) and each.get("path")
        ]
    return found, caption if isinstance(caption, str) else ""


def read_sent(files: list[tuple[str, str]], cwd: str, room: int) -> list[SentFile]:
    """Reads what still fits into the memory for pictures. A file that has changed since it was sent isn't read."""
    sent = []
    for file, checksum in files:
        content = read_picture(Path(cwd, file), min(room, LARGEST))
        if checksum and content and hashlib.sha256(content).hexdigest() != checksum:
            content = b""
        room -= len(content)
        sent.append(SentFile(Path(file).name, content))
    return sent


def read_picture(path: Path, most: int) -> bytes:
    try:
        if not path.is_file():
            return b""
        with path.open("rb") as file:
            content = file.read(most + 1)
    except (OSError, ValueError):
        return b""
    return content if len(content) <= most and is_a_picture(content) else b""


def pictures_in(content: object, numbers: object) -> list[SentFile]:
    """The pictures of a prompt as Claude Code records it; empty bytes for one that can't be sent."""
    found: list[SentFile] = []
    named = numbers if isinstance(numbers, list) else []
    for part in content if isinstance(content, list) else []:
        source = part.get("source") if isinstance(part, dict) and part.get("type") == "image" else None
        if isinstance(source, dict):
            data = str(source.get("data") or "")
            picture = b""
            if len(data) <= LARGEST * 4 // 3 + 4:
                with contextlib.suppress(binascii.Error, ValueError):
                    picture = base64.b64decode(data, validate=True)
            number = named[len(found)] if len(found) < len(named) else len(found) + 1
            found.append(SentFile(f"Image #{number}", picture if is_a_picture(picture) else b""))
    return found


def name_of(source: str, number: int) -> str:
    return f"{NOT_IN_A_NAME.sub('_', source)[:100]}-{number}"


def address_of(server_url: str, upload: Upload) -> str:
    parts = urlsplit(server_url)
    path = f"/session-pictures/{upload.session_id}/{upload.name}"
    return urlunsplit(("https" if parts.scheme == "wss" else "http", parts.netloc, path, "", ""))


class Uploads:
    """Hands over one picture after another, each once its event is confirmed."""

    def __init__(self, server_url: str, token: str) -> None:
        self.server_url = server_url
        self.headers = {"Authorization": f"Bearer {token}"}
        self.unconfirmed: OrderedDict[int, Upload] = OrderedDict()
        self.ready: asyncio.Queue[Upload] = asyncio.Queue()
        self.waiting = 0
        self.task: asyncio.Task[None] | None = None

    @property
    def room(self) -> int:
        return MOST_WAITING - self.waiting

    def add(self, event_seq: int, upload: Upload) -> None:
        self.waiting += len(upload.content)
        self.unconfirmed[event_seq] = upload

    def confirm(self, event_seq: int) -> None:
        for number in [number for number in self.unconfirmed if number <= event_seq]:
            self.ready.put_nowait(self.unconfirmed.pop(number))

    def drop(self, *event_seqs: int) -> None:
        """Lines that never reach Launchplane need no picture."""
        for number in event_seqs:
            if (upload := self.unconfirmed.pop(number, None)) is not None:
                self.waiting -= len(upload.content)

    def start(self, http: aiohttp.ClientSession) -> None:
        if self.task is None:
            self.task = asyncio.create_task(self.run(http), name="chat-pictures")

    async def run(self, http: aiohttp.ClientSession) -> None:
        while True:
            upload = await self.ready.get()
            try:
                await self.hand_over(http, upload)
            finally:
                self.waiting -= len(upload.content)
                self.ready.task_done()

    async def hand_over(self, http: aiohttp.ClientSession, upload: Upload) -> None:
        said = ""
        for wait in TRIES:
            await asyncio.sleep(wait)
            try:
                # Without redirects, the key goes nowhere but to Launchplane.
                async with http.post(
                    address_of(self.server_url, upload),
                    data=upload.content,
                    headers=self.headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=UPLOAD_SECONDS),
                ) as answer:
                    if answer.status == 200:
                        return
                    said = f"HTTP {answer.status}"
                    if answer.status < 500 and answer.status != 429:
                        break
            except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                said = type(exc).__name__
        logger.warning("Launchplane didn't take the picture %s: %s", upload.name, said)

    async def finish(self, seconds: float) -> None:
        """What is on its way gets a moment; once the session has ended, Launchplane takes nothing more."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                while self.waiting:
                    await asyncio.sleep(0.02)

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
