import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PosixPath, PurePosixPath
from typing import Final
from uuid import UUID

PRODUCT: Final = "launchplane"
LANE: Final = "testing"
ADDRESS: Final = "control"
ROOT: Final = PosixPath("/run/launchplane-self")
HEALTH_PATH: Final = "/launchplane/build"
DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")
ROUTE_FILE: Final = "control.yml"


def is_control(product: str, lane: str) -> bool:
    return (product, lane) == (PRODUCT, LANE)


def build_name(build: str) -> str:
    if not DIGEST.fullmatch(build):
        raise ValueError("A control build must be an exact SHA-256 image ID.")
    return build[7:]


def backup_name(generation: str, build: str) -> str:
    name = str(UUID(generation))
    return f"{name}.{build_name(build)}"


# noinspection HttpUrlsUsage
def private_web_url(host: str) -> str:
    return f"http://{host}:8069"


def route_text(web: str, generation: str, attempt: int) -> str:
    router = {"rule": "PathPrefix(`/`)", "entryPoints": ["web"], "service": ADDRESS}
    target = {"loadBalancer": {"servers": [{"url": private_web_url(web)}]}}
    routes = {"http": {"routers": {ADDRESS: router}, "services": {ADDRESS: target}}}
    return f"# {generation} {attempt}\n{json.dumps(routes)}"


def route_file() -> PurePosixPath:
    return ROOT / "gate" / "routes" / ROUTE_FILE


def web_name(generation: str) -> str:
    return f"lp-web-{UUID(generation).hex}"


@dataclass(frozen=True)
class ControlRoute:
    generation: str
    attempt: int
    web: str
    text: str
    written_at: datetime


def read_route(path: Path) -> ControlRoute:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as stream:
        text = stream.read()
        written_at = datetime.fromtimestamp(os.fstat(stream.fileno()).st_mtime, UTC)
    stamp, body = text.split("\n", 1)
    prefix, generation, attempt = stamp.split()
    web = web_name(generation)
    target = json.loads(body)["http"]["services"][ADDRESS]["loadBalancer"]["servers"][0]["url"]
    if prefix != "#" or target != private_web_url(web):
        raise ValueError("The control route and its release stamp disagree.")
    return ControlRoute(generation, int(attempt), web, text, written_at)
