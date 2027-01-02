from __future__ import annotations

import ipaddress
import socket
import stat
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

# Each key's TOML type. A quoted "false" is a string, not a boolean, so it is rejected, not truthy.
FIELD_TYPES: dict[str, tuple[type, ...]] = {
    "server_url": (str,),
    "token_file": (str,),
    "host_label": (str,),
    "allow_insecure_ws": (bool,),
    "hello_timeout_seconds": (int, float),
}
TYPE_NAMES = {(str,): "a string", (bool,): "true or false", (int, float): "a number"}


@dataclass(frozen=True, slots=True)
class ChatConfig:
    server_url: str
    token: str
    host_label: str
    heartbeat_seconds: float = 30
    reconnect_seconds: float = 5
    # How long to wait for hello_ack. Attaching after a Discord Blue restart can take minutes while every session
    # reattaches at once; giving up early only queues another attach behind the ones still running.
    hello_timeout_seconds: float = 300


def validate_server_url(url: str, *, allow_insecure_ws: bool) -> None:
    parsed = urlsplit(url)
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path != "/agent-session/connect":
        raise ValueError("server_url must be a credential-free agent-session endpoint URL without query or fragment")
    if not parsed.hostname:
        raise ValueError("server_url needs a host")
    if parsed.scheme == "wss":
        return
    try:
        loopback = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        loopback = False
    if parsed.scheme != "ws" or not (loopback or allow_insecure_ws):
        raise ValueError("server_url must use wss; ws needs a loopback address or allow_insecure_ws on a trusted private network")


def read_token(token_file: str) -> str:
    path = Path(token_file).expanduser()
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ValueError("token_file must not be readable by other users")
    return path.read_text().strip()


def check_types(raw: dict[str, object]) -> None:
    if unknown := sorted(set(raw) - set(FIELD_TYPES)):
        raise ValueError(f"unknown config keys: {', '.join(unknown)}")
    for key, value in raw.items():
        if type(value) not in (expected := FIELD_TYPES[key]):
            raise ValueError(f"{key} must be {TYPE_NAMES[expected]}, not {type(value).__name__}")
    if "hello_timeout_seconds" in raw and not cast(float, raw["hello_timeout_seconds"]) > 0:
        raise ValueError("hello_timeout_seconds must be positive")


def load_config(path: Path) -> ChatConfig:
    raw = tomllib.loads(path.expanduser().read_text())
    check_types(raw)
    server_url = str(raw.get("server_url") or "")
    validate_server_url(server_url, allow_insecure_ws=raw.get("allow_insecure_ws", False) is True)
    if not (token := read_token(str(raw["token_file"])) if "token_file" in raw else ""):
        raise ValueError("token_file must name a file with the key")
    config = ChatConfig(
        server_url=server_url,
        token=token,
        host_label=str(raw.get("host_label") or f"Claude Code on {socket.gethostname().split('.')[0]}"),
    )
    if "hello_timeout_seconds" in raw:
        config = replace(config, hello_timeout_seconds=float(cast(float, raw["hello_timeout_seconds"])))
    return config
