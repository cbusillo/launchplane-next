import asyncio
import json
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from html.parser import HTMLParser
from importlib.resources import files
from ipaddress import IPv4Address
from math import ceil
from pathlib import PurePosixPath
from typing import Final, Literal, Protocol, Self, cast
from urllib.parse import SplitResult, parse_qs, quote, urljoin, urlsplit, urlunsplit

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout, CookieJar, TCPConnector
from pydantic import AliasPath, BaseModel, ConfigDict, Field, ValidationError

from launchplane.container_host import AddressCheck, ContainerHost, FileRead, HelperContainer, RunCheck
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.docker_answers import CommandResult, ContainerHostError, InventoryDeadline, observing
from launchplane.gate import Answer, Gate
from launchplane.instance import (
    BACK_SOON,
    DEFAULT_HTTP_PORT,
    DNS_NAME,
    LANE_DOMAIN,
    LANE_NETWORK,
    PREVIEW,
    Conflicting,
    LoadedRoute,
    PageFailure,
    PageState,
    ProxySeen,
    RouteStatus,
    Unread,
    WrittenRoute,
    events_port_for,
    is_routine_lane,
    lane_at_address,
)
from launchplane.job_egress import TRAEFIK_IMAGE

PROXY_NAME: Final = "launchplane-proxy"
PROXY_UPLINK: Final = "launchplane-proxy-outside"
# The routes the proxy loads and the gate's folder lie beside each other in the one volume: the gate renames within one
# file system, and a reading of the routes carries nothing the gate keeps.
VOLUME_FOLDER: Final = PurePosixPath("/etc/traefik/launchplane")
ROUTES_FOLDER: Final = VOLUME_FOLDER / "routes"
ENTRY_POINT: Final = "web"
LOOPBACK: Final = "traefik"
EVENTS_SUFFIX: Final = "-events"
# A bot's production lane can also be reached from outside on its own port, by the source addresses its product names.
BRIDGE: Final = "bridge"
BRIDGE_PORT: Final = 8787
BRIDGE_SUFFIX: Final = "-bridge"
BRIDGE_RULE: Final = "PathPrefix(`/`)"
PROBE_SUFFIX: Final = "-probe"
PRODUCT_HTTPS_PORT: Final = 443
PROBE_HEADER: Final = "X-Launchplane-Probe"
CONTROL_HEALTH_PATH: Final = "/web/health"
SESSION_PATH: Final = "/agent-session/connect"
PREVIEW_ACCESS_LOG: Final = [
    "--accesslog=true",
    "--accesslog.format=json",
    "--accesslog.fields.defaultmode=drop",
    "--accesslog.fields.headers.defaultmode=drop",
    "--accesslog.fields.names.StartUTC=keep",
    "--accesslog.fields.names.RequestHost=keep",
    f"--accesslog.fields.headers.names.{PROBE_HEADER}=keep",
    f"--entrypoints.{ENTRY_POINT}.observability.accessLogs=false",
]
# An outside door reaches a server from a private network and writes its visitor's address last, where Odoo reads it.
DOORS_WORD: Final = [
    f"--entrypoints.{ENTRY_POINT}.forwardedheaders.trustedips=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16",
    f"--entrypoints.{ENTRY_POINT}.forwardedheaders.notappendxforwardedfor=true",
]
# Some web servers read X_Forwarded_For as X-Forwarded-For. No name with an underscore reaches a site.
OWN_HEADERS: Final = "--global.aliasheadersstrategy=delete"
# Traefik watches no folder that is missing when it starts, and a new volume has none.
ROUTES_FOLDER_THEN_TRAEFIK: Final = ["sh", "-c", f'mkdir -p {ROUTES_FOLDER} && exec traefik "$@"', "sh"]
PROXY: Final = HelperContainer(
    container=PROXY_NAME,
    image=TRAEFIK_IMAGE,
    command=[
        *ROUTES_FOLDER_THEN_TRAEFIK,
        f"--entrypoints.{ENTRY_POINT}.address=:{PRODUCT_HTTPS_PORT}",
        f"--entrypoints.{ENTRY_POINT}.http.tls=true",
        *DOORS_WORD,
        OWN_HEADERS,
        f"--entrypoints.{LOOPBACK}.address=127.0.0.1:8080",
        f"--entrypoints.{BRIDGE}.address=:{BRIDGE_PORT}",
        f"--entrypoints.{BRIDGE}.observability.accessLogs=false",
        "--api.insecure=true",
        f"--providers.file.directory={ROUTES_FOLDER}",
        "--providers.file.watch=true",
        *PREVIEW_ACCESS_LOG,
    ],
    # Docker gives any IPv6 caller its own private address, so one from the internet would pass for a door.
    ports={PRODUCT_HTTPS_PORT: ("0.0.0.0", PRODUCT_HTTPS_PORT), BRIDGE_PORT: BRIDGE_PORT},  # noqa: S104
    volumes={"launchplane-proxy-routes": str(VOLUME_FOLDER)},
    quiet_networks=[LANE_NETWORK],
    outside_network=PROXY_UPLINK,
)
RETRY_AFTER_SECONDS: Final = 60
BACK_SOON_BODY: Final = files("launchplane").joinpath("back_soon.html").read_text()
BACK_SOON_PAGE: Final = HelperContainer(
    container=BACK_SOON,
    image="caddy:2.11.9-alpine",
    command=[
        "caddy",
        "respond",
        f"--listen=:{DEFAULT_HTTP_PORT}",
        "--status=503",
        f"--header=Retry-After: {RETRY_AFTER_SECONDS}",
        "--header=Cache-Control: no-store",
        "--header=Content-Type: text/html; charset=utf-8",
        f"--body={BACK_SOON_BODY}",
    ],
    quiet_networks=[LANE_NETWORK],
)
LOADED_ROUTES_URL: Final = "http://127.0.0.1:8080/api/rawdata"
BRIDGE_LISTENER_URL: Final = f"http://127.0.0.1:8080/api/entrypoints/{BRIDGE}"
FROM_ROUTES_FILE: Final = "@file"
HOST_RULE: Final = re.compile(r"Host\(`(?P<web_address>[^`]+)`\)")
NAMED_HOST_RULE: Final = re.compile(
    r"\(Host\(`(?P<web_address>[^`]+)`\) \|\| Host\(`(?P<public_host>[a-z0-9.-]+)`\)(?: \|\| Host\(`(?P<alias>[a-z0-9.-]+)`\))?\)"
)
INSTANCE_URL: Final = re.compile(r"http://(?P<container>[\w.-]+):(?P<port>[1-9][0-9]{0,4})")
INSTANCE_HEADER: Final = "X-Launchplane-Instance"
CHECK_REQUEST_SECONDS: Final = 2
POLL_SECONDS: Final = 0.5
HEARTBEAT_SECONDS: Final = 90
# The proxy closes the connection of a visitor who has asked for nothing this long. It is Traefik's own default.
VISITOR_GONE: Final = timedelta(minutes=3)


class ProxyError(Exception):
    pass


class Heartbeat(BaseModel):
    status: Literal["ok"]
    discord: Literal["ok"] = Field(validation_alias=AliasPath("components", "discord", "status"))
    reason: Literal["recent_ack"] = Field(validation_alias=AliasPath("components", "discord", "gateway", "reason"))


class CheckFailed(Exception):
    pass


def kind_check_failure(container: str, output: str) -> str:
    return f"{container} answers the proxy, and the check of its kind, run in it, failed: {output}"


class HelperHost(Protocol):
    def ensure_helper(self, helper: HelperContainer) -> None: ...
    def is_running(self, container: str) -> bool: ...
    def run_in(self, container: str, command: list[str]) -> CommandResult: ...
    async def check_addresses[T](
        self, container: str, addresses: Collection[str], check: AddressCheck[T], deadline: float
    ) -> dict[str, T]: ...
    def read_folder(self, container: str, folder: PurePosixPath) -> dict[str, FileRead]: ...
    def read_log_tail(self, container: str) -> str: ...


class Read(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class LoadedRouter(Read):
    listeners: list[str] = Field(default_factory=list, alias="entryPoints")
    rule: str
    service: str
    status: RouteStatus


class LoadedServer(Read):
    url: str


class LoadedBalancer(Read):
    servers: list[LoadedServer] = Field(min_length=1, max_length=1)


class TraefikService(Read):
    load_balancer: LoadedBalancer = Field(alias="loadBalancer")


class LoadedRoutes(Read):
    routers: dict[str, LoadedRouter]
    services: dict[str, TraefikService | dict[str, object]]


ROUTE_FILE_SUFFIX: Final = ".yml"


def route_file_of(web_address: str) -> PurePosixPath:
    return ROUTES_FOLDER / f"{web_address}{ROUTE_FILE_SUFFIX}"


# noinspection HttpUrlsUsage
def instance_url(container: str, port: int = DEFAULT_HTTP_PORT) -> str:
    return f"http://{container}:{port}"


# A first line, a comment to the proxy, says which installation a route is: one put back is not the file read before.
def route_text(
    web_address: str,
    container: str,
    generation: str = "",
    attempt: int = 0,
    port: int = DEFAULT_HTTP_PORT,
    *,
    identified: bool = True,
    prelaunch: bool = False,
    private: bool = False,
    events: bool = False,
    bridge: tuple[str, ...] = (),
    public_host: str | None = None,
    alias: str | None = None,
) -> str:
    lane = lane_at_address(web_address)
    if alias and (not lane or lane[1] != "production" or not public_host or alias == public_host or private):
        reason = "The production alias needs a website with a separate public hostname."
        raise ProxyError(reason)
    noindex = prelaunch or lane is None or lane[1] != "production"
    route = route_body(
        web_address,
        container,
        generation or web_address,
        port,
        identified,
        events=events,
        noindex=noindex,
        visit_log=not prelaunch,
        private=private,
        bridge=bridge,
        public_host=public_host,
        alias=alias,
    )
    return f"# {generation} {attempt}\n{route}" if generation else route


def host_rule(web_address: str, public_host: str | None, alias: str | None = None) -> str:
    if not public_host:
        return f"Host(`{web_address}`)"
    return "(" + " || ".join(f"Host(`{name}`)" for name in (web_address, public_host, alias) if name) + ")"


def events_rule(host: str, *, sessions: bool = False) -> str:
    return f"{host} && (PathPrefix(`/websocket`) || Path(`{SESSION_PATH}`))" if sessions else f"{host} && PathPrefix(`/websocket`)"


# A seat's running session reaches Launchplane itself, and no other product.
def takes_sessions(web_address: str) -> bool:
    lane = lane_at_address(web_address)
    return bool(lane) and lane[0] == CONTROL_PRODUCT and (lane[1] == "production" or is_routine_lane(lane[1]))


# A lane that was opened before sessions could reach it keeps its route until its next switch.
def session_forms(web_address: str) -> set[bool]:
    return {False, takes_sessions(web_address)}


def probe_rule(host: str, events: bool) -> str:
    host_and_header = f"{host} && Header(`{PROBE_HEADER}`, `1`)"
    return f"{host_and_header} && !PathPrefix(`/websocket`)" if events else host_and_header


def tracks_visits(web_address: str, *, legacy_prelaunch: bool) -> bool:
    lane = lane_at_address(web_address)
    return bool(lane and (PREVIEW.fullmatch(lane[1]) or (legacy_prelaunch and lane[1] == "production")))


def lane_visits(log: str, public_hosts: Mapping[str, tuple[str, str]]) -> dict[tuple[str, str], datetime]:
    visits: dict[tuple[str, str], datetime] = {}
    for line in log.splitlines():
        if not line.startswith("{"):
            continue
        try:
            decoded: object = json.loads(line)
            if not isinstance(decoded, dict):
                continue
            # noinspection PyUnnecessaryCast
            entry = cast(dict[str, object], decoded)
            if entry.get(f"request_{PROBE_HEADER}") == "1":
                continue
            host, stamp = entry.get("RequestHost"), entry.get("StartUTC")
            if not isinstance(host, str) or not isinstance(stamp, str):
                continue
            name = host.partition(":")[0]
            lane = public_hosts.get(name) or lane_at_address(name)
            at = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if lane and at.tzinfo is not None:
            visits[lane] = max(at.astimezone(UTC), visits.get(lane, at))
    return visits


# An open Odoo page holds a connection to the events port, even while its reader clicks nothing.
def has_open_page(host: ContainerHost, web_address: str, routes: ProxySeen) -> bool:
    route, web = routes.route_of(web_address), routes.sends_visitors_to().get(web_address)
    if web in (None, BACK_SOON) or not route.events or not isinstance(route.file, WrittenRoute):
        return False
    port, established = f":{events_port_for(route.file.port):04X}", "01"
    table = host.run_in(web, ["sh", "-c", "cat /proc/net/tcp*"])
    if not table.succeeded:
        raise ProxyError("The open pages of a preview could not be read.")
    return any(row[1].endswith(port) and row[3] == established for line in table.output.splitlines() if len(row := line.split()) > 3)


def route_body(
    web_address: str,
    container: str,
    service: str,
    port: int,
    identified: bool,
    *,
    events: bool = False,
    private: bool = False,
    visit_log: bool = True,
    noindex: bool = False,
    bridge: tuple[str, ...] = (),
    public_host: str | None = None,
    alias: str | None = None,
    sessions: bool | None = None,
) -> str:
    host = host_rule(web_address, public_host, alias)
    router: dict[str, object] = {
        "rule": host,
        "entryPoints": [LOOPBACK if private else ENTRY_POINT],
        "service": service,
    }
    log_visits = (
        not private and visit_log and tracks_visits(web_address, legacy_prelaunch=noindex and identified and container != BACK_SOON)
    )
    if log_visits:
        router["observability"] = {"accessLogs": True}
    routers = {web_address: router}
    services = {service: {"loadBalancer": {"servers": [{"url": instance_url(container, port)}]}}}
    middlewares: dict[str, object] = {}
    http: dict[str, object] = {"routers": routers, "services": services}
    identifying = identified and container != BACK_SOON
    if identifying:
        router["middlewares"] = [web_address]
        headers = {INSTANCE_HEADER: container}
        if noindex:
            headers["X-Robots-Tag"] = "noindex"
        middlewares[web_address] = {"headers": {"customResponseHeaders": headers}}
    if private and bridge and (lane := lane_at_address(web_address)) and lane[1] == "production":
        door = web_address + BRIDGE_SUFFIX
        routers[door] = router | {
            "rule": BRIDGE_RULE,
            "entryPoints": [BRIDGE],
            "middlewares": [door, web_address] if identifying else [door],
        }
        middlewares[door] = {"ipAllowList": {"sourceRange": list(bridge)}}
    if middlewares:
        http["middlewares"] = middlewares
    if log_visits:
        routers[web_address + PROBE_SUFFIX] = router | {
            "rule": probe_rule(host, events),
            "observability": {"accessLogs": False},
        }
    if events:
        event_service = service + EVENTS_SUFFIX
        routers[web_address + EVENTS_SUFFIX] = router | {
            "rule": events_rule(host, sessions=takes_sessions(web_address) if sessions is None else sessions),
            "service": event_service,
        }
        services[event_service] = {"loadBalancer": {"servers": [{"url": instance_url(container, events_port_for(port))}]}}
    return json.dumps({"http": http}, indent=2)


def container_behind(router: LoadedRouter, services: Mapping[str, object]) -> tuple[str, int]:
    target = services.get(router.service + FROM_ROUTES_FILE)
    if not isinstance(target, TraefikService):
        raise ProxyError(f"The proxy sends {router.rule} to {router.service}, which is not a Traefik service Launchplane wrote.")
    url = target.load_balancer.servers[0].url
    match = INSTANCE_URL.fullmatch(url)
    if match is None or int(match["port"]) > 65535:
        raise ProxyError(f"The proxy sends {router.rule} to {url}, which is not an instance Launchplane started.")
    return match["container"], int(match["port"])


def route_hosts(rule: str) -> tuple[str, str | None, str | None]:
    if match := HOST_RULE.fullmatch(rule):
        return match["web_address"], None, None
    if match := NAMED_HOST_RULE.fullmatch(rule):
        public_host = match["public_host"]
        alias = match["alias"]
        names = (public_host, alias) if alias else (public_host,)
        if alias != public_host and all(DNS_NAME.fullmatch(name) and not name.endswith(f".{LANE_DOMAIN}") for name in names):
            return match["web_address"], public_host, alias
    raise ProxyError(f"The proxy has a route with the rule {rule}, which Launchplane did not write.")


type Loaded = LoadedRoute | Conflicting[LoadedRoute]


# Two routers for one web address are a conflict whatever each sends it to, and in whatever order the proxy lists them.
def lane_routes_by_web_address(routes: LoadedRoutes) -> dict[str, Loaded]:
    seen: dict[str, list[LoadedRoute]] = {}
    events: dict[str, LoadedRouter] = {}
    probes: dict[str, LoadedRouter] = {}
    doors: dict[str, LoadedRouter] = {}
    for key, router in sorted(routes.routers.items()):
        if not key.endswith(FROM_ROUTES_FILE):
            continue
        name = key.removesuffix(FROM_ROUTES_FILE)
        if name.endswith(EVENTS_SUFFIX):
            events[name.removesuffix(EVENTS_SUFFIX)] = router
            continue
        if name.endswith(PROBE_SUFFIX):
            probes[name.removesuffix(PROBE_SUFFIX)] = router
            continue
        if name.endswith(BRIDGE_SUFFIX):
            doors[name.removesuffix(BRIDGE_SUFFIX)] = router
            continue
        address, public_host, alias = route_hosts(router.rule)
        found = seen.setdefault(address, [])
        container, port = container_behind(router, routes.services)
        found.append(
            LoadedRoute(
                container, router.status, key, port, private=router.listeners == [LOOPBACK], public_host=public_host, alias=alias
            )
        )
    for address, router in events.items():
        seen[address] = [with_events_route(address, seen.get(address, []), router, routes.services)]
    for address, router in probes.items():
        check_probe_route(address, seen.get(address, []), router, routes.services, address in events)
    for address, router in doors.items():
        check_bridge_route(address, seen.get(address, []), router, routes.services)
        seen[address] = [replace(seen[address][0], bridge=router.status)]
    return {
        web_address: found[0] if len(found) == 1 else Conflicting(f"Where the proxy sends {web_address}", tuple(found))
        for web_address, found in seen.items()
    }


def check_probe_route(
    address: str, main: list[LoadedRoute], router: LoadedRouter, services: Mapping[str, object], events: bool
) -> None:
    if (
        len(main) != 1
        or main[0].private
        or not tracks_visits(address, legacy_prelaunch=True)
        or router.rule != probe_rule(host_rule(address, main[0].public_host, main[0].alias), events)
        or container_behind(router, services) != (main[0].container, main[0].port)
    ):
        raise ProxyError(f"The probe route for {address} does not match its lane.")


# Whether the proxy has a bridge listener to load it on is not the lane's concern: only where it would send callers is.
def check_bridge_route(address: str, main: list[LoadedRoute], router: LoadedRouter, services: Mapping[str, object]) -> None:
    if (
        len(main) != 1
        or not main[0].private
        or not (lane := lane_at_address(address))
        or lane[1] != "production"
        or router.listeners != [BRIDGE]
        or router.rule != BRIDGE_RULE
        or container_behind(router, services) != (main[0].container, main[0].port)
    ):
        raise ProxyError(f"The bridge route for {address} does not match its lane.")


def bridge_of(body: str, web_address: str) -> tuple[str, ...]:
    try:
        sources: object = json.loads(body)["http"]["middlewares"][web_address + BRIDGE_SUFFIX]["ipAllowList"]["sourceRange"]
        if not isinstance(sources, list):
            return ()
        # A source the product could not have declared leaves nothing to compare, so the file reads as not Launchplane's.
        # noinspection PyUnnecessaryCast
        return tuple(str(IPv4Address(source)) for source in cast(list[object], sources) if isinstance(source, str))
    except ValueError, KeyError, TypeError:
        return ()


def with_events_route(address: str, main: list[LoadedRoute], router: LoadedRouter, services: Mapping[str, object]) -> LoadedRoute:
    host = host_rule(address, main[0].public_host, main[0].alias) if main else ""
    if len(main) != 1 or main[0].private or router.rule not in {events_rule(host, sessions=form) for form in session_forms(address)}:
        raise ProxyError(f"The websocket route for {address} does not match its web route.")
    [web] = main
    if container_behind(router, services) != (web.container, events_port_for(web.port)) or web.container == BACK_SOON:
        raise ProxyError(f"The websocket route for {address} points to a different instance.")
    return replace(web, events=router.status == RouteStatus.ENABLED)


# A first line the proxy reads as a comment is not part of the route. A file that is otherwise not the route Launchplane
# writes for its web address is said to be that, for its lane alone.
def hosts_in(text: str, web_address: str) -> tuple[str | None, str | None]:
    body = text.partition("\n")[2] if text.startswith("#") else text
    try:
        address, public_host, alias = route_hosts(json.loads(body)["http"]["routers"][web_address]["rule"])
    except ValueError, KeyError, TypeError, ProxyError:
        return None, None
    return (public_host, alias) if address == web_address else (None, None)


def written_route_from_file(text: str, web_address: str, written_at: datetime) -> WrittenRoute | Unread:
    first, _, rest = text.partition("\n")
    body = rest if first.startswith("#") else text
    found = INSTANCE_URL.search(body)
    stamp = first.removeprefix("# ") if first.startswith("# ") else ""
    generation = stamp.partition(" ")[0]
    if found and (port := int(found["port"])) <= 65535 and (found["container"] != BACK_SOON or port == DEFAULT_HTTP_PORT):
        bridge = bridge_of(body, web_address)
        public_host, alias = hosts_in(body, web_address)
        shapes = [(True, False, False), (True, False, True)]
        if port == DEFAULT_HTTP_PORT:
            shapes.append((False, False, False))
        if found["container"] != BACK_SOON:
            shapes.append((True, True, False))
        for identified, events, private in shapes:
            if any(
                body
                == route_body(
                    web_address,
                    found["container"],
                    service,
                    port,
                    identified,
                    events=events,
                    visit_log=visit_log,
                    private=private,
                    noindex='"X-Robots-Tag"' in body,
                    bridge=bridge,
                    public_host=public_host,
                    alias=alias,
                    sessions=sessions,
                )
                for service in (generation or web_address, web_address)
                for visit_log in (True, False)
                for sessions in session_forms(web_address)
            ):
                return WrittenRoute(
                    found["container"], written_at, text, stamp, port, identified, events, private, bridge, public_host, alias
                )
    return Unread(asked=f"The routes file {route_file_of(web_address)}", why="it is not the route Launchplane writes")


def is_loaded(
    route: Loaded | None,
    container: str | None,
    *,
    enabled: bool,
    port: int = DEFAULT_HTTP_PORT,
    events: bool = False,
    private: bool = False,
    public_host: str | None = None,
) -> bool:
    if not isinstance(route, LoadedRoute) or container is None:
        return route is None and container is None
    return (
        route.container == container
        and route.port == port
        and route.events == events
        and route.private == private
        and route.public_host == public_host
        and (route.status == RouteStatus.ENABLED or not enabled)
    )


class PageContent(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hidden = False
        self.text: list[str] = []
        self.assets: list[str] = []
        self.canonical_links: list[str | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self.hidden = True
        attributes = dict(attrs)
        if tag == "script" and (script := attributes.get("src")):
            self.assets.append(script)
        if tag == "link" and attributes.get("rel") == "stylesheet" and (sheet := attributes.get("href")):
            self.assets.append(sheet)
        if tag == "link" and "canonical" in (attributes.get("rel") or "").lower().split():
            self.canonical_links.append(attributes.get("href"))

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.hidden = False

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.text.extend(data.split())


def https_host(url: SplitResult) -> str | None:
    host = url.hostname
    if host and url.scheme == "https" and url.netloc.lower() in {host, f"{host}:443"}:
        return host
    return None


def matches_canonical_origin(expected: SplitResult, href: str) -> bool:
    if any(ord(char) <= 32 or char == "\\" for char in href):
        return False
    try:
        canonical = urlsplit(href)
    except ValueError:
        return False
    return (host := https_host(expected)) is not None and https_host(canonical) == host


def page_identity(body: str) -> tuple[str, tuple[str, ...]]:
    page = PageContent()
    page.feed(body)
    return " ".join(page.text), tuple(page.assets)


def product_page_identity(body: str) -> tuple[str, tuple[str, ...]] | None:
    signature = page_identity(body)
    return signature if any(signature) and "<title>welcome to nginx!</title>" not in body.casefold() else None


def health_status_ok(status: int) -> bool:
    return 200 <= status < 300


def access_refused(status: int) -> bool:
    return status in (401, 403)


def protected_root(status: int, has_health: bool, path: str) -> bool:
    return has_health and path == "/" and access_refused(status)


PAGE_REDIRECTS: Final = (301, 302, 303, 307, 308)


def page_redirect(status: int, location: str | None) -> bool:
    return location is not None and status in PAGE_REDIRECTS


# A site only its own people may open sends everyone else to its sign-in server, which is asked to send them back here.
def asks_to_sign_in(location: str, host: str) -> bool:
    url = urlsplit(location)
    returns_to = parse_qs(url.query).get("redirect_uri", [""])[0]
    return url.scheme == "https" and url.netloc != host and urlsplit(returns_to).netloc == host


async def page_text(response: ClientResponse) -> str:
    try:
        body = await response.content.readexactly(65536)
    except asyncio.IncompleteReadError as error:
        body = error.partial
    return body.decode(errors="replace").strip()


async def compare_page(
    page: str, container: str, path: str, read_candidate: Callable[[str], Awaitable[str | None]], identified: bool
) -> PageFailure | None:
    responding = container if identified else None
    signature = product_page_identity(page)
    if signature is None:
        return PageFailure(PageState.WRONG, "The public address returned an empty or stock nginx page.", responding)
    candidate = await read_candidate(path)
    if candidate is None:
        return PageFailure(PageState.UNCOMPARED, f"The public page answered, but the page from {container} could not be read.")
    if signature != page_identity(candidate):
        return PageFailure(PageState.WRONG, f"The public page differs from the page served by {container}.", responding)
    if not identified:
        return PageFailure(PageState.NO_HEADER, "The public page answered without an instance header to confirm its build.")
    return None


def health_url(origin: SplitResult, health_path: str) -> SplitResult:
    path, _, query = health_path.partition("?")
    return origin._replace(path=path, query=query)


async def routed_health(
    visitor: ClientSession, origin: str, headers: dict[str, str], container: str, health_path: str
) -> tuple[str, bool] | PageFailure:
    url = health_url(urlsplit(origin), health_path).geturl()
    async with visitor.get(url, headers=headers, allow_redirects=False) as response:
        stamp = response.headers.get(INSTANCE_HEADER)
        if stamp is not None and stamp != container:
            return PageFailure(PageState.WRONG, f"The health check did not come through the route to {container}.", stamp)
        if not health_status_ok(response.status):
            return PageFailure(PageState.DOWN, f"The configured health check returned HTTP {response.status}.", stamp)
        return await page_text(response), stamp is not None


HTTP_STATUS: Final = r"""awk '/^[[:space:]]*HTTP\// { code=$2 } END { print code }'"""
STATUS_AND_REDIRECTS: Final = r"""awk '
    /^[[:space:]]*HTTP\// { code = $2 }
    tolower($1) == "location:" { to = to " " $2 }
    END { print code to }
'"""


def root_status_command(url: str, headers: list[str]) -> list[str]:
    script = 'limit=$1; shift; wget -S -O /dev/null -T "$limit" "$@" 2>&1 | ' + HTTP_STATUS
    return ["sh", "-c", script, "root-status", str(CHECK_REQUEST_SECONDS), *headers, url]


async def compare_health(
    container: str,
    body: str,
    read_candidate: Callable[[str], Awaitable[str | None]],
    path: str,
    identified: bool,
    public_status: int,
    root_status: Callable[[], Awaitable[str]] | None,
) -> PageFailure | None:
    if root_status is None or not (status := await root_status()):
        return PageFailure(PageState.UNCOMPARED, f"The protected page from {container} could not be checked.")
    if status != str(public_status):
        return PageFailure(PageState.WRONG, f"The public root returned a different status from {container}.", container)
    return await compare_health_body(container, body, read_candidate, path, identified)


async def compare_health_body(
    container: str, body: str, read_candidate: Callable[[str], Awaitable[str | None]], path: str, identified: bool
) -> PageFailure | None:
    if not identified:
        return PageFailure(PageState.NO_HEADER, "The protected page answered without a confirmed instance header.")
    candidate = await read_candidate(path)
    if candidate is None:
        return PageFailure(PageState.UNCOMPARED, f"The health check from {container} could not be read.")
    if body != candidate.strip():
        return PageFailure(PageState.WRONG, f"The public health response differs from the one served by {container}.", container)
    return None


async def away_from_the_lane(
    destination: str,
    web_address: str,
    container: str,
    health_body: str | None,
    read_candidate: Callable[[str], Awaitable[str | None]],
    health_path: str,
    identified: bool,
) -> PageFailure | None:
    if health_body is None or not asks_to_sign_in(destination, web_address):
        return PageFailure(PageState.REDIRECTED, "The public page redirected away from the lane.")
    return await compare_health_body(container, health_body, read_candidate, health_path, identified)


def public_lane_url(web_address: str) -> str:
    return urlunsplit(("https", web_address, "/", "", ""))


def public_ingress(attached_address: str | None, direct_origin: str | None) -> str | None:
    origin = direct_origin or (None if attached_address else os.environ.get("LAUNCHPLANE_PUBLIC_ORIGIN"))
    scratch = urlsplit(attached_address or os.environ.get("LAUNCHPLANE_CONTAINER_HOST", "")).hostname
    return origin or (urlunsplit(("https", scratch, "", "", "")) if scratch else None)


async def back_soon_failure(address: str, ingress: str | None) -> PageFailure | None:
    headers = {"Host": address, "Cache-Control": "no-cache", PROBE_HEADER: "1"}
    try:
        async with (
            ClientSession(
                timeout=ClientTimeout(total=CHECK_REQUEST_SECONDS), connector=TCPConnector(ssl=ingress is None)
            ) as visitor,
            visitor.get(ingress or public_lane_url(address), headers=headers, allow_redirects=False) as reply,
        ):
            if reply.status == 503 and await page_text(reply) == BACK_SOON_BODY.strip():
                return None
    except ClientError, OSError, TimeoutError:
        return PageFailure(PageState.UNREAD, "The public address did not answer for the Back soon check.")
    return PageFailure(PageState.WRONG, "The public address did not confirm the Back soon page.")


async def public_page_failure(
    web_address: str,
    container: str,
    read_candidate: Callable[[str], Awaitable[str | None]],
    health_path: str = "/",
    root_status: Callable[[], Awaitable[str]] | None = None,
    *,
    attached_address: str | None = None,
    direct_origin: str | None = None,
) -> PageFailure | None:
    public = public_lane_url(web_address)
    ingress = public_ingress(attached_address, direct_origin)
    local_origin = ingress is not None
    headers = {"Host": web_address, "Cache-Control": "no-cache", PROBE_HEADER: "1"}
    identified = True
    timeout = ClientTimeout(total=None, connect=CHECK_REQUEST_SECONDS, sock_read=CHECK_REQUEST_SECONDS)
    try:
        async with ClientSession(
            timeout=timeout,
            cookie_jar=CookieJar(unsafe=True),
            connector=TCPConnector(ssl=not local_origin),
        ) as visitor:
            health_body = None
            if health_path != "/":
                health = await routed_health(visitor, ingress or public, headers, container, health_path)
                if isinstance(health, PageFailure):
                    return health
                health_body, identified = health
            for _ in range(6):
                target = urlsplit(public)
                if target.netloc != web_address or target.scheme not in ("http", "https"):
                    return await away_from_the_lane(
                        public, web_address, container, health_body, read_candidate, health_path, identified
                    )
                url = urlsplit(ingress)._replace(path=target.path, query=target.query).geturl() if ingress else public
                async with visitor.get(url, headers=headers, allow_redirects=False) as response:
                    redirect = page_redirect(response.status, response.headers.get("Location"))
                    private_root = protected_root(response.status, health_body is not None, target.path)
                    stamp = response.headers.get(INSTANCE_HEADER)
                    identified = identified and stamp is not None
                    if stamp is not None and stamp != container:
                        return PageFailure(PageState.WRONG, f"The public page did not come through the route to {container}.", stamp)
                    if not redirect and response.status != 200 and not private_root:
                        return PageFailure(PageState.DOWN, f"The public page returned HTTP {response.status}.", stamp)
                    if private_root and health_body is not None:
                        return await compare_health(
                            container, health_body, read_candidate, health_path, identified, response.status, root_status
                        )
                    if redirect:
                        public = urljoin(public, response.headers["Location"])
                        continue
                    page = await page_text(response)
                    path = target._replace(scheme="", netloc="", fragment="").geturl()
                    return await compare_page(page, container, path, read_candidate, identified)
    except ClientError, OSError:
        return PageFailure(PageState.UNREAD, "The public page could not be fetched to confirm which build is serving.")
    return PageFailure(PageState.REDIRECTED, "The public page kept redirecting.")


@dataclass(frozen=True)
class TraefikProxy:
    host: HelperHost
    steady_seconds: float = 3
    check_deadline_seconds: float = 20
    load_deadline_seconds: float = 10
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    attached_address: str | None = None
    direct_origin: str | None = field(default=None, kw_only=True)
    control_port: int | None = field(default=None, kw_only=True)
    production_alias: str | None = field(default=None, kw_only=True)
    previous_alias: str | Literal[False] | None = field(default=False, kw_only=True)
    prelaunch: bool = field(default=False, kw_only=True)
    first_live_release: bool = field(default=False, kw_only=True)
    # Every lane's routes file is in the one folder. It is held while the folder is read whole or a file in it is
    # changed, and no longer, so no reading finds a file half put in place by another lane's worker.
    routes_folder: threading.Lock = field(default_factory=threading.Lock, init=False, compare=False, repr=False)

    @classmethod
    def on_control(cls, host: ContainerHost, port: int, /) -> Self:
        return cls(host, direct_origin=f"https://127.0.0.1:{port}", control_port=port)

    def helper(self) -> HelperContainer:
        if self.control_port is None:
            return PROXY
        return replace(PROXY, ports={PRODUCT_HTTPS_PORT: ("127.0.0.1", self.control_port)})

    def is_running(self) -> bool:
        return self.host.is_running(PROXY_NAME)

    # A proxy started before bots took bridge callers has no listener on their port and keeps none until it is recreated.
    def has_bridge_listener(self) -> bool:
        return self.host.run_in(PROXY_NAME, ["wget", "-q", "-O", "/dev/null", BRIDGE_LISTENER_URL]).succeeded

    def start(self) -> None:
        self.host.ensure_helper(self.helper())
        started = self.clock()
        while not (result := self.host.run_in(PROXY_NAME, ["wget", "-q", "-O", "/dev/null", LOADED_ROUTES_URL])).succeeded:
            if self.clock() - started >= self.load_deadline_seconds:
                raise ProxyError(f"The proxy did not answer within {self.load_deadline_seconds:g} s of starting: {result.output}")
            self.sleep(POLL_SECONDS)

    @observing()
    def read_routes(self) -> dict[str, Loaded]:
        result = self.host.run_in(PROXY_NAME, ["wget", "-q", "-O", "-", LOADED_ROUTES_URL])
        if not result.succeeded:
            raise ProxyError(f"Reading the proxy's loaded routes failed: {result.output}")
        try:
            return lane_routes_by_web_address(LoadedRoutes.model_validate_json(result.output))
        except ValidationError as error:
            raise ProxyError(
                f"The proxy's loaded routes did not have the expected shape, so nothing was changed: {error}"
            ) from error

    def read_folder(self) -> dict[str, FileRead]:
        with self.routes_folder:
            return self.host.read_folder(PROXY_NAME, ROUTES_FOLDER)

    # The route files are read from the proxy's container even while it is stopped; what it has loaded only while it runs.
    # A file that is not a route Launchplane writes is its own lane's fault, and no other lane's reading fails over it.
    @observing()
    def read(self) -> ProxySeen:
        runs = self.is_running()
        written = {
            name.removesuffix(ROUTE_FILE_SUFFIX): written_route_from_file(
                file.text, name.removesuffix(ROUTE_FILE_SUFFIX), file.changed_at
            )
            for name, file in self.read_folder().items()
            if name.endswith(ROUTE_FILE_SUFFIX)
        }
        return ProxySeen(runs, self.host.is_running(BACK_SOON), written, self.read_routes() if runs else {})

    def await_route(
        self,
        web_address: str,
        container: str | None,
        *,
        enabled: bool = False,
        port: int = DEFAULT_HTTP_PORT,
        events: bool = False,
        private: bool = False,
        public_host: str | None = None,
    ) -> None:
        started = self.clock()
        while not is_loaded(
            loaded := self.read_routes().get(web_address),
            container,
            enabled=enabled,
            port=port,
            events=events,
            private=private,
            public_host=public_host,
        ):
            if self.clock() - started >= self.load_deadline_seconds:
                raise ProxyError(
                    f"The proxy did not load the routes file of {web_address} within {self.load_deadline_seconds:g} s: "
                    f"it is written to send {web_address} to {container}, and the proxy has loaded: {loaded or 'no route'}. "
                    f"The proxy's last log lines:\n{self.host.read_log_tail(PROXY_NAME)}"
                )
            self.sleep(POLL_SECONDS)

    @property
    def gate(self) -> Gate:
        return Gate(self.host, PROXY_NAME, VOLUME_FOLDER, self.routes_folder)

    # The one moment a release becomes real, asked of the gate for the exact candidate of one attempt.
    def switch(
        self,
        web_address: str,
        generation: str,
        attempt: int,
        candidate: str,
        port: int = DEFAULT_HTTP_PORT,
        *,
        events: bool = False,
        private: bool = False,
        bridge: tuple[str, ...] = (),
        public_host: str | None = None,
        expected_route: str = "",
    ) -> Answer:
        text = route_text(
            web_address,
            candidate,
            generation,
            attempt,
            port,
            events=events,
            private=private,
            prelaunch=self.prelaunch,
            bridge=bridge,
            public_host=public_host,
            alias=self.production_alias,
        )
        route = route_file_of(web_address)
        hosts = public_host or "", self.production_alias or ""
        return self.gate.switch(web_address, generation, attempt, candidate, text, route, hosts, expected_route=expected_route)

    def edit(
        self,
        web_address: str,
        generation: str,
        attempt: int,
        read: str,
        container: str | None,
        port: int = DEFAULT_HTTP_PORT,
        *,
        events: bool = False,
        private: bool = False,
        bridge: tuple[str, ...] = (),
        public_host: str | Literal[False] | None = False,
    ) -> str:
        host, alias = hosts_in(read, web_address)
        if public_host is not False:
            host = public_host
            if self.previous_alias is not False:
                alias = self.previous_alias or None
        if not read:
            alias = self.production_alias
        if container == BACK_SOON:
            self.host.ensure_helper(BACK_SOON_PAGE)
        text = (
            ""
            if container is None
            else route_text(
                web_address,
                container,
                generation,
                attempt,
                port,
                events=events,
                private=private,
                prelaunch=self.prelaunch or self.first_live_release,
                bridge=bridge,
                public_host=host,
                alias=alias,
            )
        )
        hosts = host or "", alias or ""
        return self.gate.edit(web_address, generation, attempt, read, text, route_file_of(web_address), hosts)

    def request_instance(
        self, container: str, health_path: str, port: int = DEFAULT_HTTP_PORT, *, seconds: int = CHECK_REQUEST_SECONDS
    ) -> CommandResult:
        url = instance_url(container, port) + health_path
        return self.host.run_in(PROXY_NAME, ["wget", "-q", "-O", "/dev/null", "-T", str(seconds), url])

    def check_page(self, container: str, port: int, health_path: str, deadline: float) -> None:
        url = instance_url(container, port) + "/"
        script = (
            """set -o pipefail
{ timeout "$1" wget -S -O - "$2" | awk '
    /[^[:space:]]/ { content = 1 }
    index(tolower($0), "<title>welcome to nginx!</title>") { stock = 1 }
    END { if (!content || stock) exit 1 }
'; } 2>&1 | """
            + STATUS_AND_REDIRECTS
        )
        while (remaining := deadline - self.clock()) > 0:
            result = self.host.run_in(PROXY_NAME, ["sh", "-ec", script, "check-page", str(remaining), url])
            left = deadline - self.clock()
            if left < 0:
                break
            status, *redirects = result.output.split() or [""]
            private = status in {"401", "403"} or any(asks_to_sign_in(to, urlsplit(url).netloc) for to in redirects)
            if result.succeeded or (health_path != "/" and private):
                return
            if status and status not in map(str, PAGE_REDIRECTS):
                reason = f"{container} did not serve its own page at / (HTTP {status}, empty or stock nginx)."
                raise CheckFailed(reason)
            self.sleep(min(POLL_SECONDS, left))
        reason = f"The deadline expired waiting for {container} to serve its own page at /."
        raise CheckFailed(reason)

    def why_control_health_fails(self, web_address: str, container: str) -> PageFailure | None:
        return asyncio.run(self.control_health_failure(web_address, container))

    async def control_health_failure(self, web_address: str, container: str) -> PageFailure | None:
        origin = self.direct_origin
        if origin is None:
            return PageFailure(PageState.UNREAD, "The control health check has no private loopback route.")
        headers = {"Host": web_address, "Cache-Control": "no-cache", PROBE_HEADER: "1"}
        try:
            async with ClientSession(
                timeout=ClientTimeout(total=CHECK_REQUEST_SECONDS), connector=TCPConnector(ssl=False)
            ) as visitor:
                reply = await routed_health(visitor, origin, headers, container, CONTROL_HEALTH_PATH)
        except ClientError, OSError:
            return PageFailure(PageState.UNREAD, "The control health check did not answer through the switched route.")
        if isinstance(reply, PageFailure):
            return reply
        if not reply[1]:
            return PageFailure(PageState.NO_HEADER, "The control health response had no instance identity.")
        return None

    def why_web_address_fails(
        self, web_address: str, container: str, port: int = DEFAULT_HTTP_PORT, health_path: str = "/"
    ) -> PageFailure | None:
        async def run(command: list[str]) -> CommandResult:
            return self.host.run_in(PROXY_NAME, command)

        return asyncio.run(self.visit(web_address, container, port, health_path, run))

    async def visit(self, address: str, container: str, port: int, path: str, run: RunCheck) -> PageFailure | None:
        if container == BACK_SOON:
            return await back_soon_failure(address, public_ingress(self.attached_address, self.direct_origin))

        async def root_status() -> str:
            command = root_status_command(instance_url(container, port) + "/", ["--header", f"Host: {address}"])
            result = await run(command)
            return result.output.strip() if result.succeeded else ""

        return await public_page_failure(
            address,
            container,
            self.candidate_reader(address, container, port, run),
            path,
            root_status,
            attached_address=self.attached_address,
            direct_origin=self.direct_origin,
        )

    def check_web_addresses(self, routes: dict[str, tuple[str, int, str]], deadline: float) -> dict[str, PageFailure | None]:
        answers: dict[str, PageFailure | None] = {}

        async def visit(address: str, run: RunCheck) -> PageFailure | None:
            container, port, health_path = routes[address]
            answer = await self.visit(address, container, port, health_path, run)
            answers[address] = answer
            return answer

        try:
            return asyncio.run(self.host.check_addresses(PROXY_NAME, routes, visit, deadline))
        except InventoryDeadline:
            return {
                address: answers.get(
                    address, PageFailure(PageState.NOT_CHECKED, "The inventory deadline left no time to check this address.")
                )
                for address in routes
            }

    @staticmethod
    def candidate_reader(web_address: str, container: str, port: int, run: RunCheck) -> Callable[[str], Awaitable[str | None]]:
        async def candidate_page(path: str) -> str | None:
            command = [
                "sh",
                "-ec",
                'set -o pipefail; wget -q -T "$1" -O - --header "$2" "$3" | { head -c 65536; cat >/dev/null; }',
                "read-page",
                str(CHECK_REQUEST_SECONDS),
                f"Host: {web_address}",
                instance_url(container, port) + path,
            ]
            try:
                response = await run(command)
            except ContainerHostError:
                return None
            return response.output if response.succeeded else None

        return candidate_page

    # Beside another check it samples until that check has passed, and its own deadline runs only from then.
    def await_steady_http(
        self, container: str, health_path: str, port: int, *, page: bool = True, beside: Future[None] | None = None
    ) -> None:
        now = self.clock()
        deadline = now + self.check_deadline_seconds
        answering_since: float | None = None
        waiting = beside is not None
        while True:
            if beside is not None and waiting:
                waiting = not beside.done()
                if not waiting:
                    beside.result()
                now = self.clock()
                deadline = now + self.check_deadline_seconds
            quick = waiting or answering_since is not None
            seconds = CHECK_REQUEST_SECONDS if quick else max(1, ceil(deadline - now))
            result = self.request_instance(container, health_path, port, seconds=seconds)
            now = self.clock()
            if not waiting and now >= deadline and (page or not result.succeeded):
                url = instance_url(container, port) + health_path
                reason = f"{url} did not reach steady health within {self.check_deadline_seconds:g} s. {result.output}"
                raise CheckFailed(reason.strip())
            if not result.succeeded:
                answering_since = None
            elif answering_since is None:
                answering_since = now
            elif now - answering_since >= self.steady_seconds and not waiting:
                if page:
                    self.check_page(container, port, health_path, deadline)
                return
            self.sleep(POLL_SECONDS)

    # A fresh bot answers on the web before Discord acknowledges its new session, so waiting polls the whole heartbeat.
    def heartbeat(self, container: str, path: str, port: int, *, wait: bool) -> None:
        deadline = self.clock() + (HEARTBEAT_SECONDS if wait else 0)
        while (failure := self.heartbeat_failure(container, path, port)) is not None:
            if self.clock() >= deadline:
                raise CheckFailed(failure)
            self.sleep(POLL_SECONDS)

    def heartbeat_failure(self, container: str, path: str, port: int) -> str | None:
        url = instance_url(container, port) + path
        result = self.host.run_in(PROXY_NAME, ["wget", "-q", "-O", "-", "-T", str(CHECK_REQUEST_SECONDS), url])
        if not result.succeeded:
            return f"{container}: the private heartbeat endpoint did not answer successfully."
        try:
            Heartbeat.model_validate_json(result.output)
        except ValidationError:
            return f"{container}: the heartbeat shows no recent Discord acknowledgement."
        return None

    def check_instance(
        self,
        container: str,
        health_path: str,
        command: Sequence[str] = (),
        port: int = DEFAULT_HTTP_PORT,
        *,
        updated_copy: bool = False,
        events: bool = False,
    ) -> None:
        check = partial(self.check_page_and_kind, container, health_path, command, port, updated_copy=updated_copy)
        if not events:
            check()
            return
        with ThreadPoolExecutor(max_workers=1) as checks:
            self.check_websocket(container, port, beside=checks.submit(check))

    def check_page_and_kind(
        self, container: str, health_path: str, command: Sequence[str], port: int, *, updated_copy: bool
    ) -> None:
        if command and updated_copy:
            # The update committed before this process started. The registry check needs the copy, not a web response.
            with ThreadPoolExecutor(max_workers=1) as checks:
                kind = checks.submit(self.host.run_in, container, list(command))
                self.await_steady_http(container, health_path, port)
                ran = kind.result()
        else:
            self.await_steady_http(container, health_path, port)
            if not command:
                return
            ran = self.host.run_in(container, list(command))
        if not ran.succeeded:
            raise CheckFailed(kind_check_failure(container, ran.output))

    def check_websocket(self, container: str, port: int, *, beside: Future[None] | None = None) -> None:
        self.await_steady_http(container, "/websocket/health", events_port_for(port), page=False, beside=beside)

    def check_canonical(self, container: str, port: int, website_url: str, *, match_origin: bool) -> None:
        url = urlsplit(website_url)
        response = self.host.run_in(
            container,
            [
                "timeout",
                str(max(1, ceil(self.check_deadline_seconds))),
                "python3",
                "-c",
                """from http.client import HTTPConnection
from sys import argv, stdout

host, port, path = argv[1:]
connection = HTTPConnection("127.0.0.1", int(port))
connection.request("GET", path, headers={
    "Host": host, "X-Forwarded-Host": host, "X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1",
})
response = connection.getresponse()
if response.status != 200:
    raise SystemExit(1)
stdout.buffer.write(response.read(65536))
""",
                url.netloc,
                str(port),
                quote(url.path, safe="/!$&'()*+,;=:@%"),
            ],
        )
        if not response.succeeded:
            raise CheckFailed(f"{container} did not serve the declared public page {url.path} with HTTP 200.")
        page = PageContent()
        page.feed(response.output)
        href = (page.canonical_links[0] or "").strip() if len(page.canonical_links) == 1 else ""
        if not href:
            raise CheckFailed(f"{container} must serve exactly one canonical link on {url.path}.")
        if match_origin and not matches_canonical_origin(url, href):
            raise CheckFailed(f"{container} must serve a canonical link for https://{url.hostname} on {url.path}.")
