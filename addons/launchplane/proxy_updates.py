import logging
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from os import environ
from threading import Event
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from docker.models.containers import Container
from odoo import api
from odoo.exceptions import UserError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID

from launchplane.act import Lanes
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import NO_REPLY, ContainerHostError, attempting
from launchplane.down_alert import EASTERN, Outcome, post_notice
from launchplane.instance import lane_at_address
from launchplane.job_egress import TRAEFIK_IMAGE
from launchplane.proxy import PROXY_NAME, ProxyError, TraefikProxy
from launchplane.proxy_swap import (
    FAILED,
    SwapFailed,
    failed_proxy,
    is_current,
    proxy_version,
    read_answers,
    replace_proxy,
    runs_as,
    settle,
    wanted_proxy,
)
from launchplane.record import Gate, RecordError

from .boundary import process_secrets
from .decisions import Question
from .home import read_alert_webhook
from .hosts import Host, HostRecord, waiting_hosts
from .placement import host_is_live
from .requests import records
from .store import RequestStore

NIGHT_HOURS = range(2, 5)
TRIED_FOR = timedelta(days=1)
YES = "Yes, at night"
# Whoever replaces a proxy holds this lock. Without it, housekeeping takes the swap for one that was cut off and undoes it.
PROXY_TURN = (3, 4)
UNREAD = (ContainerHostError, ProxyError, RecordError, *NO_REPLY)
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Server:
    target: Host
    host: ContainerHost
    live: bool
    # Whether its proxy is the one this Launchplane makes, and since when.
    current: bool
    since: datetime
    carries_sites: bool
    # A proxy as this Launchplane makes it that was tried here and went back.
    failed: Container | None


def read_server(env: api.Environment, target: Host, host: ContainerHost) -> Server | None:
    settle(host)
    with attempting("Reading the proxy", host.address):
        running, failed = host.find_container(PROXY_NAME), failed_proxy(host)
        if running is None or running.status != "running":
            return None
        wanted = wanted_proxy(running)
        return Server(
            target,
            host,
            live=host_is_live(env, records(env, HostRecord).browse([target.id] if target.id else []), host),
            current=is_current(running),
            since=datetime.fromisoformat(running.attrs["State"]["StartedAt"]),
            carries_sites=bool(TraefikProxy(host).read_folder()),
            failed=failed if failed is not None and runs_as(failed, wanted) else None,
        )


def is_night(now: datetime) -> bool:
    return now.astimezone(ZoneInfo(EASTERN)).hour in NIGHT_HOURS


# Test servers come first, and a live one waits until the same proxy has carried sites on one of them for a day. A server
# where it failed keeps the old one until there is another to try.
def due_servers(servers: list[Server], now: datetime) -> Iterator[Server]:
    behind = [server for server in servers if not server.current and server.failed is None]
    yield from (server for server in behind if not server.live)
    tried = [server for server in servers if server.current and not server.live and server.carries_sites]
    if any(server.since <= now - TRIED_FOR for server in tried):
        yield from (server for server in behind if server.live)


# Asked once for each server, before its first update.
def is_agreed(env: api.Environment, name: str) -> bool:
    step = f"Proxy on {name}"
    questions = records(env, Question)
    if asked := questions.search([("step", "=", step)], order="id desc", limit=1):
        return asked["current_id"]["reading"] == YES and not asked["replaced_by_id"]
    questions.create(
        [
            {
                "step": step,
                "subject": f"May {name} get its proxy updates by itself at night?",
                "why": (
                    f"The proxy is the door visitors come through. Traefik {proxy_version(TRAEFIK_IMAGE)} has run on a test "
                    "server for a day. An update takes a second or two. If an address then doesn't answer, the old proxy "
                    "comes back by itself and you get a message."
                ),
                "choices": [
                    {
                        "label": YES,
                        "outcome": "Updates run between 2:00 and 5:00 AM ET. A big new version of Traefik still waits for you.",
                        "recommended": True,
                        "reason": "This is how the server gets the proxy's security fixes.",
                    },
                    {"label": "Not yet", "outcome": "This server keeps the proxy it has until you change this answer."},
                ],
                "senior": "The first update on a server is the one to watch. It was tried on test servers, not on this one.",
            }
        ]
    )
    return False


# False while anything works on the server, or while a live site there has an address that doesn't answer: nobody could
# tell then what the update did to it. The lanes are held meanwhile, so no release starts in between.
def update_server(registry: Registry, server: Server) -> bool:
    target, host = server.target, server.host
    store = RequestStore(registry, Gate(host), host_id=target.id, default=target.is_default)
    proxy = TraefikProxy(host, attached_address=None if target.is_default else target.address)
    lanes = Lanes(host, proxy, store.product)
    # A slow download holds no lane up.
    host.images.ensure(TRAEFIK_IMAGE)
    with ExitStack() as turns:
        for lane in filter(None, map(lane_at_address, proxy.read().written)):
            if turns.enter_context(store.turn(*lane)) is None:
                return False
        if store.working():
            return False
        before = read_answers(proxy, lanes)
        if server.live and before.bad:
            _logger.warning("The proxy on %s waits for %s to answer.", target.name, ", ".join(sorted(before.bad)))
            return False
        replace_proxy(host, before, lambda: read_answers(proxy, lanes))
    _logger.info("The proxy on %s was updated to %s.", target.name, TRAEFIK_IMAGE)
    return True


# The failed proxy gets its last name once the message is out, so a message that can't be sent is tried again.
def tell_failure(registry: Registry, target: Host, failed: Container) -> None:
    if failed.name == FAILED or not (webhook := read_alert_webhook(registry)):
        return
    origin = environ.get("LAUNCHPLANE_NOTICE_ORIGIN", "")
    link = urljoin(origin, f"/odoo/launchplane-hosts/{target.id}") if origin else ""
    message = (
        f"The proxy update to Traefik {proxy_version(TRAEFIK_IMAGE)} didn't work on {target.name}, so the old proxy is back. "
        "This server keeps it until the next version. Needs an agent."
    )
    if post_notice(webhook, target.name, Outcome.STUCK, link=link, message=message):
        with attempting("Marking the failed proxy", target.address):
            failed.rename(FAILED)
    else:
        _logger.warning("Could not deliver the failed proxy notice for %s. Housekeeping will retry.", target.name)


def update_one(registry: Registry, env: api.Environment, servers: list[Server], now: datetime) -> None:
    for server in due_servers(servers, now):
        if server.live and not is_agreed(env, server.target.name):
            continue
        if not is_night(now):
            continue
        try:
            if update_server(registry, server):
                return
        except SwapFailed as failure:
            _logger.warning("The proxy update on %s went back: %s", server.target.name, failure)
            return
        except UNREAD as error:
            _logger.warning("Could not update the proxy on %s: %s", server.target.name, error)


def update_proxies(registry: Registry, stopped: Event, now: datetime, warned: set[int]) -> None:
    if environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1":
        return
    with ExitStack() as connections, registry.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", PROXY_TURN)  # pyright: ignore[reportUnknownMemberType]
        if cursor.fetchone() != (True,):
            return
        env = api.Environment(cursor, SUPERUSER_ID, {})
        servers: list[Server] = []
        for target in waiting_hosts(env, set(), warned):
            if stopped.is_set():
                return
            try:
                host = target.connect(process_secrets)
                connections.callback(host.close)
                if (server := read_server(env, target, host)) is None:
                    continue
                servers.append(server)
                if server.failed is not None:
                    tell_failure(registry, target, server.failed)
            except UNREAD as error:
                _logger.info("Could not look at the proxy on %s: %s", target.name, error)
        try:
            update_one(registry, env, servers, now.astimezone(UTC))
        except UserError as error:
            _logger.warning("Could not ask for a proxy update: %s", error)
