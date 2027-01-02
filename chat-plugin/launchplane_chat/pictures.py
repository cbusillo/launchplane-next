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
TRIES = (0, 2, 10)
UPLOAD_SECONDS = 60
PASTED = re.compile(r"\[(Image #[0-9]+)\]")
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


def files_sent(tool_input: Json | None) -> tuple[list[str], str]:
    files = (tool_input or {}).get("files")
    caption = (tool_input or {}).get("caption")
    named = [file for file in files if isinstance(file, str) and file] if isinstance(files, list) else []
    return named, caption if isinstance(caption, str) else ""


def read_sent(files: list[str], cwd: str) -> list[SentFile]:
    return [SentFile(Path(file).name, read_picture(Path(cwd, Path(file).expanduser()))) for file in files]


def read_picture(path: Path) -> bytes:
    try:
        if not path.is_file():
            return b""
        with path.open("rb") as file:
            content = file.read(LARGEST + 1)
    except OSError:
        return b""
    return content if len(content) <= LARGEST and is_a_picture(content) else b""


def pictures_in(content: object) -> list[bytes]:
    """The pictures of a prompt as Claude Code records it; empty bytes for one that can't be sent."""
    found = []
    for part in content if isinstance(content, list) else []:
        source = part.get("source") if isinstance(part, dict) and part.get("type") == "image" else None
        if isinstance(source, dict):
            try:
                picture = base64.b64decode(str(source.get("data") or ""), validate=True)
            except (binascii.Error, ValueError):
                picture = b""
            found.append(picture if len(picture) <= LARGEST and is_a_picture(picture) else b"")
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

    def add(self, event_seq: int, upload: Upload) -> None:
        if self.waiting + len(upload.content) > MOST_WAITING:
            logger.warning("Too many pictures wait for Launchplane; %s stays in the terminal", upload.name)
            return
        self.waiting += len(upload.content)
        self.unconfirmed[event_seq] = upload

    def confirm(self, event_seq: int) -> None:
        for number in [number for number in self.unconfirmed if number <= event_seq]:
            self.ready.put_nowait(self.unconfirmed.pop(number))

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
        """What is confirmed gets a moment; once the session has ended, Launchplane takes nothing more."""
        if self.task is not None and not self.task.done():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.ready.join(), seconds)

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
