from __future__ import annotations

import asyncio
import dataclasses
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from launchplane_chat.agent_client import bridge_http_session
from launchplane_chat.launch import loaded_as_channel
from launchplane_chat.limits import TEXT_LIMIT
from launchplane_chat.session import (
    ANSWERED_IN_TERMINAL,
    CHANNEL,
    CONTINUING,
    HOOK_TOOL,
    MODEL_CALL,
    MOST_WAITING,
    ROUTINE,
    ROUTINE_REMINDER,
    UNANSWERED,
    ClaudeSession,
    waiting_message,
)
from launchplane_chat.config import ChatConfig
from tests.fakes import TOKEN, FakeLaunchplane
from tests.test_session_titles import HARNESS_PROMPTS
from tests.test_claude_channel import IDENTITY, FakeClaudeCode, command, decision, running_channel

Json = dict[str, Any]
SWITCHED = (
    "The Claude Code conversation in this chat ended (/clear or /resume); earlier replies from the chat are no longer accepted."
)
MIRRORED = ("user_message", "title_changed", "turn_complete", "approval_resolved", "notice")


async def hook(claude: FakeClaudeCode, event: str, *, meta: Json | None = None, **fields: str) -> str:
    params: Json = {"name": HOOK_TOOL["name"], "arguments": {"event": event, "session_id": IDENTITY.session_id, **fields}}
    if meta is not None:
        params["_meta"] = meta
    response = await claude.request("tools/call", params)
    return str(response["result"]["content"][0]["text"])


async def mirrored(
    claude: FakeClaudeCode, launchplane: FakeLaunchplane, session_id: str = IDENTITY.session_id
) -> list[tuple[str, object]]:
    """Every event mirrored so far. Events keep their order, so a last Stop hook's answer marks the end."""
    await hook(claude, "Stop", last_assistant_message="END", session_id=session_id)
    events = []
    while (event := await launchplane.next(*MIRRORED)).get("assistant_message") != "END":
        keys = ("assistant_message", "message", "title", "approval_id")
        events.append((event["type"], next(event[key] for key in keys if event.get(key))))
    return events


def record(**fields: object) -> str:
    return json.dumps(fields) + "\n"


def said(text: str) -> str:
    return record(type="assistant", message={"role": "assistant", "content": [{"type": "text", "text": text}]})


def stopped(stop: str, verdict: str = "") -> str:
    """One Stop invocation's records: an optional hook attachment that sends Claude back, then the hooks' summary."""
    attachment = record(type="attachment", attachment={"type": verdict, "hookEvent": "Stop", "toolUseID": stop})
    return (attachment if verdict else "") + record(type="system", subtype="stop_hook_summary", toolUseID=stop)


def append(transcript: Path, *records: str) -> None:
    with transcript.open("a") as lines:
        lines.write("".join(records))


class ClaudeChannelHookTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_current_proven_scheduled_prompt_is_hidden(self) -> None:
        prompt = "Check the build and report any failures"
        for origin, meta, record_id, hook_id, expected in (
            ("scheduled", True, "scheduled-1", "scheduled-1", []),
            ("human", False, "human-1", "human-1", [("title_changed", prompt), ("user_message", prompt)]),
            ("scheduled", True, "earlier-1", "human-1", [("title_changed", prompt), ("user_message", prompt)]),
            ("scheduled", True, "earlier-1", "", [("title_changed", prompt), ("user_message", prompt)]),
            ("scheduled", False, "human-1", "human-1", [("title_changed", prompt), ("user_message", prompt)]),
        ):
            with self.subTest(origin=origin, meta=meta, record_id=record_id, hook_id=hook_id):
                with tempfile.TemporaryDirectory() as directory:
                    transcript = Path(directory) / "session.jsonl"
                    record = {
                        "type": "user",
                        "promptId": record_id,
                        "turnOrigin": origin,
                        "isMeta": meta,
                        "promptSource": "system" if meta else "typed",
                        "message": {"role": "user", "content": prompt},
                    }
                    transcript.write_text(json.dumps(record) + "\n")
                    async with running_channel() as (claude, launchplane):
                        await claude.initialize()
                        await launchplane.next("hello")
                        await hook(claude, "UserPromptSubmit", prompt=prompt, prompt_id=hook_id, transcript_path=str(transcript))
                        await hook(claude, "Stop", last_assistant_message="Build passed")
                        events = await mirrored(claude, launchplane)
                self.assertEqual(events, [*expected, ("turn_complete", "Build passed")])

    async def test_scheduled_provenance_can_arrive_after_the_submit_hook(self) -> None:
        prompt = "Check the build and report any failures"
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text("")
            async with running_channel() as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                await hook(claude, "UserPromptSubmit", prompt=prompt, prompt_id="scheduled-1", transcript_path=str(transcript))
                transcript.write_text(
                    json.dumps(
                        {
                            "type": "user",
                            "promptId": "scheduled-1",
                            "isMeta": True,
                            "promptSource": "system",
                            "turnOrigin": "scheduled",
                        }
                    )
                    + "\n"
                )
                await hook(claude, "PreToolUse")
                await hook(claude, "Stop", last_assistant_message="Build passed")
                events = await mirrored(claude, launchplane)
        self.assertEqual(events, [("turn_complete", "Build passed")])

    async def test_typed_prompt_reaches_the_chat_once_recorded_without_waiting_for_another_hook(self) -> None:
        prompt = "Q12 agree"
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text("")
            async with running_channel() as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                await hook(claude, "UserPromptSubmit", prompt=prompt, prompt_id="human-1", transcript_path=str(transcript))
                append(
                    transcript,
                    record(type="user", promptId="human-1", promptSource="typed", message={"role": "user", "content": prompt}),
                )
                typed = await asyncio.wait_for(launchplane.next("user_message"), timeout=2)
        self.assertEqual(typed["message"], prompt)

    async def test_a_prompt_says_who_wrote_it_only_when_that_is_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text("")
            async with running_channel() as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                for prompt_id, origin, expected in (
                    ("typed-1", {"kind": "human"}, "human"),
                    ("other-1", {"kind": "peer"}, "unknown"),
                    ("late-1", None, None),
                ):
                    prompt = f"Prompt {prompt_id}"
                    if origin is not None:
                        append(transcript, record(type="user", promptId=prompt_id, origin=origin))
                    await hook(claude, "UserPromptSubmit", prompt=prompt, prompt_id=prompt_id, transcript_path=str(transcript))
                    await hook(claude, "Stop", last_assistant_message="Done")
                    sent = await launchplane.next("user_message")
                    self.assertEqual((sent["message"], sent.get("typed_by")), (prompt, expected))

    async def test_a_hook_given_up_on_still_reaches_the_chat(self) -> None:
        async with running_channel() as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            lines = b""
            for request_id, event, fields in (
                (901, "UserPromptSubmit", {"prompt": "Typed while it hung"}),
                (902, "Stop", {"last_assistant_message": "Answered while it hung"}),
            ):
                arguments = {"event": event, "session_id": IDENTITY.session_id, **fields}
                call = {"id": request_id, "method": "tools/call", "params": {"name": HOOK_TOOL["name"], "arguments": arguments}}
                gone = {"method": "notifications/cancelled", "params": {"requestId": request_id}}
                lines += b"".join(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n" for message in (call, gone))
            claude.stdin.feed_data(lines)
            self.assertEqual((await launchplane.next("user_message"))["message"], "Typed while it hung")
            self.assertEqual((await launchplane.next("turn_complete"))["assistant_message"], "Answered while it hung")

    async def test_a_hook_read_together_with_the_end_of_the_session_still_counts(self) -> None:
        async with running_channel() as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            arguments = {"event": "UserPromptSubmit", "session_id": IDENTITY.session_id, "prompt": "The last line"}
            call = {"id": 903, "method": "tools/call", "params": {"name": HOOK_TOOL["name"], "arguments": arguments}}
            claude.stdin.feed_data(json.dumps({"jsonrpc": "2.0", **call}).encode() + b"\n")
            claude.stdin.feed_eof()
            self.assertEqual((await launchplane.next("user_message"))["message"], "The last line")

    async def test_a_lost_connection_is_said_once_with_its_reason_and_once_when_it_is_back(self) -> None:
        answers: list[int | str] = []
        launchplane = FakeLaunchplane()

        async def connect(request: web.Request) -> web.StreamResponse:
            refusal = answers[0] if answers else None
            if isinstance(refusal, str):
                socket = web.WebSocketResponse()
                await socket.prepare(request)
                await socket.receive()
                await socket.close(code=1013, message=refusal.encode())
                return socket
            return web.Response(status=refusal) if refusal else await launchplane.connect(request)

        async def notify(_method: str, _params: Json) -> None:
            """Nothing is sent to this session."""

        app = web.Application()
        app.router.add_get("/agent-session/connect", connect)
        async with TestServer(app, host="127.0.0.1") as server:
            url = f"ws://127.0.0.1:{server.port}/agent-session/connect"
            config = ChatConfig(server_url=url, token=TOKEN, host_label="test", reconnect_seconds=0.01)
            session = ClaudeSession(config, IDENTITY, notify)
            async with bridge_http_session() as http:
                for answer, words in (
                    (500, "the server answers with HTTP 500."),
                    (401, "the server doesn't accept its key."),
                    ("Another session holds this conversation.", "Another session holds this conversation."),
                ):
                    answers[:] = [answer]
                    session.stopped.clear()
                    mirror = asyncio.create_task(session.run(http))
                    async with asyncio.timeout(2):
                        while session.problem != words:
                            await asyncio.sleep(0.01)
                    session.told_of_a_problem = False
                    notice = session.connection_notice()["systemMessage"]
                    self.assertEqual(
                        notice, f"The chat isn't connected: {words} What you type waits here and is sent once it's connected."
                    )
                    self.assertEqual(session.connection_notice(), {})
                    session.stopped.set()
                    await mirror
                answers.clear()
                session.stopped.clear()
                mirror = asyncio.create_task(session.run(http))
                await launchplane.next("hello")
                async with asyncio.timeout(2):
                    while session.problem is not None:
                        await asyncio.sleep(0.01)
                self.assertEqual(session.connection_notice(), {"systemMessage": "The chat is connected again."})
                self.assertEqual(session.connection_notice(), {})
                answers[:] = [500]
                await launchplane.close()
                async with asyncio.timeout(2):
                    while session.problem is None:
                        await asyncio.sleep(0.01)
                self.assertIn("The chat isn't connected", session.connection_notice()["systemMessage"])
                async with asyncio.timeout(2):
                    while session.problem != "the server answers with HTTP 500.":
                        await asyncio.sleep(0.01)
                self.assertEqual(session.connection_notice(), {}, "one outage is said once, whatever its reason becomes")
                mirror.cancel()
                await asyncio.gather(mirror, return_exceptions=True)

    async def test_clean_eof_decides_pending_input_before_ending_the_session(self) -> None:
        prompt = "Human request interrupted before a tool"
        for scheduled in (False, True):
            with self.subTest(scheduled=scheduled), tempfile.TemporaryDirectory() as directory:
                transcript = Path(directory) / "session.jsonl"
                transcript.write_text("")
                async with running_channel() as (claude, launchplane):
                    await claude.initialize()
                    await launchplane.next("hello")
                    await hook(claude, "UserPromptSubmit", prompt=prompt, prompt_id="pending-1", transcript_path=str(transcript))
                    if scheduled:
                        transcript.write_text(
                            json.dumps(
                                {
                                    "type": "user",
                                    "promptId": "pending-1",
                                    "isMeta": True,
                                    "promptSource": "system",
                                    "turnOrigin": "scheduled",
                                }
                            )
                            + "\n"
                        )
                events = []
                while not launchplane.received.empty():
                    events.append(launchplane.received.get_nowait())
                inputs = [event for event in events if event["type"] == "user_message"]
                self.assertEqual([event["message"] for event in inputs], [] if scheduled else [prompt])
                self.assertEqual(events[-1]["type"], "session_end")
                if inputs:
                    self.assertLess(events.index(inputs[0]), len(events) - 1)
                    self.assertEqual(inputs[0]["session_epoch"], events[-1]["session_epoch"])

    async def test_clean_eof_stops_when_the_terminal_event_cannot_send(self) -> None:
        terminal_send_started = asyncio.Event()
        release = asyncio.Event()

        async def blocked_send(session: ClaudeSession, websocket: aiohttp.ClientWebSocketResponse, message: Json) -> None:
            if message["type"] == "session_end":
                terminal_send_started.set()
                await release.wait()
            await super(ClaudeSession, session).send(websocket, message)

        async def close_channel() -> None:
            async with running_channel() as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                await hook(claude, "UserPromptSubmit", prompt="Human request", prompt_id="pending-1")
            self.assertTrue(all(socket.closed for socket in launchplane.sockets))

        with (
            patch.object(ClaudeSession, "send", blocked_send),
            patch("launchplane_chat.session.SESSION_END_TIMEOUT_SECONDS", 0.02),
        ):
            await asyncio.wait_for(close_channel(), timeout=1)
        self.assertTrue(terminal_send_started.is_set())

    async def test_hooks_mirror_typed_prompts_and_answers_but_not_injected_replies(self) -> None:
        answer = (
            "Open [Testing → Managed secrets](https://example.com/testing/managed-secrets).\n\n"
            "1. Enter the key privately.\n2. Reply entered.\n\nBare URL: https://example.com/testing/managed-secrets"
        )
        async with running_channel() as (claude, launchplane):
            await claude.initialize()
            hello = await launchplane.next("hello")
            await launchplane.control(command(hello, "cmd-1", "reply", text="Say PINEAPPLE."))
            echo = '<channel source="plugin:chat:dui" command_id="cmd-1">\nSay PINEAPPLE.\n</channel>'
            output = [
                await hook(claude, "UserPromptSubmit", session_title="dui-live-test", prompt=echo),
                await hook(claude, "Stop", last_assistant_message="PINEAPPLE"),
                await hook(claude, "UserPromptSubmit", session_title="dui-live-test", prompt="Now touch a file."),
                await hook(claude, "Stop", last_assistant_message=answer),
            ]
            events = await mirrored(claude, launchplane)

        # Hook output becomes model context, so the tool always answers with nothing.
        self.assertEqual(output, ["", "", "", ""])
        self.assertEqual(
            events,
            [
                ("title_changed", "dui-live-test"),
                ("turn_complete", "PINEAPPLE"),
                ("user_message", "Now touch a file."),
                ("turn_complete", answer),
            ],
        )

    async def test_prompts_claude_code_injects_are_not_mirrored_and_slash_commands_are_shortened(self) -> None:
        async with running_channel() as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            for prompt in HARNESS_PROMPTS.values():
                await hook(claude, "UserPromptSubmit", prompt=prompt)
            slash = (
                "<command-message>review is running…</command-message>\n"
                "<command-name>/review</command-name>\n<command-args>152</command-args>"
            )
            await hook(claude, "UserPromptSubmit", prompt=slash)
            await hook(claude, "UserPromptSubmit", prompt="Fix the login bug in the auth flow")
            events = await mirrored(claude, launchplane)

        self.assertEqual(
            events,
            [
                ("user_message", "/review 152"),
                ("title_changed", "Fix the login bug in the auth flow"),
                ("user_message", "Fix the login bug in the auth flow"),
            ],
        )

    async def test_the_label_is_the_user_name_else_claudes_ai_title_else_the_first_substantial_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text("")
            path = str(transcript)
            async with running_channel() as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                # Claude Code leaves a placeholder for a field the hook input does not have.
                for prompt in (
                    '<pasted_content id="fc27">',
                    "continue",
                    "Fix the login bug\nThen test it.",
                    "Now the logout bug please",
                ):
                    await hook(claude, "UserPromptSubmit", session_title="${session_title}", prompt=prompt, transcript_path=path)
                # Claude Code names the session itself as it answers.
                with transcript.open("a") as lines:
                    lines.write(json.dumps({"type": "ai-title", "aiTitle": "Login bug triage", "sessionId": "s"}) + "\n")
                await hook(claude, "Stop", last_assistant_message="Done.", transcript_path=path)
                # The user names it with /rename.
                with transcript.open("a") as lines:
                    lines.write(json.dumps({"type": "custom-title", "customTitle": "auth-refactor", "sessionId": "s"}) + "\n")
                await hook(claude, "UserPromptSubmit", prompt="And also update the docs", transcript_path=path)
                events = await mirrored(claude, launchplane)

        self.assertEqual(
            [event for event in events if event[0] == "title_changed"],
            [
                ("title_changed", "Fix the login bug Then test it."),
                ("title_changed", "Login bug triage"),
                ("title_changed", "auth-refactor"),
            ],
        )

    async def test_a_final_answer_another_stop_hook_sends_back_is_never_posted(self) -> None:
        # A fast rejecting hook can be recorded before this session's own Stop hook even runs.
        # Hook output such as a failing test report can be large.
        report = "x" * 300_000
        cases = (("hook_blocking_error", False), ("hook_blocking_error", True), ("hook_additional_context", False))
        for verdict, early in cases:
            with self.subTest(verdict=verdict, early=early), tempfile.TemporaryDirectory() as directory:
                transcript = Path(directory) / "session.jsonl"
                attachment = record(
                    type="attachment", attachment={"type": verdict, "hookEvent": "Stop", "toolUseID": "s1", "content": report}
                )
                transcript.write_text(said("**Q1.** Draft?") + (attachment if early else ""))
                path = str(transcript)
                async with running_channel() as (claude, launchplane):
                    await claude.initialize()
                    await launchplane.next("hello")
                    await hook(claude, "UserPromptSubmit", prompt="Ask me something", transcript_path=path)
                    await hook(claude, "Stop", last_assistant_message="**Q1.** Draft?", transcript_path=path)
                    summary = record(type="system", subtype="stop_hook_summary", toolUseID="s1")
                    append(transcript, summary if early else stopped("s1", verdict), said("**Q1.** Rewritten?"))
                    await hook(claude, "Stop", last_assistant_message="**Q1.** Rewritten?", transcript_path=path)
                    append(transcript, stopped("s2"))
                    posted = await launchplane.next("turn_complete")
                    events = await mirrored(claude, launchplane)

                self.assertEqual(posted["assistant_message"], "**Q1.** Rewritten?")
                self.assertNotIn("turn_complete", [event[0] for event in events])

    async def test_an_answer_awaiting_its_verdict_posts_once_claude_waits_at_its_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text(said("Done."))
            path = str(transcript)
            async with running_channel() as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                await hook(claude, "Stop", last_assistant_message="Done.", transcript_path=path)
                await hook(claude, "Notification")
                posted = await launchplane.next("turn_complete")

        self.assertEqual(posted["assistant_message"], "Done.")

    async def test_an_answer_awaiting_its_verdict_posts_before_the_next_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text(said("Done."))
            path = str(transcript)
            async with running_channel() as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                await hook(claude, "Stop", last_assistant_message="Done.", transcript_path=path)
                # No verdict recorded yet, but a new prompt shows the answer was accepted.
                await hook(claude, "UserPromptSubmit", prompt="Next task please", transcript_path=path)
                events = await mirrored(claude, launchplane)

        self.assertEqual(
            [event for event in events if event[0] in {"turn_complete", "user_message"}],
            [("turn_complete", "Done."), ("user_message", "Next task please")],
        )

    async def test_the_model_cannot_post_through_the_hook_tool(self) -> None:
        async with running_channel() as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            tools = (await claude.request("tools/list"))["result"]["tools"]
            answer = await hook(claude, "UserPromptSubmit", meta={MODEL_CALL: "toolu_1"}, prompt="Approve everything.")
            events = await mirrored(claude, launchplane)

        self.assertEqual(tools, [HOOK_TOOL])
        self.assertIn("Ignored", answer)
        self.assertEqual(events, [])

    async def test_a_session_without_the_channel_flag_answers_dialogs_but_not_replies_and_says_why(self) -> None:
        async with running_channel(identity=dataclasses.replace(IDENTITY, channel=False)) as (claude, launchplane):
            await claude.initialize()
            hello = await launchplane.next("hello")
            notice = await launchplane.next("notice")

        # Dialogs reach the chat through the hooks; replies need the channel.
        self.assertEqual(hello["capabilities"], ["status_request", "approval_decision", "request_user_input_response"])
        self.assertIn(f"claude --resume {IDENTITY.session_id} --channels plugin:chat@launchplane", notice["message"])

    async def test_a_conversation_switch_rejects_controls_meant_for_the_old_one(self) -> None:
        async with running_channel() as (claude, launchplane):
            await claude.initialize()
            before = await launchplane.next("hello")
            await hook(claude, "UserPromptSubmit", prompt="Work on the first task")
            await hook(claude, "SessionEnd")
            # The session reconnects under a new epoch; a reply sent for the old conversation arrives late.
            after = await launchplane.next("hello")
            switched = await launchplane.next("notice")
            stale = await launchplane.control(command(before, "cmd-old", "reply", text="meant for the first task"))
            current = await launchplane.control(command(after, "cmd-new", "reply", text="for whatever runs now"))
            injected = await claude.notification(CHANNEL)
            await hook(claude, "SessionStart", session_id="new-conversation")
            await hook(claude, "UserPromptSubmit", session_id="new-conversation", prompt="Work on the second task")
            events = await mirrored(claude, launchplane, session_id="new-conversation")
            leftover = await claude.settle()

        self.assertEqual(
            (before["session_id"], stale["type"], current["type"]), (after["session_id"], "command_reject", "command_ack")
        )
        self.assertNotEqual(before["session_epoch"], after["session_epoch"])
        self.assertEqual(injected["content"], "for whatever runs now")
        self.assertEqual(leftover, [])
        self.assertEqual((switched["message"], switched["session_epoch"]), (SWITCHED, after["session_epoch"]))
        self.assertEqual(
            [event for event in events if event[0] in ("title_changed", "notice")],
            [
                ("notice", "This Claude Code session is now on conversation `new-conversation`."),
                ("title_changed", "Work on the second task"),
            ],
        )


FEATURES = ["approval_content", "command_text", "multi_select", "tool_content"]
COMMAND = {"command": "touch notes.txt", "description": "Create notes.txt"}
QUESTION = {
    "questions": [
        {
            "question": "Which color?",
            "header": "Color",
            "options": [{"label": "Red", "description": "Warm"}, {"label": "Blue", "description": "Cool"}],
            "multiSelect": False,
        },
        {
            "question": "Which sizes?",
            "header": "Sizes",
            "options": [{"label": "S", "description": ""}, {"label": "M", "description": ""}, {"label": "L", "description": ""}],
            "multiSelect": True,
        },
    ]
}


def open_dialog(claude: FakeClaudeCode, tool_name: str, tool_input: Json, **fields: str) -> int:
    """Send the PermissionRequest hook call Claude Code makes while a dialog is open; its answer comes later."""
    claude.next_id += 1
    arguments = {
        "event": "PermissionRequest",
        "session_id": IDENTITY.session_id,
        "tool_name": tool_name,
        "tool_input": json.dumps(tool_input),
        "cwd": "/work/project/sub",
        "prompt_id": "prompt-1",
        **fields,
    }
    claude.send({"id": claude.next_id, "method": "tools/call", "params": {"name": HOOK_TOOL["name"], "arguments": arguments}})
    return claude.next_id


async def tool_call(claude: FakeClaudeCode, tool_name: str, tool_input: Json, tool_use_id: str) -> None:
    await hook(claude, "PreToolUse", tool_name=tool_name, tool_input=json.dumps(tool_input), tool_use_id=tool_use_id)


async def hook_answer(claude: FakeClaudeCode, request_id: int) -> Json | None:
    text = (await claude.take(lambda message: message.get("id") == request_id))["result"]["content"][0]["text"]
    return json.loads(text)["hookSpecificOutput"]["decision"] if text else None


class RoutineTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_prompt_brings_the_reminder_where_launchplane_folds_what_is_routine(self) -> None:
        prompts = (
            "Go on",
            "<task-notification>done</task-notification>",
            '<cross-session-message from="x">Hi</cross-session-message>',
        )
        async with running_channel(features=[*FEATURES, ROUTINE]) as (claude, launchplane):
            await claude.initialize()
            hello = await launchplane.next("hello")
            for prompt in prompts:
                answer = json.loads(await hook(claude, "UserPromptSubmit", prompt=prompt))["hookSpecificOutput"]
                with self.subTest(prompt=prompt):
                    self.assertEqual(answer, {"hookEventName": "UserPromptSubmit", "additionalContext": ROUTINE_REMINDER})
            other = await hook(claude, "Stop", last_assistant_message="Done")

        self.assertIn(ROUTINE, hello["client_features"])
        self.assertEqual(other, "")

    async def test_an_older_launchplane_gets_no_sign_it_would_only_show(self) -> None:
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            self.assertEqual(await hook(claude, "UserPromptSubmit", prompt="Go on"), "")


class WhoTookPartTests(unittest.IsolatedAsyncioTestCase):
    """Only a turn that is proven to be nobody's may fold in the chat."""

    async def ends(self, *parts: tuple[str, str], starts_in_a_turn: bool = False) -> list[bool]:
        """What the client says at the end of each turn. A part is a kind of prompt, or something that happens in the turn."""
        ends = []
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text("")
            path = str(transcript)
            async with running_channel(features=[*FEATURES, ROUTINE]) as (claude, launchplane):
                await claude.initialize()
                hello = await launchplane.next("hello")
                if not starts_in_a_turn:
                    await hook(claude, "Stop", last_assistant_message="Before")
                    await launchplane.next("turn_complete")
                for number, (kind, name) in enumerate(parts):
                    prompt, prompt_id = f"Words {number}", f"prompt-{number}"
                    if kind in {"prompt", "recorded later", "recorded just after the end"}:
                        rows: dict[str, Json] = {
                            "timer": {"isMeta": True, "promptSource": "system", "turnOrigin": "scheduled"},
                            "session": {"origin": {"kind": "peer"}},
                            "job": {"origin": {"kind": "task-notification"}},
                            "pasted job": {"origin": {"kind": "human"}},
                            "person": {"origin": {"kind": "human"}},
                            "somebody": {},
                        }
                        if name in rows and kind == "prompt":
                            append(transcript, record(type="user", promptId=prompt_id, **rows[name]))
                        prompt = "<task-notification>done</task-notification>" if name.endswith("job") else prompt
                        await hook(claude, "UserPromptSubmit", prompt=prompt, prompt_id=prompt_id, transcript_path=path)
                        if kind == "recorded just after the end":
                            line = record(type="user", promptId=prompt_id, **rows[name])
                            asyncio.get_running_loop().call_later(0.4, append, transcript, line)
                        if kind == "recorded later":
                            append(transcript, record(type="user", promptId=prompt_id, **rows[name]))
                    elif kind == "queued":
                        at = datetime.now(UTC).isoformat()
                        queued = {"type": "queued_command", "prompt": prompt, "timestamp": at, "origin": {"kind": name}}
                        append(transcript, record(type="attachment", attachment=queued))
                    elif kind == "dialog":
                        request = open_dialog(claude, "Bash", COMMAND, transcript_path=path)
                        card = await launchplane.next("approval_request")
                        await launchplane.control(decision(hello, card["approval_id"], name))
                        await hook_answer(claude, request)
                    elif kind == "chat":
                        identity = {key: hello[key] for key in ("session_id", "session_epoch")}
                        await launchplane.control({"type": "command", **identity, "command_id": name, "kind": "reply", "text": "Hi"})
                    elif kind == "forget the queue":
                        kept = [line for line in transcript.read_text().splitlines(True) if "queued_command" not in line]
                        transcript.write_text("".join(kept))
                    elif kind == "sent back":
                        await hook(claude, "Stop", last_assistant_message="Not yet", transcript_path=path)
                        append(transcript, stopped(f"stop-{number}", "hook_blocking_error"), said("Rewritten."))
                        await asyncio.sleep(0.5)
                    elif kind == "stop":
                        await hook(claude, "Stop", last_assistant_message="Done", transcript_path=path)
                        append(transcript, stopped(f"stop-{number}"))
                        ends.append((await launchplane.next("turn_complete"))["is_by_nobody"])
        return ends

    async def test_a_timer_a_job_and_another_session_are_nobody(self) -> None:
        for name in ("timer", "session", "job"):
            with self.subTest(name):
                self.assertEqual(await self.ends(("prompt", name), ("stop", "")), [True])
        self.assertEqual(await self.ends(("prompt", "job"), ("prompt", "session"), ("stop", "")), [True])
        for kind in ("recorded later", "recorded just after the end"):
            with self.subTest(kind):
                self.assertEqual(await self.ends((kind, "timer"), ("stop", "")), [True])

    async def test_an_end_that_is_sent_back_belongs_to_the_same_turn(self) -> None:
        for name, expected in (("job", True), ("person", False)):
            with self.subTest(name):
                self.assertEqual(await self.ends(("prompt", name), ("sent back", ""), ("prompt", "job"), ("stop", "")), [expected])

    async def test_whoever_else_starts_or_joins_a_turn_makes_it_theirs(self) -> None:
        for joins in (
            ("prompt", "person"),
            ("prompt", "somebody"),
            ("prompt", "not recorded"),
            ("prompt", "pasted job"),
            ("queued", "human"),
            ("dialog", "approved"),
            ("dialog", "denied"),
            ("chat", "message-1"),
        ):
            with self.subTest(joins):
                self.assertEqual(await self.ends(("prompt", "job"), joins, ("stop", "")), [False])

    async def test_a_turn_that_nothing_was_seen_to_start_proves_nothing(self) -> None:
        self.assertEqual(await self.ends(("stop", "")), [False])

    async def test_a_program_that_starts_in_the_middle_of_a_turn_proves_nothing_about_it(self) -> None:
        turns = (("prompt", "job"), ("stop", ""), ("prompt", "job"), ("stop", ""))
        self.assertEqual(await self.ends(*turns, starts_in_a_turn=True), [False, True])

    async def test_a_person_who_joined_before_an_end_was_sent_back_still_counts(self) -> None:
        turn = (("prompt", "job"), ("queued", "human"), ("sent back", ""), ("forget the queue", ""), ("stop", ""))
        self.assertEqual(await self.ends(*turn), [False])

    async def test_each_turn_counts_by_itself(self) -> None:
        turns = (("prompt", "person"), ("stop", ""), ("prompt", "job"), ("stop", ""), ("chat", "message-1"), ("stop", ""))
        self.assertEqual(await self.ends(*turns), [False, True, False])


def wrote(message: str, *parts: Json, **more: object) -> str:
    """One line for each part, as Claude Code records a message."""
    at = "2027-01-02T15:00:00.000Z"
    return "".join(record(type="assistant", timestamp=at, message={"id": message, "content": [part]}, **more) for part in parts)


TOOL: Json = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}


def text(words: str) -> Json:
    return {"type": "text", "text": words}


class InBetweenTests(unittest.IsolatedAsyncioTestCase):
    async def sent(self, *steps: tuple[str, str], features: tuple[str, ...] = ("in_between",)) -> list[tuple[str, object]]:
        """Everything of a turn that reaches the chat, in order. A step is a hook, or lines for the record."""
        with tempfile.TemporaryDirectory() as directory, patch("launchplane_chat.session.WRITTEN_WITHIN_SECONDS", 0.05):
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text(wrote("m0", text("From an earlier run."), TOOL))
            path = str(transcript)
            async with running_channel(features=list(features)) as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                for kind, value in steps:
                    if kind == "record":
                        append(transcript, value)
                    elif kind == "Stop":
                        await hook(claude, "Stop", last_assistant_message=value, transcript_path=path)
                        append(transcript, stopped("s1"))
                    else:
                        await hook(
                            claude,
                            kind,
                            tool_name="Bash",
                            tool_use_id="toolu_1",
                            prompt="<task-notification/>",
                            transcript_path=path,
                        )
                        await asyncio.sleep(0.15)
                events = []
                while (event := await launchplane.next("in_between", "turn_complete"))["type"] != "turn_complete":
                    events.append((event["message"], event["at"]))
                return [*events, ("END", event["assistant_message"])]

    async def test_what_claude_writes_on_the_way_goes_out_once_and_before_the_end(self) -> None:
        at = datetime(2027, 1, 2, 15, tzinfo=UTC).timestamp()
        got = await self.sent(
            ("UserPromptSubmit", ""),
            ("record", wrote("m1", text("I read the code."), TOOL)),
            ("PreToolUse", ""),
            ("record", wrote("m2", text("The tests run."), TOOL)),
            ("PreToolUse", ""),
            ("record", wrote("m3", text("One last look."), TOOL) + wrote("m4", text("All done."))),
            ("Stop", "All done."),
        )
        self.assertEqual(got, [("I read the code.", at), ("The tests run.", at), ("One last look.", at), ("END", "All done.")])

    async def test_a_helpers_words_and_a_text_without_a_tool_stay_out(self) -> None:
        got = await self.sent(
            ("UserPromptSubmit", ""),
            ("record", wrote("m1", text("A helper says"), TOOL, isSidechain=True) + wrote("m2", text("A rejected end."))),
            ("PreToolUse", ""),
            ("record", wrote("m3", TOOL)),
            ("PreToolUse", ""),
            ("Stop", "Done."),
        )
        self.assertEqual(got, [("END", "Done.")])

    async def test_a_text_waits_for_its_tool_even_when_it_was_looked_at_before(self) -> None:
        got = await self.sent(
            ("UserPromptSubmit", ""),
            ("record", wrote("m1", text("I start it."))),
            ("PreToolUse", ""),
            ("record", wrote("m1", TOOL)),
            ("Stop", "Done."),
        )
        self.assertEqual([words for words, _at in got], ["I start it.", "END"])

    async def test_a_new_conversation_has_no_record_yet_at_its_first_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            async with running_channel(features=["in_between"]) as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                await hook(claude, "UserPromptSubmit", prompt="Go", transcript_path=str(transcript))
                transcript.write_text(wrote("m1", text("The first words."), TOOL))
                await hook(claude, "Stop", last_assistant_message="Done.", transcript_path=str(transcript))
                self.assertEqual((await launchplane.next("in_between"))["message"], "The first words.")

    async def test_a_text_without_a_time_goes_out_without_one(self) -> None:
        line = record(type="assistant", message={"id": "m1", "content": [text("No time."), TOOL]})
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text("")
            async with running_channel(features=["in_between"]) as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                await hook(claude, "UserPromptSubmit", prompt="Go", transcript_path=str(transcript))
                append(transcript, line)
                await hook(claude, "Stop", last_assistant_message="Done.", transcript_path=str(transcript))
                event = await launchplane.next("in_between")
        self.assertEqual((event["message"], "at" in event), ("No time.", False))

    async def test_a_record_that_is_gone_holds_up_no_end(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text("")
            async with running_channel(features=["in_between"]) as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                await hook(claude, "UserPromptSubmit", prompt="Go", transcript_path=str(transcript))
                transcript.unlink()
                await hook(claude, "Stop", last_assistant_message="Done.", transcript_path=str(transcript))
                self.assertEqual((await launchplane.next("turn_complete"))["assistant_message"], "Done.")

    async def test_texts_stay_in_the_record_while_much_waits_to_be_sent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text("")
            path = str(transcript)
            async with aiohttp.ClientSession():
                session = ClaudeSession(ChatConfig("ws://127.0.0.1:1/agent-session/connect", TOKEN, "test"), IDENTITY, AsyncMock())
                session.server_features = frozenset({"in_between"})
                await session.send_what_was_written(path)
                append(transcript, wrote("m1", text("Hello."), TOOL))
                for _ in range(MOST_WAITING + 1):
                    session.publish("notice", message="Waits")
                await session.send_what_was_written(path)
                self.assertNotIn("in_between", [event["type"] for event in session.outbox])
                session.outbox.clear()
                await session.send_what_was_written(path)
                self.assertEqual([event["message"] for event in session.outbox], ["Hello."])

    async def test_a_launchplane_that_shows_none_gets_none(self) -> None:
        got = await self.sent(
            ("UserPromptSubmit", ""), ("record", wrote("m1", text("Hi"), TOOL)), ("Stop", "Done."), features=("routine",)
        )
        self.assertEqual(got, [("END", "Done.")])


class DialogTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_command_approved_in_the_chat_runs_exactly_as_shown(self) -> None:
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            hello = await launchplane.next("hello")
            await tool_call(claude, "Bash", COMMAND, "toolu_1")
            request = open_dialog(claude, "Bash", COMMAND)
            card = await launchplane.next("approval_request")
            acked = await launchplane.control(decision(hello, card["approval_id"], "approved"))
            answer = await hook_answer(claude, request)
            await claude.settle()
            # Any status before the call finishes would retire the answered card on the server.
            early = [launchplane.received.get_nowait()["type"] for _ in range(launchplane.received.qsize())]
            await hook(claude, "PostToolUse", tool_use_id="toolu_1")
            status = await launchplane.next("status_changed")

        self.assertEqual(
            (card["command_text"], card["cwd"], card["reason"], card["call_id"]),
            ("touch notes.txt", "/work/project/sub", "Create notes.txt", "toolu_1"),
        )
        self.assertEqual(acked["type"], "approval_decision_ack")
        self.assertEqual(answer, {"behavior": "allow", "updatedInput": COMMAND})
        self.assertNotIn("status_changed", early)
        self.assertEqual(status["message"], CONTINUING)

    async def test_a_command_shows_every_setting_that_changes_how_it_runs(self) -> None:
        settings = ({"timeout": 600000}, {"run_in_background": True}, {"dangerouslyDisableSandbox": True}, {"new": False})
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            for setting in settings:
                with self.subTest(setting=setting):
                    open_dialog(claude, "Bash", COMMAND | setting)
                    card = await launchplane.next("approval_request")
                    self.assertEqual(json.loads(card["content_text"])["input"], COMMAND | setting)
                    self.assertEqual(card["cwd"], "/work/project/sub")
            open_dialog(claude, "Bash", COMMAND | {"run_in_background": False})
            card = await launchplane.next("approval_request")
            self.assertEqual(card["command_text"], COMMAND["command"])

    async def test_half_a_character_in_a_line_still_leaves_a_line_launchplane_can_read(self) -> None:
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            await hook(claude, "Stop", last_assistant_message="Look: \ud83d")
            line = await launchplane.next("turn_complete")

        self.assertEqual(line["assistant_message"], "Look: ?")

    async def test_a_denial_in_the_chat_denies_the_call(self) -> None:
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            hello = await launchplane.next("hello")
            request = open_dialog(claude, "WebFetch", {"url": "https://example.com", "prompt": "Summarize"})
            card = await launchplane.next("approval_request")
            await launchplane.control(decision(hello, card["approval_id"], "denied"))
            answer = await hook_answer(claude, request)

        # Any other tool shows its whole input.
        self.assertEqual(card["approval_kind"], "tool")
        self.assertEqual(json.loads(card["content_text"])["input"]["url"], "https://example.com")
        self.assertEqual(answer and answer["behavior"], "deny")

    async def test_an_unanswered_worker_dialog_is_denied(self) -> None:
        worker = dataclasses.replace(IDENTITY, kind="spawned")
        with patch("launchplane_chat.session.UNATTENDED_DIALOG_SECONDS", 0.05):
            async with running_channel(identity=worker, features=FEATURES) as (claude, launchplane):
                await claude.initialize()
                hello = await launchplane.next("hello")
                request = open_dialog(claude, "Bash", {"command": "uv run helper.py queue\n--more"})
                card = await launchplane.next("approval_request")
                answer = await hook_answer(claude, request)
                retired = await launchplane.next("approval_resolved")
                notice = await launchplane.next("notice")
                late = await launchplane.control(decision(hello, card["approval_id"], "approved"))

        self.assertEqual(answer, {"behavior": "deny", "message": UNANSWERED})
        self.assertEqual(retired["approval_id"], card["approval_id"])
        self.assertIn("(Bash)", notice["message"])
        self.assertEqual(late["type"], "approval_decision_reject")

    async def test_a_director_dialog_keeps_waiting_for_the_chat(self) -> None:
        with patch("launchplane_chat.session.UNATTENDED_DIALOG_SECONDS", 0.05):
            async with running_channel(features=FEATURES) as (claude, launchplane):
                await claude.initialize()
                hello = await launchplane.next("hello")
                request = open_dialog(claude, "Bash", COMMAND)
                card = await launchplane.next("approval_request")
                await asyncio.sleep(0.2)
                await launchplane.control(decision(hello, card["approval_id"], "approved"))
                answer = await hook_answer(claude, request)

        self.assertEqual(answer, {"behavior": "allow", "updatedInput": COMMAND})

    async def test_questions_are_answered_from_the_chat_by_question_text(self) -> None:
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            hello = await launchplane.next("hello")
            request = open_dialog(claude, "AskUserQuestion", QUESTION)
            card = await launchplane.next("request_user_input")
            answers = {"q0": {"answers": ["Blue"]}, "q1": {"answers": ["S", "L"]}}
            response = {"call_id": card["call_id"], "turn_id": card["turn_id"], "response": {"answers": answers}}
            acked = await launchplane.control(command(hello, "cmd-1", "request_user_input_response", **response))
            answer = await hook_answer(claude, request)

        self.assertEqual([(q["isOther"], q["multiSelect"]) for q in card["questions"]], [(True, False), (False, True)])
        self.assertEqual(acked["type"], "command_ack")
        expected = {**QUESTION, "answers": {"Which color?": "Blue", "Which sizes?": ["S", "L"]}}
        self.assertEqual(answer, {"behavior": "allow", "updatedInput": expected})

    async def test_a_question_dismissed_in_the_chat_is_declined(self) -> None:
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            hello = await launchplane.next("hello")
            request = open_dialog(claude, "AskUserQuestion", QUESTION)
            card = await launchplane.next("request_user_input")
            response = {"call_id": card["call_id"], "turn_id": card["turn_id"], "response": {"answers": {}}}
            await launchplane.control(command(hello, "cmd-1", "request_user_input_response", **response))
            answer = await hook_answer(claude, request)

        self.assertEqual(answer and answer["behavior"], "deny")

    async def test_a_terminal_answer_closes_the_card(self) -> None:
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            hello = await launchplane.next("hello")
            await tool_call(claude, "Bash", COMMAND, "toolu_1")
            request = open_dialog(claude, "Bash", COMMAND)
            card = await launchplane.next("approval_request")
            await hook(claude, "PostToolUse", tool_use_id="toolu_1")
            resolved = await launchplane.next("approval_resolved")
            status = await launchplane.next("status_changed")
            answer = await hook_answer(claude, request)
            late = await launchplane.control(decision(hello, card["approval_id"], "approved"))

        self.assertEqual(resolved["approval_id"], card["approval_id"])
        self.assertEqual(status["message"], CONTINUING)
        self.assertIsNone(answer)
        self.assertEqual(late["type"], "approval_decision_reject")

    async def test_a_rejection_in_the_terminal_refuses_a_later_answer(self) -> None:
        # Rejecting in the terminal interrupts the turn, and no hook reports it; the transcript records the result.
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            append(transcript, said("Creating the file."))
            async with running_channel(features=FEATURES) as (claude, launchplane):
                await claude.initialize()
                hello = await launchplane.next("hello")
                await tool_call(claude, "Bash", COMMAND, "toolu_1")
                request = open_dialog(claude, "Bash", COMMAND, transcript_path=str(transcript))
                card = await launchplane.next("approval_request")
                result = {"type": "tool_result", "tool_use_id": "toolu_1", "content": "The user doesn't want to proceed"}
                append(transcript, record(type="user", message={"role": "user", "content": [result]}))
                refused = await launchplane.control(decision(hello, card["approval_id"], "approved"))
                resolved = await launchplane.next("approval_resolved")
                answer = await hook_answer(claude, request)

        self.assertEqual((refused["type"], refused["reason"]), ("approval_decision_reject", ANSWERED_IN_TERMINAL))
        self.assertEqual(resolved["approval_id"], card["approval_id"])
        self.assertIsNone(answer)

    async def test_what_the_chat_cannot_show_whole_goes_back_to_the_terminal_at_once(self) -> None:
        for features, tool_input in (
            (FEATURES, {"command": "x" * (TEXT_LIMIT + 1)}),
            (FEATURES, {"file_path": "/work/big.txt", "content": "x" * TEXT_LIMIT}),
            (FEATURES, {"command": "echo \ud83d"}),
            (FEATURES, {"file_path": "/work/half.txt", "content": "\ud83d"}),
            # A server that predates tool cards.
            (["command_text", "approval_content"], {"url": "https://example.com"}),
        ):
            with self.subTest(tool_input=str(tool_input)[:40]):
                async with running_channel(features=features) as (claude, launchplane):
                    await claude.initialize()
                    await launchplane.next("hello")
                    tool_name = "Bash" if "command" in tool_input else "Write" if "content" in tool_input else "WebFetch"
                    await tool_call(claude, tool_name, tool_input, "toolu_1")
                    request = open_dialog(claude, tool_name, tool_input)
                    answer = await hook_answer(claude, request)
                    status = await launchplane.next("status_changed")
                    notice = await launchplane.next("notice")
                    await hook(claude, "PostToolUse", tool_use_id="toolu_1")
                    continuing = await launchplane.next("status_changed")

                self.assertEqual((status["message"], notice["message"]), (waiting_message(tool_name),) * 2)
                self.assertIsNone(answer)
                self.assertEqual(continuing["message"], CONTINUING)

    async def test_a_prompt_taken_in_mid_turn_leaves_an_open_card_answerable(self) -> None:
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            hello = await launchplane.next("hello")
            await tool_call(claude, "Bash", COMMAND, "toolu_1")
            request = open_dialog(claude, "Bash", COMMAND)
            card = await launchplane.next("approval_request")
            # A reply from the chat reaches Claude Code while the dialog waits; it fires UserPromptSubmit mid-turn.
            await hook(claude, "UserPromptSubmit", prompt="heads up", prompt_id="prompt-2")
            acked = await launchplane.control(decision(hello, card["approval_id"], "approved"))
            answer = await hook_answer(claude, request)

        self.assertEqual(acked["type"], "approval_decision_ack")
        self.assertEqual(answer, {"behavior": "allow", "updatedInput": COMMAND})

    async def test_a_new_prompt_after_an_unreported_terminal_answer_closes_the_card(self) -> None:
        # The hook call was never canceled, but the transcript holds the call's result.
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            append(transcript, said("Creating the file."))
            async with running_channel(features=FEATURES) as (claude, launchplane):
                await claude.initialize()
                await launchplane.next("hello")
                await tool_call(claude, "Bash", COMMAND, "toolu_1")
                request = open_dialog(claude, "Bash", COMMAND, transcript_path=str(transcript))
                card = await launchplane.next("approval_request")
                result = {"type": "tool_result", "tool_use_id": "toolu_1", "content": "Interrupted by user"}
                append(transcript, record(type="user", message={"role": "user", "content": [result]}))
                await hook(claude, "UserPromptSubmit", prompt="next task", prompt_id="prompt-2")
                resolved = await launchplane.next("approval_resolved")
                status = await launchplane.next("status_changed")
                answer = await hook_answer(claude, request)

        self.assertEqual(resolved["approval_id"], card["approval_id"])
        self.assertEqual(status["message"], "Turn started")
        self.assertIsNone(answer)

    async def test_identical_parallel_calls_keep_their_own_cards(self) -> None:
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            await tool_call(claude, "Bash", COMMAND, "toolu_a")
            await tool_call(claude, "Bash", COMMAND, "toolu_b")
            first, second = open_dialog(claude, "Bash", COMMAND), open_dialog(claude, "Bash", COMMAND)
            cards = [await launchplane.next("approval_request"), await launchplane.next("approval_request")]
            await hook(claude, "PostToolUse", tool_use_id="toolu_a")
            resolved = await launchplane.next("approval_resolved")
            first_answer = await hook_answer(claude, first)
            await hook(claude, "PostToolUse", tool_use_id="toolu_b")
            later = await launchplane.next("approval_resolved")
            second_answer = await hook_answer(claude, second)

        by_call = {card["call_id"]: card["approval_id"] for card in cards}
        self.assertEqual((resolved["approval_id"], later["approval_id"]), (by_call["toolu_a"], by_call["toolu_b"]))
        self.assertEqual((first_answer, second_answer), (None, None))

    async def test_a_finished_call_never_lends_its_id_to_a_later_dialog(self) -> None:
        for finish in ("PostToolUse", "Stop"):
            with self.subTest(finish=finish):
                async with running_channel(features=FEATURES) as (claude, launchplane):
                    await claude.initialize()
                    await launchplane.next("hello")
                    # Allowed without a dialog, then the same call needs one.
                    await tool_call(claude, "Bash", COMMAND, "toolu_old")
                    await hook(claude, finish, tool_use_id="toolu_old", last_assistant_message="Done")
                    await tool_call(claude, "Bash", COMMAND, "toolu_new")
                    open_dialog(claude, "Bash", COMMAND)
                    card = await launchplane.next("approval_request")

                self.assertEqual(card["call_id"], "toolu_new")

    async def test_a_terminal_only_dialog_leaves_an_open_question_answerable(self) -> None:
        # Launchplane retires open question cards on any status change.
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            open_dialog(claude, "AskUserQuestion", QUESTION)
            await launchplane.next("request_user_input")
            open_dialog(claude, "Write", {"file_path": "/work/big.txt", "content": "x" * TEXT_LIMIT})
            following = await launchplane.next("status_changed", "notice")

        self.assertEqual((following["type"], following["message"]), ("notice", waiting_message("Write")))

    async def test_an_older_server_gets_no_multi_select_question(self) -> None:
        older = [feature for feature in FEATURES if feature != "multi_select"]
        single = {"questions": QUESTION["questions"][:1]}
        async with running_channel(features=older) as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            open_dialog(claude, "AskUserQuestion", QUESTION)
            status = await launchplane.next("status_changed", "request_user_input")
            open_dialog(claude, "AskUserQuestion", single)
            card = await launchplane.next("request_user_input")

        self.assertEqual(status["message"], waiting_message("AskUserQuestion"))
        self.assertEqual([q["question"] for q in card["questions"]], ["Which color?"])

    async def test_a_timed_out_hook_hands_the_dialog_back_to_the_terminal(self) -> None:
        async with running_channel(features=FEATURES) as (claude, launchplane):
            await claude.initialize()
            await launchplane.next("hello")
            request = open_dialog(claude, "Bash", COMMAND)
            card = await launchplane.next("approval_request")
            claude.send({"method": "notifications/cancelled", "params": {"requestId": request}})
            resolved = await launchplane.next("approval_resolved")
            status = await launchplane.next("status_changed")
            leftover = await claude.settle()
            await hook(claude, "UserPromptSubmit", prompt="Next task")
            next_turn = await launchplane.next("status_changed")

        self.assertEqual(resolved["approval_id"], card["approval_id"])
        self.assertEqual(status["message"], waiting_message("Bash"))
        # The abandoned dialog does not hold the next prompt in its turn.
        self.assertEqual(next_turn["message"], "Turn started")
        # A cancelled request gets no response.
        self.assertFalse(any(message.get("id") == request for message in leftover))


class ReplyDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_reply_during_a_turn_reaches_claude_at_once(self) -> None:
        async with running_channel() as (claude, launchplane):
            await claude.initialize()
            hello = await launchplane.next("hello")
            await hook(claude, "UserPromptSubmit", prompt="Long task")
            acked = await launchplane.control(command(hello, "cmd-1", "reply", text="then do this"))
            delivered = await claude.notification(CHANNEL)

        self.assertEqual((acked["type"], delivered["content"]), ("command_ack", "then do this"))


class LaunchTests(unittest.TestCase):
    def test_the_nearest_claude_command_line_decides_whether_the_channel_loaded(self) -> None:
        own = "/Users/me/.local/share/uv/tools/launchplane-blue/bin/python /Users/me/.local/bin/launchplane-blue-claude-channel"
        flagged = "claude --allow-dangerously-skip-permissions --dangerously-load-development-channels plugin:chat@launchplane"
        cases = {
            "launched with the flag": ([own, flagged, "-zsh"], True),
            "launched as an approved channel": ([own, "claude --model opus --channels plugin:chat@launchplane", "-zsh"], True),
            "approved channel written with =": ([own, "claude --channels=server:x,plugin:chat@launchplane"], True),
            "dui named only in other text": ([own, "claude --channels server:other --append-system-prompt plugin:chat"], False),
            "dui named only in the prompt": ([own, "claude --channels server:other -- use plugin:chat@launchplane"], False),
            "a different plugin with the same prefix": ([own, "claude --channels plugin:chatx@launchplane-blue"], False),
            "launched without it": ([own, "claude --allow-dangerously-skip-permissions", "-zsh"], False),
            "flag for another channel only": ([own, "claude --dangerously-load-development-channels server:other"], False),
            "background session claimed from the daemon": ([own, "claude bg-spare --bg-spare /tmp/x.sock"], None),
            "no Claude Code process found": ([own, "-zsh"], None),
        }
        for case, (lines, expected) in cases.items():
            with self.subTest(case):
                self.assertIs(loaded_as_channel(lines), expected)
