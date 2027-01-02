"""Pictures Claude sends its user and those pasted in the terminal, from the hook to Launchplane's address."""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import time
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from launchplane_chat import pictures
from launchplane_chat.pictures import LARGEST, Upload, address_of
from launchplane_chat.transcript import TAIL_BYTES, TranscriptTitles
from tests.fakes import FakeLaunchplane, Json
from tests.test_claude_channel import IDENTITY, FakeClaudeCode, running_channel
from tests.test_claude_channel_hooks import hook

PNG = b"\x89PNG\r\n\x1a\n" + b"invented" * 10
FEATURES = ["event_receipts", "pictures"]
PROMPT = "Look at [Image #1] and [Image #2]"


@asynccontextmanager
async def connected(features: list[str] | None = None) -> AsyncIterator[tuple[FakeClaudeCode, FakeLaunchplane]]:
    with patch.object(pictures, "TRIES", (0, 0.01, 0.01)):
        async with running_channel(features=FEATURES if features is None else features) as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            yield claude, launchplane


async def sends(
    claude: FakeClaudeCode, files: list[Path | str], caption: str = "", ends: str = "PostToolUse", agent: str = "${agent_id}"
) -> None:
    tool_input = json.dumps({"files": [str(file) for file in files], "caption": caption, "status": "normal"})
    await hook(claude, "PreToolUse", tool_name="SendUserFile", tool_input=tool_input, tool_use_id="toolu_1", agent_id=agent)
    await hook(claude, ends, tool_use_id="toolu_1")


def prompt_record(prompt_id: str, content: list[Json], kind: str = "human") -> str:
    return json.dumps({"type": "user", "promptId": prompt_id, "origin": {"kind": kind}, "message": {"content": content}}) + "\n"


def pasted(*contents: bytes) -> list[Json]:
    parts: list[Json] = [{"type": "text", "text": PROMPT}]
    for content in contents:
        source = {"type": "base64", "media_type": "image/png", "data": base64.b64encode(content).decode()}
        parts.append({"type": "image", "source": source})
    return parts


class SentPictureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.door, self.plan = self.folder / "door.png", self.folder / "plan.pdf"
        self.door.write_bytes(PNG)
        self.plan.write_bytes(b"%PDF-1.7 invented")

    async def test_each_file_is_named_in_its_place_and_a_picture_follows(self) -> None:
        async with connected() as (claude, launchplane):
            await sends(claude, [self.door, self.plan, self.folder / "gone.png"], "The new door")
            named = [await launchplane.next("picture") for _ in range(3)]
            address, content = await asyncio.wait_for(launchplane.pictures.get(), 5)
            await hook(claude, "Stop", last_assistant_message="There it is.")
            await launchplane.next("turn_complete")
            self.assertTrue(launchplane.pictures.empty())
        shown = [(each["file_name"], each.get("message"), each["picture"]) for each in named]
        self.assertEqual(shown, [("door.png", "The new door", "toolu_1-0"), ("plan.pdf", None, None), ("gone.png", None, None)])
        self.assertEqual((address, content), (f"/session-pictures/{IDENTITY.session_id}/toolu_1-0", PNG))

    async def test_nothing_shows_for_a_failed_call_a_subagent_or_a_server_that_takes_none(self) -> None:
        for ends, agent, features in (
            ("PostToolUseFailure", "${agent_id}", FEATURES),
            ("PostToolUse", "a-1", FEATURES),
            ("PostToolUse", "${agent_id}", ["event_receipts"]),
        ):
            with self.subTest(ends=ends, agent=agent, features=features):
                async with connected(features) as (claude, launchplane):
                    await sends(claude, [self.door], ends=ends, agent=agent)
                    await hook(claude, "Stop", last_assistant_message="END")
                    self.assertEqual((await launchplane.next("picture", "turn_complete"))["type"], "turn_complete")

    async def test_a_picture_is_tried_again_only_when_that_can_help(self) -> None:
        for refusals, arrives in (([503, 429], True), ([404], False), ([500, 500, 500], False)):
            with self.subTest(refusals=refusals):
                async with connected() as (claude, launchplane):
                    launchplane.refusals = list(refusals)
                    await sends(claude, [self.door])
                    await launchplane.next("picture")
                    await asyncio.sleep(0.3)
                    self.assertEqual((launchplane.pictures.empty(), launchplane.refusals), (not arrives, []))

    async def test_a_picture_waits_for_its_line_to_be_confirmed(self) -> None:
        async with connected() as (claude, launchplane):
            launchplane.confirms = False
            await sends(claude, [self.door])
            await launchplane.next("picture")
            await asyncio.sleep(0.1)
            self.assertTrue(launchplane.pictures.empty())
            launchplane.confirms = True
            await hook(claude, "Stop", last_assistant_message="Done.")
            await asyncio.wait_for(launchplane.pictures.get(), 5)

    async def test_the_last_picture_still_arrives_before_the_goodbye(self) -> None:
        async with connected() as (claude, launchplane):
            await sends(claude, [self.door])
            await launchplane.next("picture")
            claude.stdin.feed_eof()
            await launchplane.next("session_end")
            self.assertEqual(launchplane.pictures.qsize(), 1)

    async def test_what_is_too_large_or_too_much_is_only_named(self) -> None:
        self.door.write_bytes(PNG + b"0" * LARGEST)
        small = self.folder / "small.png"
        small.write_bytes(PNG)
        with patch.object(pictures, "MOST_WAITING", len(PNG)):
            async with connected() as (claude, launchplane):
                launchplane.confirms = False
                await sends(claude, [self.door, small, small])
                names = [(await launchplane.next("picture"))["picture"] for _ in range(3)]
                launchplane.confirms = True
                await hook(claude, "Stop", last_assistant_message="Done.")
                await launchplane.next("turn_complete")
                await asyncio.sleep(0.2)
                self.assertEqual((names, launchplane.pictures.qsize()), ([None, "toolu_1-1", "toolu_1-2"], 1))

    def test_the_key_goes_to_launchplane_over_the_same_kind_of_connection(self) -> None:
        upload = Upload("s", "p-0", b"")
        for server, address in (
            ("wss://a.example/agent-session/connect", "https://a.example"),
            ("ws://[::1]:8/x", "http://[::1]:8"),
        ):
            self.assertEqual(address_of(server, upload), f"{address}/session-pictures/s/p-0")


class PastedPictureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.transcript = Path(folder.name, "session.jsonl")
        self.transcript.write_text("")

    async def _typed(self, claude: FakeClaudeCode, record: str) -> None:
        self.transcript.write_text("")
        path = str(self.transcript)
        await hook(claude, "UserPromptSubmit", prompt=PROMPT, prompt_id="p-1", transcript_path=path)
        self.transcript.write_text(record)
        await hook(claude, "Stop", last_assistant_message="I see.")

    async def test_pictures_follow_the_line_they_were_pasted_into(self) -> None:
        large = PNG + b"1" * 2 * TAIL_BYTES
        queued = {"type": "queued_command", "prompt": pasted(PNG, large), "origin": {"kind": "human"}}
        in_the_turn = json.dumps({"type": "attachment", "attachment": queued | {"timestamp": "2099-01-01T00:00:00+00:00"}}) + "\n"
        for record in (prompt_record("p-1", pasted(PNG, large)), in_the_turn):
            with self.subTest(record[:40]):
                async with connected() as (claude, launchplane):
                    await self._typed(claude, record)
                    line = await launchplane.next("user_message", "picture")
                    named = [await launchplane.next("picture", "turn_complete") for _ in range(2)]
                    arrived = [await asyncio.wait_for(launchplane.pictures.get(), 5) for _ in range(2)]
                self.assertEqual((line["message"], line["typed_by"]), (PROMPT, "human"))
                said = [(each["file_name"], each["picture"], each["typed_by"]) for each in named]
                self.assertEqual(said, [("Image #1", "p-1-0", "human"), ("Image #2", "p-1-1", "human")])
                self.assertEqual([content for _address, content in arrived], [PNG, large])

    async def test_one_that_is_not_in_the_record_is_named_and_one_nobody_pasted_is_not(self) -> None:
        for kind, count in (("human", 2), ("other", 0)):
            with self.subTest(kind):
                async with connected() as (claude, launchplane):
                    await self._typed(claude, prompt_record("p-1", pasted(PNG), kind))
                    events = []
                    while (event := await launchplane.next("picture", "turn_complete"))["type"] == "picture":
                        events.append(event)
                    await asyncio.sleep(0.1)
                    self.assertEqual((len(events), launchplane.pictures.qsize()), (count, min(count, 1)))

    async def test_a_large_picture_hides_neither_who_typed_it_nor_what_stands_around_it(self) -> None:
        title = json.dumps({"type": "custom-title", "customTitle": "Fix the door"}) + "\n"
        for before, after in ((0, 0), (TAIL_BYTES // 2, 10), (3 * TAIL_BYTES, TAIL_BYTES // 2)):
            with self.subTest(before=before, after=after):
                filler = json.dumps({"type": "progress", "data": "x" * 100}) + "\n"
                record = prompt_record("p-1", pasted(PNG + b"2" * 3 * TAIL_BYTES))
                self.transcript.write_text(filler * (before // len(filler)) + record + filler * (after // len(filler)) + title)
                titles = await TranscriptTitles().read(str(self.transcript))
                self.assertEqual((titles.typed_by("p-1", PROMPT, time.time()), titles.custom), ("human", "Fix the door"))
