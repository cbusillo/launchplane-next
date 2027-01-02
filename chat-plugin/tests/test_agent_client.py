"""The shared session client's outbox, against a stand-in agent-session server."""

from __future__ import annotations

import asyncio
import socket
import unittest
from dataclasses import dataclass
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from launchplane_chat.agent_client import OUTBOX_LIMIT, AgentSessionClient, Json, Rejected, bridge_http_session
from tests.fakes import TOKEN, FakeLaunchplane


@dataclass(frozen=True)
class Connection:
    server_url: str
    token: str = TOKEN
    host_label: str = "test"
    heartbeat_seconds: float = 30
    reconnect_seconds: float = 0.05
    hello_timeout_seconds: float = 5


class DroppingClient(AgentSessionClient):
    """A client whose connection breaks while it sends the first turn_complete."""

    def __init__(self, config: Connection) -> None:
        super().__init__(config, "session-1")
        self.dropped = False

    def hello(self, *, first: bool) -> Json:
        return self.event("hello")

    async def send(self, websocket: aiohttp.ClientWebSocketResponse, message: Json) -> None:
        if message["type"] == "turn_complete" and not self.dropped:
            self.dropped = True
            raise ConnectionResetError("connection reset while sending")
        await super().send(websocket, message)


class FloodingClient(AgentSessionClient):
    """A client that queues a full outbox while its first event is still being sent."""

    def __init__(self, config: Connection) -> None:
        super().__init__(config, "session-1")
        self.flooded = False

    def hello(self, *, first: bool) -> Json:
        return self.event("hello")

    async def send(self, websocket: aiohttp.ClientWebSocketResponse, message: Json) -> None:
        if message["type"] == "status_changed" and not self.flooded:
            self.flooded = True
            for number in range(OUTBOX_LIMIT):
                self.publish("assistant_message", text=str(number))
        await super().send(websocket, message)


async def served(launchplane: FakeLaunchplane) -> TestServer:
    app = web.Application()
    app.router.add_get("/agent-session/connect", launchplane.connect)
    return TestServer(app, host="127.0.0.1")


class OutboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_replies_stay_ordered_during_a_slow_one_that_fails_while_pause_works(self) -> None:
        launchplane = FakeLaunchplane()
        reading, release = asyncio.Event(), asyncio.Event()

        sent = []

        async def native(message: Json) -> None:
            sent.append(message["command_id"])
            if message["command_id"] == "answer":
                reading.set()
                await release.wait()
                raise LookupError("Native subscription failed after sending")

        async with await served(launchplane) as server, aiohttp.ClientSession() as http:
            client = DroppingClient(Connection(f"ws://127.0.0.1:{server.port}/agent-session/connect"))
            with patch.object(client, "run_command", side_effect=native):
                running = asyncio.create_task(client.run(http))
                try:
                    await launchplane.next("hello")
                    await launchplane.sockets[-1].send_json({**client.event("command"), "kind": "reply", "command_id": "answer"})
                    await asyncio.wait_for(reading.wait(), 5)
                    await launchplane.sockets[-1].send_json({**client.event("command"), "kind": "reply", "command_id": "followup"})
                    pause = await launchplane.control(
                        {**client.event("command"), "kind": "pause_current_turn", "command_id": "pause"}
                    )
                    self.assertEqual(pause["command_id"], "pause")
                    self.assertEqual(sent, ["answer", "pause"])
                    await launchplane.sockets[-1].close()
                    await launchplane.next("hello")
                    release.set()
                    rejected = await launchplane.next("command_reject")
                    self.assertTrue(rejected["delivery_unconfirmed"])
                    self.assertEqual((await launchplane.next("command_ack"))["command_id"], "followup")
                    duplicate = await launchplane.control({**client.event("command"), "kind": "reply", "command_id": "answer"})
                    self.assertEqual(duplicate, rejected)
                    self.assertEqual(sent, ["answer", "pause", "followup"])
                finally:
                    release.set()
                    await client.stop()
                    await asyncio.wait_for(running, 5)

    async def test_a_failure_is_uncertain_but_a_refusal_is_definite(self) -> None:
        for error, uncertain in ((OSError(), True), (Rejected("No."), False)):
            with self.subTest(error=type(error).__name__):
                client = AgentSessionClient(Connection("unused"), "session-1")
                command = {**client.event("command"), "command_id": "answer", "kind": "reply", "text": "yes"}
                with patch.object(client, "run_command", new_callable=AsyncMock, side_effect=error):
                    response = await client.handle_control(command)
                assert response is not None
                self.assertEqual(bool(response.get("delivery_unconfirmed")), uncertain)

    async def test_an_event_whose_send_fails_is_delivered_after_the_reconnect(self) -> None:
        launchplane = FakeLaunchplane()
        async with await served(launchplane) as server, aiohttp.ClientSession() as http:
            client = DroppingClient(Connection(f"ws://127.0.0.1:{server.port}/agent-session/connect"))
            running = asyncio.create_task(client.run(http))
            try:
                await launchplane.next("hello")
                client.publish("turn_complete", assistant_message="The final answer")
                await launchplane.next("hello")  # The broken send ended the connection; the client reconnected.
                delivered = await launchplane.next("turn_complete")
            finally:
                await client.stop()
                await asyncio.wait_for(running, 5)

        self.assertTrue(client.dropped)
        self.assertEqual(delivered["assistant_message"], "The final answer")

    async def test_events_queued_during_a_send_that_overflows_the_outbox_are_all_delivered(self) -> None:
        launchplane = FakeLaunchplane()
        async with await served(launchplane) as server, aiohttp.ClientSession() as http:
            client = FloodingClient(Connection(f"ws://127.0.0.1:{server.port}/agent-session/connect"))
            running = asyncio.create_task(client.run(http))
            try:
                await launchplane.next("hello")
                client.publish("status_changed", message="Working")
                await launchplane.next("status_changed")
                texts = [(await launchplane.next("assistant_message"))["text"] for _ in range(OUTBOX_LIMIT)]
            finally:
                await client.stop()
                await asyncio.wait_for(running, 5)

        self.assertEqual(texts, [str(number) for number in range(OUTBOX_LIMIT)])


class HelloTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconnecting_resolves_the_bot_hostname_again(self) -> None:
        launchplane = FakeLaunchplane()
        hostname = "bot.example.test"
        loop = asyncio.get_running_loop()
        async with await served(launchplane) as server, bridge_http_session() as http:
            port = server.port
            addresses = await loop.getaddrinfo(server.host, port, type=socket.SOCK_STREAM)
            client = DroppingClient(Connection(f"ws://{hostname}:{port}/agent-session/connect"))
            with patch.object(loop, "getaddrinfo", return_value=addresses) as resolve:
                running = asyncio.create_task(client.run(http))
                try:
                    await launchplane.next("hello")
                    await launchplane.sockets[0].close()
                    await launchplane.next("hello")
                finally:
                    await client.stop()
                    await asyncio.wait_for(running, 5)

        self.assertEqual([lookup.args[:2] for lookup in resolve.await_args_list], [(hostname, port)] * 2)

    async def test_the_reason_launchplane_refuses_a_session_is_logged(self) -> None:
        async def refuse(request: web.Request) -> web.WebSocketResponse:
            websocket = web.WebSocketResponse()
            await websocket.prepare(request)
            await websocket.receive_json()
            await websocket.close(message=b"unable to attach chat")
            return websocket

        app = web.Application()
        app.router.add_get("/agent-session/connect", refuse)
        async with TestServer(app, host="127.0.0.1") as server, aiohttp.ClientSession() as http:
            client = DroppingClient(Connection(f"ws://127.0.0.1:{server.port}/agent-session/connect"))
            with self.assertLogs("launchplane_chat.agent_client", "WARNING") as logs:
                running = asyncio.create_task(client.run(http))
                try:
                    while not logs.output:
                        await asyncio.sleep(0.01)
                finally:
                    await client.stop()
                    await asyncio.wait_for(running, 5)

        self.assertIn("unable to attach chat", logs.output[0])
