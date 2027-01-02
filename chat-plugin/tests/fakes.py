"""A stand-in for the deployed agent-session server, for tests of the local bridges."""

from __future__ import annotations

import asyncio
from typing import Any

from aiohttp import web

Json = dict[str, Any]
TOKEN = "test-token"
RESPONSES = ("command_ack", "command_reject", "approval_decision_ack", "approval_decision_reject")


class FakeLaunchplane:
    """Stands in for the deployed agent-session server: acks hello and records events."""

    def __init__(self, features: list[str] | None = None) -> None:
        # None acknowledges like a server that predates hello_ack features.
        self.features = features
        self.received: asyncio.Queue[Json] = asyncio.Queue()
        self.sockets: list[web.WebSocketResponse] = []
        self.session_sockets: dict[str, web.WebSocketResponse] = {}
        # Pictures handed over, and the answers to give first instead of taking them.
        self.pictures: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        self.refusals: list[int] = []
        self.confirms = "event_receipts" in (features or [])

    async def connect(self, request: web.Request) -> web.WebSocketResponse:
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            raise web.HTTPUnauthorized()
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        self.sockets.append(websocket)
        async for frame in websocket:
            message = frame.json()
            if message["type"] == "hello":
                self.session_sockets[message["session_id"]] = websocket
                ack: Json = {"type": "hello_ack", "thread_id": 1}
                await websocket.send_json(ack if self.features is None else {**ack, "features": self.features})
            if message["type"] != "heartbeat":
                await self.received.put(message)
            if self.confirms and "event_seq" in message:
                keys = ("session_id", "session_epoch", "event_seq")
                await websocket.send_json({"type": "event_ack", **{key: message[key] for key in keys}})
        return websocket

    async def take_picture(self, request: web.Request) -> web.Response:
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            raise web.HTTPUnauthorized()
        content = await request.read()
        if self.refusals:
            return web.Response(status=self.refusals.pop(0))
        await self.pictures.put((request.path, content))
        return web.json_response({"shown": True})

    async def close(self) -> None:
        for websocket in self.sockets:
            await websocket.close()

    async def next(self, *kinds: str, timeout: float = 5) -> Json:
        while True:
            message = await asyncio.wait_for(self.received.get(), timeout=timeout)
            if not kinds or message["type"] in kinds:
                return message

    async def control(self, message: Json) -> Json:
        websocket = self.session_sockets.get(str(message.get("session_id")), self.sockets[-1])
        await websocket.send_json(message)
        deferred = []
        try:
            while True:
                event = await self.next()
                if event["type"] in RESPONSES:
                    return event
                deferred.append(event)
        finally:
            for event in deferred:
                self.received.put_nowait(event)
