"""The program as Claude Code starts it."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer

from tests.fakes import TOKEN, FakeLaunchplane


@asynccontextmanager
async def started(**said: str) -> AsyncIterator[tuple[asyncio.subprocess.Process, FakeLaunchplane]]:
    """Runs the program with a settings file, which it finds only through the variable said to name it."""
    server = FakeLaunchplane()
    app = web.Application()
    app.router.add_get("/agent-session/connect", server.connect)
    with tempfile.TemporaryDirectory() as folder:
        async with TestServer(app, host="127.0.0.1") as running:
            key, settings = Path(folder, "key"), Path(folder, "chat.toml")
            key.write_text(TOKEN)
            key.chmod(0o600)
            settings.write_text(f'server_url = "ws://127.0.0.1:{running.port}/agent-session/connect"\ntoken_file = "{key}"\n')
            clean = {name: value for name, value in os.environ.items() if not name.startswith(("DISCORD_BLUE_", "LAUNCHPLANE_"))}
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "launchplane_chat",
                env=clean | {"CLAUDE_CODE_SESSION_ID": "s-1"} | {name: value.format(settings) for name, value in said.items()},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                yield process, server
            finally:
                assert process.stdin is not None
                process.stdin.close()
                await asyncio.wait_for(process.wait(), 10)


async def answers(process: asyncio.subprocess.Process) -> bool:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n')
    return b'"result"' in await asyncio.wait_for(process.stdout.readline(), 10)


class StartTests(unittest.IsolatedAsyncioTestCase):
    async def test_it_connects_with_its_own_settings_and_says_who_started_the_session(self) -> None:
        for label, kind in (("director", "director"), ("spawned", "spawned"), ("", "unknown")):
            with self.subTest(label=label):
                async with started(LAUNCHPLANE_CHAT_CONFIG="{}", DISCORD_BLUE_SESSION_KIND=label) as (process, server):
                    self.assertTrue(await answers(process))
                    self.assertEqual((await server.next("hello"))["session_kind"], kind)

    async def test_beside_discord_blues_program_it_stays_silent_unless_it_is_the_one_told_where_to_connect(self) -> None:
        async with started(DISCORD_BLUE_CHANNEL_CONFIG="{}", DISCORD_BLUE_SESSION_KIND="director") as (process, server):
            self.assertTrue(await answers(process))
            await asyncio.sleep(0.5)
            self.assertEqual(server.sockets, [])
