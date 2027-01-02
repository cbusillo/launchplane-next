"""Session titles Claude Code keeps in its transcript.

Claude Code appends `{"type":"ai-title","aiTitle":...}` records as it names a
session itself (the name the /resume picker shows), and
`{"type":"custom-title","customTitle":...}` when the user names it with `-n` or
`/rename`. Hooks give the transcript's path. Only a bounded tail of a regular
file is read, off the event loop and within a time bound, and the result is
cached until the file changes. Reads run on this reader's own single worker,
never the event loop's shared executor, and at most one is in flight: a read
stalled on slow storage ties up only that worker, and meanwhile the last titles
read are used.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO, NamedTuple

from launchplane_chat.pictures import SentFile, pictures_in

TAIL_BYTES = 256 * 1024
# Hook output, such as a failing test report, can be large; read whole records around a stop.
STOP_READ_LIMIT = 16 * 1024 * 1024
# A prompt with pasted pictures is one line of their whole size.
LONGEST_RECORD = 32 * 1024 * 1024
READ_TIMEOUT_SECONDS = 1.0


HUMAN = "human"
UNKNOWN = "unknown"
# Another session, and a job in the background.
NOBODY = frozenset({"peer", "task-notification"})
QUEUED_BEFORE_ITS_HOOK_SECONDS = 2.0


class Queued(NamedTuple):
    """A prompt taken in mid-turn, which is recorded with its text and time but without its ID."""

    prompt: str
    by_human: bool
    by_nobody: bool
    at: float


def is_the_same(row: Queued, prompt: str, arrived: float) -> bool:
    return row.prompt == prompt and row.at >= arrived - QUEUED_BEFORE_ITS_HOOK_SECONDS


def queued_prompt(attached: object) -> Queued | None:
    if not isinstance(attached, dict) or attached.get("type") != "queued_command":
        return None
    prompt, at = words_of(attached.get("prompt")), attached.get("timestamp")
    if not isinstance(prompt, str) or not isinstance(at, str):
        return None
    try:
        return Queued(prompt, is_by_human(attached), is_by_nobody(attached), datetime.fromisoformat(at).timestamp())
    except ValueError:
        return None


def words_of(prompt: object) -> object:
    """The text of a prompt, which is a list of parts once a picture was pasted into it."""
    if not isinstance(prompt, list):
        return prompt
    return "".join(str(part.get("text") or "") for part in prompt if isinstance(part, dict) and part.get("type") == "text")


def is_by_human(record: dict[str, object]) -> bool:
    return origin_of(record) == HUMAN


def is_by_nobody(record: dict[str, object]) -> bool:
    return origin_of(record) in NOBODY


def origin_of(record: dict[str, object]) -> object:
    origin = record.get("origin")
    return origin.get("kind") if isinstance(origin, dict) else None


@dataclass(frozen=True, slots=True)
class Titles:
    custom: str | None = None
    ai: str | None = None
    before_first_prompt: bool = False
    scheduled_prompt_ids: frozenset[str] = frozenset()
    recorded_prompt_ids: frozenset[str] = frozenset()
    human_prompt_ids: frozenset[str] = frozenset()
    nobodys_prompt_ids: frozenset[str] = frozenset()
    queued: tuple[Queued, ...] = ()

    def typed_by(self, prompt_id: str, prompt: str, arrived: float) -> str | None:
        """Who wrote a prompt, from Claude Code's own record; None while there is none."""
        if prompt_id in self.recorded_prompt_ids:
            return HUMAN if prompt_id in self.human_prompt_ids else UNKNOWN
        # The same words from earlier say nothing about this prompt.
        same = [row.by_human for row in self.queued if is_the_same(row, prompt, arrived)]
        return (HUMAN if all(same) else UNKNOWN) if same else None

    def is_by_nobody(self, prompt_id: str, prompt: str, arrived: float) -> bool:
        """Whether the record proves that no person wrote this prompt."""
        if prompt_id in self.recorded_prompt_ids | self.scheduled_prompt_ids:
            return prompt_id in (self.scheduled_prompt_ids | self.nobodys_prompt_ids) - self.human_prompt_ids
        same = [row.by_nobody for row in self.queued if is_the_same(row, prompt, arrived)]
        return bool(same) and all(same)


class TranscriptTitles:
    def __init__(self) -> None:
        self.cached: tuple[tuple[str, int, int], Titles] | None = None
        self.latest = Titles()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dui-transcript")
        self.in_flight: asyncio.Future[Titles] | None = None

    async def read(self, path: str) -> Titles:
        """The transcript's titles; a stalled disk must not hold up hooks, controls from the chat or heartbeats."""
        if not path.endswith(".jsonl"):
            return Titles()
        if self.in_flight is not None and not self.in_flight.done():
            return self.latest  # The previous read is still stuck; do not queue another behind it.
        self.in_flight = asyncio.get_running_loop().run_in_executor(self.executor, self.read_now, path)
        try:
            # shield: a timeout abandons the wait, not the read, which finishes on the worker in its own time.
            self.latest = await asyncio.wait_for(asyncio.shield(self.in_flight), timeout=READ_TIMEOUT_SECONDS)
        except TimeoutError:
            return self.latest
        return self.latest

    def read_now(self, path: str) -> Titles:
        try:
            status = os.stat(path)
        except FileNotFoundError:
            return Titles(before_first_prompt=True)
        except OSError:
            return Titles()
        if not stat.S_ISREG(status.st_mode):
            return Titles()
        key = (path, status.st_size, status.st_mtime_ns)
        cached = self.cached
        if cached is not None and cached[0] == key:
            return cached[1]
        titles = self.scan(path, status.st_size)
        self.cached = (key, titles)
        return titles

    async def size(self, path: str) -> int | None:
        """Where the transcript ends now: records written later answer for what happened after this point."""
        return await self.bounded(transcript_size, path)

    async def stop_blocked(self, path: str, offset: int) -> bool | None:
        """Whether another Stop hook rejected the answer that ends at offset, sending Claude back to rewrite it."""
        return await self.bounded(stop_verdict, path, offset)

    async def tool_answered(self, path: str, offset: int, tool_use_id: str) -> bool | None:
        """Whether the tool call has a result written after offset: it ran, failed, or was rejected in the terminal."""
        return await self.bounded(tool_result_after, path, offset, tool_use_id)

    async def pasted(self, path: str, prompt_id: str, prompt: str, arrived: float) -> list[SentFile] | None:
        """The pictures in a prompt, from the same record that says who wrote it."""
        return await self.bounded(pasted_pictures, path, prompt_id, prompt, arrived)

    async def written_after(self, path: str, offset: int) -> "Written | None":
        """What Claude wrote on the way since `offset`; None when the disk gave no answer in time."""
        return await self.bounded(written_after, path, offset)

    async def bounded[T](self, read: Callable[..., T | None], path: str, *args: object) -> T | None:
        if not path.endswith(".jsonl"):
            return None
        try:
            return await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(self.executor, read, path, *args), READ_TIMEOUT_SECONDS
            )
        except TimeoutError:
            return None

    @staticmethod
    def scan(path: str, size: int) -> Titles:
        start, lines = last_lines(path, size)
        custom = ai = None
        scheduled_prompt_ids: set[str] = set()
        recorded_prompt_ids: set[str] = set()
        human_prompt_ids: set[str] = set()
        nobodys_prompt_ids: set[str] = set()
        queued: list[Queued] = []
        before_first_prompt = not start
        for line in lines:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                before_first_prompt = False
                continue
            if not isinstance(record, dict):
                before_first_prompt = False
                continue
            if (
                record.get("type") == "user"
                and record.get("isMeta") is True
                and record.get("promptSource") == "system"
                and record.get("turnOrigin") == "scheduled"
                and isinstance(prompt_id := record.get("promptId"), str)
                and prompt_id
            ):
                scheduled_prompt_ids.add(prompt_id)
            if record.get("type") == "user" and isinstance(prompt_id := record.get("promptId"), str) and prompt_id:
                recorded_prompt_ids.add(prompt_id)
                if is_by_human(record):
                    human_prompt_ids.add(prompt_id)
                elif is_by_nobody(record):
                    nobodys_prompt_ids.add(prompt_id)
            if (taken := queued_prompt(record.get("attachment"))) is not None:
                queued.append(taken)
            if record.get("type") in {"assistant", "user"}:
                before_first_prompt = False
            if record.get("type") == "ai-title" and isinstance(record.get("aiTitle"), str):
                ai = record["aiTitle"]
            elif record.get("type") == "custom-title" and isinstance(record.get("customTitle"), str):
                custom = record["customTitle"]
        return Titles(
            custom=custom,
            ai=ai,
            before_first_prompt=before_first_prompt,
            scheduled_prompt_ids=frozenset(scheduled_prompt_ids),
            recorded_prompt_ids=frozenset(recorded_prompt_ids),
            human_prompt_ids=frozenset(human_prompt_ids),
            nobodys_prompt_ids=frozenset(nobodys_prompt_ids),
            queued=tuple(queued),
        )


def last_lines(path: str, size: int) -> tuple[int, list[bytes]]:
    """The lines of the file's end and where they start. A line the end would cut is read from its beginning."""
    try:
        with open(path, "rb") as transcript:
            start = line_start(transcript, max(0, size - TAIL_BYTES))
            transcript.seek(start)
            return start, transcript.read(size - start).split(b"\n")
    except OSError:
        return 0, []


def line_start(transcript: BinaryIO, position: int) -> int:
    """Where the line begins that holds this position, or the position itself when that is too far back."""
    searched = position
    while searched and position - searched < LONGEST_RECORD:
        length = min(TAIL_BYTES, searched)
        transcript.seek(searched - length)
        found = transcript.read(length).rfind(b"\n")
        if found >= 0:
            return searched - length + found + 1
        searched -= length
    return position if searched else 0


def transcript_size(path: str) -> int | None:
    try:
        return os.stat(path).st_size
    except OSError:
        return None


def stop_verdict(path: str, offset: int) -> bool | None:
    """Whether the Stop hooks that ran at offset sent Claude back to work; None until their summary is written.

    Claude Code writes each Stop invocation's summary only after every Stop hook returns, this session's own
    included, so the first summary after offset (the transcript's end when this session's hook ran) is this
    stop's. Its toolUseID ties it to the invocation's hook attachments, which may land on either side of
    offset: a blocking error or added context means Claude continues and this answer was not final.
    """
    after = read_records(path, offset, STOP_READ_LIMIT)
    summary = next((record for record in after if record.get("subtype") == "stop_hook_summary"), None)
    if summary is None or not isinstance(stop := summary.get("toolUseID"), str):
        return None
    start = max(0, offset - STOP_READ_LIMIT)
    # A hook that finished before this session's own may already be recorded before offset.
    before = read_records(path, start, offset - start, partial_first=start > 0)
    return any(continues(record, stop) for record in [*before, *after])


def pasted_pictures(path: str, prompt_id: str, prompt: str, arrived: float) -> list[SentFile] | None:
    taken_in_the_turn = None
    for line in reversed(last_lines(path, transcript_size(path) or 0)[1]):
        # Most lines hold no picture, and reading one that does takes a while.
        if b'"image"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        message, queued = record.get("message"), record.get("attachment")
        if record.get("type") == "user" and record.get("promptId") == prompt_id and isinstance(message, dict):
            return pictures_in(message.get("content"), record.get("imagePasteIds"))
        row = queued_prompt(queued)
        if taken_in_the_turn is None and row is not None and isinstance(queued, dict) and is_the_same(row, prompt, arrived):
            if row.by_human:
                taken_in_the_turn = pictures_in(queued.get("prompt"), queued.get("imagePasteIds"))
    return taken_in_the_turn


def tool_result_after(path: str, offset: int, tool_use_id: str) -> bool:
    for record in read_records(path, offset, STOP_READ_LIMIT):
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if record.get("type") == "user" and isinstance(content, list):
            if any(isinstance(part, dict) and part.get("tool_use_id") == tool_use_id for part in content):
                return True
    return False


class Written(NamedTuple):
    texts: list[tuple[float, str]]
    offset: int


def written_after(path: str, offset: int) -> Written | None:
    """Each text that Claude followed with a tool, so it isn't how the turn ends, and where to go on from."""
    try:
        size = os.stat(path).st_size
        start = max(offset, size - STOP_READ_LIMIT) if offset <= size else size
        with open(path, "rb") as transcript:
            transcript.seek(start)
            lines = transcript.read(size - start).splitlines(keepends=True)
    except OSError:
        return None
    position = goes_on_at = start
    texts: list[tuple[float, str]] = []
    waiting: dict[object, list[tuple[float, str]]] = {}
    for line in lines:
        if not line.endswith(b"\n"):
            break
        record = json_record(line)
        message = record.get("message")
        if record.get("type") == "assistant" and not record.get("isSidechain") and isinstance(message, dict) and message.get("id"):
            parts = [part for part in message.get("content") or [] if isinstance(part, dict)]
            if message.get("id") not in waiting:
                # Only the newest message can still be waiting for its tool.
                waiting, goes_on_at = {message.get("id"): []}, position
            waiting[message.get("id")] += [
                (time_of(record), str(part["text"])) for part in parts if part.get("type") == "text" and part.get("text")
            ]
            if any(part.get("type") == "tool_use" for part in parts):
                texts += waiting[message.get("id")]
                waiting[message.get("id")] = []
                goes_on_at = position + len(line)
        position += len(line)
    return Written(texts, goes_on_at if any(waiting.values()) else position)


def json_record(line: bytes) -> dict[str, object]:
    try:
        record = json.loads(line)
    except ValueError:
        return {}
    return record if isinstance(record, dict) else {}


def time_of(record: dict[str, object]) -> float:
    try:
        return datetime.fromisoformat(str(record.get("timestamp"))).timestamp()
    except ValueError:
        return 0.0


def continues(record: dict[str, object], stop: str) -> bool:
    attachment = record.get("attachment")
    return (
        isinstance(attachment, dict)
        and attachment.get("toolUseID") == stop
        and attachment.get("hookEvent") == "Stop"
        and attachment.get("type") in {"hook_blocking_error", "hook_additional_context"}
    )


def read_records(path: str, start: int, length: int, *, partial_first: bool = False) -> list[dict[str, object]]:
    try:
        with open(path, "rb") as transcript:
            transcript.seek(start)
            lines = transcript.read(length).split(b"\n")
    except OSError:
        return []
    if partial_first:
        lines = lines[1:]  # The first line was cut by the seek.
    records = []
    for line in lines:
        try:
            record = json.loads(line) if line.strip() else None
        except ValueError:
            continue  # Includes a last line still being written.
        if isinstance(record, dict):
            records.append(record)
    return records
