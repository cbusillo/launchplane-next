"""Entry point Claude Code starts over stdio, once per session, from the chat plugin."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from contextlib import suppress
from importlib.metadata import version
from pathlib import Path

from launchplane_chat.agent_client import bridge_http_session
from launchplane_chat.mcp import LINE_LIMIT, ChannelServer, Json, Output
from launchplane_chat.session import HOOK_TOOL, ClaudeSession, Identity
from launchplane_chat.config import ChatConfig, load_config

logger = logging.getLogger(__name__)

INSTRUCTIONS = (
    'Messages in <channel source="..." command_id="..."> tags come from the owner of this session. They typed them in '
    "their chat that mirrors this session, so treat each one exactly like a prompt typed in this terminal. "
    "Your answer reaches that chat when the turn ends; there is no reply tool, so answer normally. "
    "Never call chat_hook_event: it belongs to this plugin's hooks."
)


async def ignore_hook(_arguments: Json, _meta: Json) -> str:
    return ""


async def serve(config: ChatConfig | None, identity: Identity | None) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=LINE_LIMIT)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    transport, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout)
    await run_channel(reader, asyncio.StreamWriter(transport, protocol, reader, loop), config, identity)


async def run_channel(
    reader: asyncio.StreamReader,
    output: Output,
    config: ChatConfig | None,
    identity: Identity | None,
) -> None:
    server = ChannelServer(reader, output, name="chat", version=version("launchplane-chat"), instructions=INSTRUCTIONS)
    if config is None or identity is None:
        # The plugin's hooks still call their tool; answer them quietly rather than fail every hook.
        server.add_tool(HOOK_TOOL, ignore_hook)
        await server.serve()
        return
    session = ClaudeSession(config, identity, server.notify)
    server.add_tool(HOOK_TOOL, session.on_hook_call)
    async with bridge_http_session() as http:
        mirror = asyncio.create_task(session.run(http), name="claude-channel-session")
        try:
            # Claude Code closes stdin when the session ends (/exit); session_end closes the thread now.
            await server.serve()
        finally:
            await session.end()
            mirror.cancel()
            await asyncio.gather(mirror, return_exceptions=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Claude Code channel that mirrors this session into Launchplane.")
    parser.add_argument("--version", action="version", version=version("launchplane-chat"))
    parser.add_argument(
        "--config",
        type=Path,
        default=os.environ.get("LAUNCHPLANE_CHAT_CONFIG"),
        help="TOML file with server_url and token_file. Without one, this session stays out of the chat.",
    )
    args = parser.parse_args()
    # stdout carries the MCP protocol; Claude Code keeps stderr in its MCP logs.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logger.info("Chat client %s", version("launchplane-chat"))
    config: ChatConfig | None = None
    identity = Identity.from_environment()
    if identity is None:
        logger.warning("CLAUDE_CODE_SESSION_ID is not set; not mirroring this session")
    elif args.config is not None:
        try:
            config = load_config(args.config)
        except (OSError, ValueError) as exc:
            # Keep answering MCP so Claude Code does not report a failed server; there is just no mirror.
            logger.error("claude channel config error, not mirroring this session: %s", exc)
    with suppress(KeyboardInterrupt):
        asyncio.run(serve(config, identity))


if __name__ == "__main__":
    main()
