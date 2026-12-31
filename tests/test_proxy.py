import asyncio
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Collection
from concurrent.futures import Future
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import TypedDict, Unpack
from unittest.mock import AsyncMock
from urllib.parse import urlencode, urlsplit

import pytest
from docker import DockerClient
from pydantic import ValidationError

from launchplane import container_host
from launchplane.act import Lanes
from launchplane.container_host import DOCKER_API_VERSION, AddressCheck, ContainerHost, FileRead, HelperContainer, RunCheck
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.docker_answers import CommandResult, ContainerHostError
from launchplane.gate import DONE, GATE_FOLDER_NAME, Answer, GateAddressTaken, GateError
from launchplane.instance import (
    BACK_SOON,
    Conflicting,
    LaneRoute,
    LoadedRoute,
    RouteStatus,
    Unread,
    Verdict,
    WrittenRoute,
    events_port_for,
    new_generation,
    web_address_of,
)
from launchplane.judge import is_loaded_as_written
from launchplane.prepare_serving_route import PreparationError, Site, stage_route
from launchplane.product import Product
from launchplane.proxy import (
    BRIDGE,
    BRIDGE_LISTENER_URL,
    BRIDGE_SUFFIX,
    EVENTS_SUFFIX,
    FROM_ROUTES_FILE,
    INSTANCE_HEADER,
    LOADED_ROUTES_URL,
    PROBE_SUFFIX,
    PROXY_NAME,
    ROUTES_FOLDER,
    SESSION_PATH,
    VOLUME_FOLDER,
    CheckFailed,
    HelperHost,
    ProxyError,
    TraefikProxy,
    instance_url,
    public_page_failure,
    route_body,
    route_file_of,
    route_text,
)
from tests.pretend_host import EARLIER, GENERATION, PretendHost
from tests.recording_docker import ExecResult, RecordingContainer, RecordingDocker

WEB_ADDRESS = "testing.site.test"
OTHER = "production.site.test"
WRITTEN_AT = datetime(2026, 11, 16, 14, 2, tzinfo=UTC)
INTERNAL_ROUTERS = {"api@internal": {"rule": "PathPrefix(`/api`)", "service": "api@internal", "status": "enabled"}}
INTERNAL_SERVICES = {"api@internal": {"status": "enabled"}}


def test_a_host_full_of_slow_web_addresses_stops_at_one_deadline_with_no_checks_left_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: set[str] = set()
    stopped: set[str] = set()

    async def held(_host: ContainerHost, _proxy: str, command: list[str], _deadline: float) -> CommandResult:
        [address] = command
        started.add(address)
        try:
            await asyncio.Future[None]()
        finally:
            stopped.add(address)
        return CommandResult(0, "")

    monkeypatch.setattr(container_host, "run_check", held)

    async def visit(address: str, run: RunCheck) -> CommandResult:
        return await run([address])

    addresses = [str(number) for number in range(40)]
    with closing(DockerClient(base_url="tcp://127.0.0.1:2376", version=DOCKER_API_VERSION)) as client:
        host = ContainerHost(client, "scratch")
        with pytest.raises(ContainerHostError, match="inventory deadline"):
            asyncio.run(host.check_addresses(PROXY_NAME, addresses, visit, time.monotonic() + 0.2))
    assert 0 < len(started) < len(addresses)
    assert stopped == started


def test_the_docker_sdk_check_disconnects_at_the_inventory_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    real_clock = time.monotonic
    started = real_clock()
    arrived: list[float] = []

    def clock_from_arrival() -> float:
        return started + (real_clock() - arrived[0] if arrived else 0)

    monkeypatch.setattr(time, "monotonic", clock_from_arrival)

    async def check() -> None:
        disconnected = asyncio.Event()

        async def silent_docker(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.readuntil(b"\r\n\r\n")
                arrived.append(real_clock())
                if not await reader.read():
                    disconnected.set()
            finally:
                writer.close()
                await writer.wait_closed()

        async def visit(address: str, run: RunCheck) -> CommandResult:
            return await run([address])

        async with await asyncio.start_server(silent_docker, "127.0.0.1", 0) as daemon:
            _, port = daemon.sockets[0].getsockname()
            endpoint = f"tcp://127.0.0.1:{port}"
            with closing(DockerClient(base_url=endpoint, version=DOCKER_API_VERSION)) as client:
                host = ContainerHost(client, endpoint)
                with pytest.raises(ContainerHostError, match="inventory deadline"):
                    # Docker's client gets this rounded up to 2 whole seconds, so the deadline comes first.
                    await host.check_addresses(PROXY_NAME, ["one"], visit, time.monotonic() + 1.1)
            assert arrived
            await asyncio.wait_for(disconnected.wait(), timeout=2)

    asyncio.run(check())


def loaded_from(files: dict[PurePosixPath, str]) -> str:
    routers: dict[str, object] = dict(INTERNAL_ROUTERS)
    services: dict[str, object] = dict(INTERNAL_SERVICES)
    for path, text in files.items():
        if path.suffix == ".yml":
            # As the proxy reads a routes file: a line that begins with # is a comment.
            http = json.loads("".join(line for line in text.splitlines() if not line.startswith("#")))["http"]
            routers |= {f"{key}@file": router | {"status": "enabled"} for key, router in http["routers"].items()}
            services |= {f"{key}@file": service for key, service in http["services"].items()}
    return json.dumps({"routers": routers, "services": services})


class ProxyHost(HelperHost):
    def __init__(self, routes: dict[str, str], answers: list[bool] | None = None, running: bool = True) -> None:
        self.files = {route_file_of(web_address): route_text(web_address, container) for web_address, container in routes.items()}
        self.loaded = loaded_from(self.files)
        self.answers = iter(answers or [])
        self.running = {PROXY_NAME, BACK_SOON} if running else {BACK_SOON}
        self.loads_on_write = True
        self.reads_answer = True
        self.log = "error while building configuration"
        self.refused_commands: set[str] = set()
        self.bridge_listener = True

    def load(self) -> None:
        self.loaded = loaded_from(self.files)

    def ensure_helper(self, helper: HelperContainer) -> None:
        self.running.add(helper.container)

    def is_running(self, container: str) -> bool:
        return container in self.running

    def run_in(self, container: str, command: list[str]) -> CommandResult:
        assert container == PROXY_NAME
        if command[0] in self.refused_commands:
            return CommandResult(exit_code=1, output=f"{command[0]}: Read-only file system")
        if "check-page" in command:
            return CommandResult(0, "")
        if "sh" in command:
            result = self.run_in_a_folder(command[command.index("sh") :])
            if self.loads_on_write:
                self.load()
            return result
        elif command[-1] == LOADED_ROUTES_URL:
            return CommandResult(exit_code=0, output=self.loaded) if self.reads_answer else CommandResult(1, "Connection refused")
        elif command[-1] == BRIDGE_LISTENER_URL:
            return (
                CommandResult(0, "") if self.bridge_listener else CommandResult(1, "server returned error: HTTP/1.1 404 Not Found")
            )
        else:
            answered = next(self.answers)
            return CommandResult(exit_code=0 if answered else 1, output="" if answered else "Connection refused")

    # The commands of the gate are run as they are, by a real shell, on a folder that stands for the proxy's.
    def run_in_a_folder(self, command: list[str]) -> CommandResult:
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / ROUTES_FOLDER.relative_to(VOLUME_FOLDER)).mkdir()
            for path, text in self.files.items():
                there = Path(folder) / path.relative_to(VOLUME_FOLDER)
                there.parent.mkdir(parents=True, exist_ok=True)
                there.write_text(text)
            ran = subprocess.run(  # noqa: S603
                [argument.replace(str(VOLUME_FOLDER), folder) for argument in command], capture_output=True, text=True, check=False
            )
            kept = (each for each in Path(folder).rglob("*") if each.is_file())
            self.files = {VOLUME_FOLDER / each.relative_to(folder): each.read_text() for each in kept}
        return CommandResult(exit_code=ran.returncode, output=(ran.stdout or ran.stderr).strip())

    # noinspection PyUnusedParameter
    async def check_addresses[T](
        self, container: str, addresses: Collection[str], check: AddressCheck[T], deadline: float
    ) -> dict[str, T]:
        async def run(command: list[str]) -> CommandResult:
            return self.run_in(container, command)

        return {address: await check(address, run) for address in addresses}

    def read_folder(self, container: str, folder: PurePosixPath) -> dict[str, FileRead]:
        assert container == PROXY_NAME
        return {path.name: FileRead(text, WRITTEN_AT) for path, text in self.files.items() if folder in path.parents}

    def read_log_tail(self, container: str) -> str:
        return f"{container}: {self.log}"


def routes_of(host: ProxyHost) -> dict[str, str]:
    return {path.stem: text for path, text in host.files.items() if path.parent == ROUTES_FOLDER}


def lane_route(host: ProxyHost, web_address: str = WEB_ADDRESS) -> LaneRoute:
    return TraefikProxy(host).read().route_of(web_address)


def sends_visitors_to(host: ProxyHost) -> dict[str, str]:
    return TraefikProxy(host).read().sends_visitors_to()


# A change of a lane's route that is no release, asked as its request's first attempt asks it: from the route as read.
def edit(proxy: TraefikProxy, web_address: str, container: str | None) -> str:
    return proxy.edit(web_address, GENERATION, 1, proxy.read().route_of(web_address).installed, container)


class ProxyTiming(TypedDict, total=False):
    steady_seconds: float
    check_deadline_seconds: float
    load_deadline_seconds: float


def ticking(host: ProxyHost, **seconds: Unpack[ProxyTiming]) -> TraefikProxy:
    clock = iter(range(1000))
    return TraefikProxy(host, sleep=lambda _: host.load(), clock=lambda: next(clock), **seconds)


def robots_header(host: ProxyHost, address: str) -> str | None:
    route = json.loads(host.files[route_file_of(address)].split("\n", 1)[1])["http"]
    headers = route["middlewares"][address]["headers"]["customResponseHeaders"]
    assert all(address in router["middlewares"] for router in route["routers"].values())
    return headers.get("X-Robots-Tag")


@pytest.mark.parametrize("address", [WEB_ADDRESS, "preview-7.site.test"])
def test_testing_and_preview_stay_out_of_search_after_a_reopen(address: str) -> None:
    host = ProxyHost({"testing.another.test": "other"})
    proxy = TraefikProxy(host)
    proxy.switch(address, GENERATION, 1, "a", events=True)
    assert robots_header(host, address) == "noindex"
    assert edit(proxy, address, BACK_SOON) == DONE
    assert edit(proxy, address, "a") == DONE
    assert robots_header(host, address) == "noindex"


def test_first_live_switch_allows_indexing_but_reopening_prelaunch_does_not() -> None:
    host = ProxyHost({"testing.another.test": "other"})
    TraefikProxy(host, prelaunch=True).switch(OTHER, GENERATION, 1, "a")
    assert robots_header(host, OTHER) == "noindex"
    assert lane_route(host, OTHER).written == "a"
    live = TraefikProxy(host, first_live_release=True)
    live.switch(OTHER, "second", 2, "b")
    assert robots_header(host, OTHER) is None
    assert OTHER + PROBE_SUFFIX + FROM_ROUTES_FILE not in json.loads(host.loaded)["routers"]
    assert edit(live, OTHER, BACK_SOON) == DONE
    assert edit(live, OTHER, "a") == DONE
    assert robots_header(host, OTHER) == "noindex"


def test_a_switch_asks_the_gate_to_rename_the_lanes_routes_file_to_the_route_of_its_candidate() -> None:
    host = ProxyHost({WEB_ADDRESS: "a"})
    proxy = TraefikProxy(host)
    assert proxy.switch(OTHER, GENERATION, 1, "b") == Answer(Verdict.COMMITTED, "b")
    assert (host.files[route_file_of(OTHER)], proxy.read().route_of(OTHER).written, sends_visitors_to(host)[OTHER]) == (
        route_text(OTHER, "b", GENERATION, 1),
        "b",
        "b",
    )


def test_real_host_follows_the_lanes_routes_and_can_only_be_served_by_one_lane() -> None:
    host = ProxyHost({WEB_ADDRESS: "first"})
    proxy = TraefikProxy(host)
    real = "shop.example.com"
    assert proxy.switch(WEB_ADDRESS, GENERATION, 1, "second", events=True, public_host=real).verdict is Verdict.COMMITTED
    route = proxy.read().route_of(WEB_ADDRESS)
    assert route.public_host == real
    assert route.loaded == LoadedRoute("second", RouteStatus.ENABLED, events=True, public_host=real)
    with pytest.raises(GateAddressTaken, match=r"still serves shop\.example\.com"):
        proxy.switch(OTHER, GENERATION, 1, "elsewhere", public_host=real)
    assert proxy.gate.verdict(OTHER, GENERATION).verdict is Verdict.NONE
    assert edit(proxy, WEB_ADDRESS, BACK_SOON) == DONE
    assert proxy.read().route_of(WEB_ADDRESS).public_host == real
    assert proxy.switch(WEB_ADDRESS, EARLIER, 1, "first").verdict is Verdict.COMMITTED
    assert proxy.read().route_of(WEB_ADDRESS).public_host is None
    assert proxy.switch(OTHER, GENERATION, 1, "elsewhere", public_host=real).verdict is Verdict.COMMITTED


def test_a_takeover_keeps_both_names_on_one_route_through_maintenance_and_every_switch() -> None:
    site = Site(
        product="site",
        docker_id="example",
        web="original",
        address="https://shop.example.org",
        production_alias="staff.example.net",
        ingress="old-proxy",
        routers=("shop@file", "events@file"),
        overlay="ingress",
    )
    host = ProxyHost({})
    proxy = TraefikProxy(host, production_alias=site.production_alias)
    stage_route(proxy, site, WRITTEN_AT, cut=False)
    stage_route(proxy, site, WRITTEN_AT, cut=True)
    with pytest.raises(PreparationError):
        stage_route(proxy, site.model_copy(update={"production_alias": "another.example.net"}), WRITTEN_AT, cut=True)

    def serves(container: str) -> None:
        route = proxy.read().route_of(OTHER)
        assert route.sends_visitors_to == container
        assert is_loaded_as_written(route)
        assert route.public_host == site.hostname
        assert isinstance(route.loaded, LoadedRoute)
        assert route.loaded.alias == site.production_alias
        assert route.events == (container != BACK_SOON)

    serves(site.web)
    for web in ("adopted", "release", "fix", "adopted"):
        assert edit(TraefikProxy(host), OTHER, BACK_SOON) == DONE
        serves(BACK_SOON)
        result = proxy.switch(OTHER, new_generation(), 1, web, port=site.web_port, events=True, public_host=site.hostname)
        assert result.verdict is Verdict.COMMITTED
        serves(web)


@pytest.mark.parametrize("replacement", ["shop.example.org", "new-staff.example.org", None])
def test_a_refused_switch_puts_both_old_names_back_even_when_they_swap(replacement: str | None) -> None:
    host = ProxyHost({OTHER: "first"})
    public, alias = "shop.example.org", "staff.example.org"
    original = TraefikProxy(host, production_alias=alias)
    original.switch(OTHER, EARLIER, 1, "current", public_host=public)
    proxy = TraefikProxy(host, production_alias=replacement, previous_alias=alias)
    assert edit(proxy, OTHER, BACK_SOON) == DONE
    assert proxy.switch(OTHER, GENERATION, 1, "candidate", public_host=alias).verdict is Verdict.COMMITTED
    failed = proxy.read().route_of(OTHER)
    assert failed.alias == replacement
    assert proxy.edit(OTHER, GENERATION, 1, failed.installed, BACK_SOON, public_host=public) == DONE
    assert edit(proxy, OTHER, "current") == DONE
    reopened = proxy.read().route_of(OTHER)
    assert reopened.sends_visitors_to == "current"
    assert (reopened.public_host, reopened.alias) == (public, alias)


def test_the_gate_will_not_give_an_alias_to_another_lane_in_either_order() -> None:
    host = ProxyHost({})
    shared = "staff.example.org"
    production = TraefikProxy(host, production_alias=shared)
    testing = TraefikProxy(host)
    testing.switch(WEB_ADDRESS, GENERATION, 1, "testing", public_host=shared)
    with pytest.raises(GateAddressTaken):
        production.switch(OTHER, GENERATION, 1, "production", public_host="shop.example.org")
    assert edit(testing, WEB_ADDRESS, None) == DONE
    production.switch(OTHER, GENERATION, 2, "production", public_host="shop.example.org")
    with pytest.raises(GateAddressTaken):
        testing.switch(WEB_ADDRESS, EARLIER, 1, "later", public_host=shared)
    assert production.read().route_of(OTHER).sends_visitors_to == "production"


@pytest.mark.parametrize("name", ["*.example.org", "https://staff.example.org", "shop.test", "staff.example.org/path"])
def test_a_production_alias_is_one_external_dns_name(name: str) -> None:
    with pytest.raises(ValidationError):
        Product(production_alias=name)


def test_removing_a_lanes_route_leaves_what_the_gate_keeps_of_its_releases() -> None:
    host = ProxyHost({WEB_ADDRESS: "a"})
    proxy = TraefikProxy(host)
    proxy.switch(WEB_ADDRESS, GENERATION, 1, "b")
    assert edit(proxy, WEB_ADDRESS, None) == DONE
    assert (proxy.gate.verdict(WEB_ADDRESS, GENERATION), proxy.read().route_of(WEB_ADDRESS).written) == (
        Answer(Verdict.COMMITTED, "b"),
        None,
    )


def test_the_routes_folder_is_not_read_while_another_lanes_file_is_being_put_in_place() -> None:
    host = ProxyHost({WEB_ADDRESS: "a"})
    proxy = TraefikProxy(host)
    run_in, read_folder = host.run_in, host.read_folder
    touched: list[str] = []

    def run_and_say(container: str, command: list[str]) -> CommandResult:
        if command[0] != "flock":
            return run_in(container, command)
        touched.append("asked")
        time.sleep(0.1)
        touched.append("put in place")
        return run_in(container, command)

    def read_and_say(container: str, folder: PurePosixPath) -> dict[str, FileRead]:
        touched.append("read")
        return read_folder(container, folder)

    host.run_in, host.read_folder = run_and_say, read_and_say
    other_lane = threading.Thread(target=proxy.edit, args=(OTHER, GENERATION, 1, "", "b"))
    other_lane.start()
    while not touched:
        time.sleep(0.01)
    read = proxy.read().written
    other_lane.join(timeout=5)
    assert (touched, sorted(read)) == (["asked", "put in place", "read"], [OTHER, WEB_ADDRESS])


# The proxy's volume as a folder on this machine. Asked for a path, it hands over everything below it, as Docker does.
class VolumeContainer(RecordingContainer):
    volume: Path
    handed_over: list[str]

    def get_archive(self, path: str) -> tuple[list[bytes], dict[str, object]]:
        asked = self.volume / PurePosixPath(path).relative_to(VOLUME_FOLDER)
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            tar.add(asked, arcname=asked.name)
            self.handed_over = tar.getnames()
        return [archive.getvalue()], {}


@pytest.mark.parametrize("status", ["running", "exited"])
def test_reading_the_routes_takes_none_of_the_thousands_of_files_the_gate_keeps_off_the_host(tmp_path: Path, status: str) -> None:
    route = tmp_path / route_file_of(WEB_ADDRESS).relative_to(VOLUME_FOLDER)
    route.parent.mkdir()
    route.write_text(route_text(WEB_ADDRESS, "site-t1"))
    os.utime(route, (WRITTEN_AT.timestamp(), WRITTEN_AT.timestamp()))
    (tmp_path / GATE_FOLDER_NAME).mkdir()
    for release in range(3000):
        (tmp_path / GATE_FOLDER_NAME / f"{WEB_ADDRESS}.{release}.armed").write_text("1 site-t1")
    docker = RecordingDocker()
    loaded = ExecResult(0, loaded_from({route_file_of(WEB_ADDRESS): route.read_text()}).encode())
    proxy = VolumeContainer(PROXY_NAME, {}, [], {}, status=status, answers=[loaded])
    proxy.volume, docker.containers.by_name[PROXY_NAME] = tmp_path, proxy
    seen = TraefikProxy(ContainerHost(docker.as_client(), "tcp://scratch:2376")).read()
    assert (seen.runs, seen.written, proxy.handed_over) == (
        status == "running",
        {WEB_ADDRESS: WrittenRoute("site-t1", WRITTEN_AT)},
        ["routes", f"routes/{WEB_ADDRESS}.yml"],
    )


UNEXPECTED_ANSWERS = {
    "an object with neither routers nor services": {"message": "page not found"},
    "routers without services": {"routers": INTERNAL_ROUTERS},
    "services without routers": {"services": INTERNAL_SERVICES},
    "a router without a rule": {"routers": {"x@file": {"service": "x", "status": "enabled"}}, "services": {}},
    "a router without a status": {"routers": {"x@file": {"rule": "Host(`x`)", "service": "x"}}, "services": {}},
}


@pytest.mark.parametrize("answer", UNEXPECTED_ANSWERS.values(), ids=UNEXPECTED_ANSWERS.keys())
def test_a_proxy_answer_of_unexpected_shape_is_an_error_not_no_routes(answer: object) -> None:
    host = ProxyHost({})
    host.loaded = json.dumps(answer)
    with pytest.raises(ProxyError, match="expected shape"):
        sends_visitors_to(host)


def test_a_failed_read_of_the_proxy_is_an_error_not_no_routes() -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1"})
    host.reads_answer = False
    with pytest.raises(ProxyError, match="Connection refused"):
        lane_route(host)


def test_a_proxy_with_no_routes_of_its_own_sends_no_web_address_anywhere() -> None:
    assert sends_visitors_to(ProxyHost({})) == {}


def test_a_proxy_that_is_not_running_is_told_apart_from_one_with_no_routes() -> None:
    assert lane_route(ProxyHost({}, running=False)) == LaneRoute(loaded=None, file=None, proxy_runs=False)
    assert lane_route(ProxyHost({})) == LaneRoute(loaded=None, file=None)


def test_a_route_written_and_not_yet_loaded_reads_as_both() -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1"})
    host.files[route_file_of(WEB_ADDRESS)] = route_text(WEB_ADDRESS, "site-t2")
    route = lane_route(host)
    assert (route.loaded, route.written) == (LoadedRoute("site-t1", RouteStatus.ENABLED), "site-t2")


def test_a_route_launchplane_did_not_write_is_an_error() -> None:
    host = ProxyHost({})
    host.loaded = json.dumps(
        {"routers": {"shop@file": {"rule": "PathPrefix(`/`)", "service": "shop", "status": "enabled"}}, "services": {}}
    )
    with pytest.raises(ProxyError, match="did not write"):
        lane_route(host)


FOREIGN_LANE_FILES = {
    "another lane's route": route_text(OTHER, "site-p1"),
    "its own route plus another": route_text(WEB_ADDRESS, "site-t1").replace(
        f"`{WEB_ADDRESS}`", f"`{WEB_ADDRESS}`) || Host(`{OTHER}`"
    ),
    "a legacy route on a port Launchplane never wrote": route_text(WEB_ADDRESS, "site-t1", port=3000, identified=False),
    "its own route with an invalid port": route_text(WEB_ADDRESS, "site-t1").replace(":80", ":65536"),
}


@pytest.mark.parametrize("text", FOREIGN_LANE_FILES.values(), ids=FOREIGN_LANE_FILES.keys())
def test_a_lane_file_that_is_not_the_route_launchplane_writes_is_that_lanes_fault_and_every_other_lane_is_still_read(
    text: str,
) -> None:
    host = ProxyHost({OTHER: "site-p1"})
    host.files[route_file_of(WEB_ADDRESS)] = text
    seen = TraefikProxy(host).read()
    assert (seen.route_of(OTHER).written, seen.route_of(WEB_ADDRESS).written) == ("site-p1", None)
    unread = seen.route_of(WEB_ADDRESS).file
    assert isinstance(unread, Unread) and "not the route Launchplane writes" in str(unread)


FIRST_LINES = {
    "a comment the code before the gate wrote": "# launchplane.request=41\n",
    "none": "",
    "any other comment": "# launchplane.generation=01a1ef36-c51d-74d9-86a1-ff0199cf7a3d\n",
}


@pytest.mark.parametrize("stamp", FIRST_LINES.values(), ids=FIRST_LINES.keys())
def test_a_route_with_this_first_line_is_a_route_all_the_same_and_says_nothing_of_any_release(stamp: str) -> None:
    host = ProxyHost({})
    host.files[route_file_of(WEB_ADDRESS)] = stamp + route_text(WEB_ADDRESS, "site-t1")
    host.load()
    route = lane_route(host)
    assert (route.file, route.sends_visitors_to) == (WrittenRoute("site-t1", WRITTEN_AT), "site-t1")


SECOND_ROUTERS = {
    "to another instance, listed after": ("zz", "site-t2"),
    "to another instance, listed before": ("aa", "site-t2"),
    "to the same instance": ("zz", "site-t1"),
}


@pytest.mark.parametrize(("key", "target"), SECOND_ROUTERS.values(), ids=SECOND_ROUTERS.keys())
def test_a_second_router_for_a_web_address_reads_as_a_conflict_naming_both_and_is_never_one_target(key: str, target: str) -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1", OTHER: "site-p1"})
    loaded = json.loads(host.loaded)
    second = {f"{key}@file": loaded["routers"][f"{WEB_ADDRESS}@file"] | {"service": key}}
    loaded["routers"] = second | loaded["routers"] if key == "aa" else loaded["routers"] | second
    loaded["services"][f"{key}@file"] = {"loadBalancer": {"servers": [{"url": instance_url(target)}]}}
    host.loaded = json.dumps(loaded)
    seen = TraefikProxy(host).read()
    route = seen.route_of(WEB_ADDRESS)
    assert isinstance(route.loaded, Conflicting)
    assert {(each.router, each.container) for each in route.loaded.seen} == {
        (f"{WEB_ADDRESS}@file", "site-t1"),
        (f"{key}@file", target),
    }
    assert (route.sends_visitors_to, route.names, seen.sends_visitors_to()) == (None, {"site-t1", target}, {OTHER: "site-p1"})


def test_waiting_for_a_route_never_takes_one_of_two_routers_for_the_route_loaded() -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1"})
    loaded = json.loads(host.loaded)
    loaded["routers"]["zz@file"] = loaded["routers"][f"{WEB_ADDRESS}@file"]
    host.loaded = json.dumps(loaded)
    proxy = TraefikProxy(host, sleep=lambda _: None, clock=iter(range(1000)).__next__, load_deadline_seconds=3)
    with pytest.raises(ProxyError, match=f"has 2 answers where it must have one: the router {WEB_ADDRESS}@file to site-t1"):
        proxy.await_route(WEB_ADDRESS, "site-t1")


def test_a_route_the_proxy_has_disabled_reads_with_its_status_and_sends_no_visitors() -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1", OTHER: "site-p1"})
    loaded = json.loads(host.loaded)
    loaded["routers"][f"{WEB_ADDRESS}@file"]["status"] = "disabled"
    host.loaded = json.dumps(loaded)
    route = lane_route(host)
    assert (route.loaded, route.written) == (LoadedRoute("site-t1", RouteStatus.DISABLED), "site-t1")
    assert sends_visitors_to(host) == {OTHER: "site-p1"}


def test_writing_a_route_changes_only_that_lanes_file() -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1", OTHER: "site-p1"})
    other_file = host.files[route_file_of(OTHER)]
    assert edit(TraefikProxy(host), WEB_ADDRESS, "site-t2") == DONE
    assert routes_of(host) == {WEB_ADDRESS: route_text(WEB_ADDRESS, "site-t2", GENERATION, 1), OTHER: other_file}
    assert edit(TraefikProxy(host), WEB_ADDRESS, None) == DONE
    assert routes_of(host) == {OTHER: other_file}


@pytest.mark.parametrize("container", ["site-t2", None])
def test_a_change_of_a_route_the_host_does_not_run_is_an_error_with_why_not_a_route_taken_as_changed(container: str | None) -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1"})
    proxy = TraefikProxy(host)
    read = proxy.read().route_of(WEB_ADDRESS).installed
    host.refused_commands.add("flock")
    with pytest.raises(GateError, match="Read-only file system"):
        proxy.edit(WEB_ADDRESS, GENERATION, 1, read, container)


def test_awaiting_a_route_returns_only_once_the_proxy_has_loaded_it() -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1"})
    host.loads_on_write = False
    proxy = ticking(host)
    assert edit(proxy, WEB_ADDRESS, None) == DONE
    assert proxy.read().sends_visitors_to() == {WEB_ADDRESS: "site-t1"}
    proxy.await_route(WEB_ADDRESS, None)
    assert proxy.read().sends_visitors_to() == {}


def test_awaiting_an_enabled_route_does_not_return_for_a_route_the_proxy_has_loaded_and_disabled() -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1"})
    loaded = json.loads(host.loaded)
    loaded["routers"][f"{WEB_ADDRESS}@file"]["status"] = "disabled"
    host.loaded = json.dumps(loaded)
    proxy = TraefikProxy(host, sleep=lambda _: None, clock=iter(range(1000)).__next__, load_deadline_seconds=3)
    proxy.await_route(WEB_ADDRESS, "site-t1")
    with pytest.raises(ProxyError, match=r"the proxy has loaded: the router \S+ to site-t1, disabled"):
        proxy.await_route(WEB_ADDRESS, "site-t1", enabled=True)


def test_a_route_the_proxy_never_loads_is_an_error_carrying_the_proxys_log() -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1"})
    host.loads_on_write = False
    host.files[route_file_of(WEB_ADDRESS)] = route_text(WEB_ADDRESS, "site-t2")
    proxy = TraefikProxy(host, sleep=lambda _: None, clock=iter(range(1000)).__next__, load_deadline_seconds=3)
    with pytest.raises(
        ProxyError, match=r"send testing.site.test to site-t2, and the proxy has loaded: the router \S+ to site-t1[\s\S]*error while"
    ):
        proxy.await_route(WEB_ADDRESS, "site-t2")


def test_an_instance_must_answer_steadily_so_one_answer_between_failures_does_not_pass() -> None:
    host = ProxyHost({}, answers=[True, False, True, True, True])
    ticking(host, steady_seconds=2, check_deadline_seconds=100).check_instance("site-t2", "/")
    assert next(host.answers, None) is None


def test_a_cold_page_can_finish_before_the_proxy_sends_another_request(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ProxyHost({})
    now = 0.0
    cold_requests: list[int] = []
    warmed = False
    cold_response_seconds = 6

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    def answer(_container: str, command: list[str]) -> CommandResult:
        nonlocal warmed
        if "check-page" in command or warmed:
            return CommandResult(0, "")
        limit = int(command[command.index("-T") + 1])
        cold_requests.append(limit)
        advance(min(limit, cold_response_seconds))
        warmed = limit >= cold_response_seconds
        return CommandResult(0, "") if warmed else CommandResult(1, "download timed out")

    monkeypatch.setattr(host, "run_in", answer)
    TraefikProxy(host, sleep=advance, clock=lambda: now).check_instance("candidate", "/web/login")
    assert len(cold_requests) == 1


@pytest.mark.parametrize("scenario", ["cold page", "early disconnect", "redirect then disconnect", "no answer", "late health"])
def test_static_health_and_the_first_homepage_share_one_deadline(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    now = 0.0
    requests: list[tuple[float, float]] = []
    host = ProxyHost({})
    render_seconds = 6

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    def answer(_container: str, command: list[str]) -> CommandResult:
        if "check-page" not in command:
            if scenario == "late health" and not now:
                advance(proxy.check_deadline_seconds - 1)
            return CommandResult(0, "")
        budget = float(command[-2])
        requests.append((now, budget))
        if scenario.endswith("disconnect") and len(requests) == 1:
            advance(3)
            return CommandResult(1, "302" if scenario.startswith("redirect") else "")
        if scenario == "no answer" or budget < render_seconds:
            advance(budget)
            return CommandResult(1, "")
        advance(render_seconds)
        return CommandResult(0, "200")

    monkeypatch.setattr(host, "run_in", answer)
    proxy = TraefikProxy(host, sleep=advance, clock=lambda: now)
    if scenario == "late health":
        with pytest.raises(CheckFailed, match="steady"):
            proxy.check_instance("candidate", "/static/health")
        assert not requests
        assert now == pytest.approx(proxy.check_deadline_seconds)
        return
    if scenario == "no answer":
        with pytest.raises(CheckFailed, match="own page"):
            proxy.check_instance("candidate", "/static/health")
        assert now == pytest.approx(proxy.check_deadline_seconds)
    else:
        proxy.check_instance("candidate", "/static/health")
    assert len(requests) == (2 if scenario.endswith("disconnect") else 1)
    for started, allowed in requests:
        assert started + allowed == pytest.approx(proxy.check_deadline_seconds)


@pytest.mark.parametrize(
    ("health", "status", "body", "accepted"),
    [
        ("/health", 200, "Welcome", True),
        ("/health", 200, "  ", False),
        ("/health", 200, "<title>Welcome to nginx!</title>", False),
        ("/health", 502, "Bad gateway", False),
        ("/health", 403, "", True),
        ("/", 401, "", False),
    ],
)
def test_a_homepage_response_is_checked_without_fetching_another(
    monkeypatch: pytest.MonkeyPatch, health: str, status: int, body: str, *, accepted: bool
) -> None:
    host = ProxyHost({})
    pages: list[str] = []

    def answer(_container: str, command: list[str]) -> CommandResult:
        if command[0] == "wget":
            return CommandResult(0, "")
        pages.append(command[-1])
        stub = """
timeout() { shift; "$@"; }
wget() { echo "  HTTP/1.1 $STATUS" >&2; printf '%s' "$BODY"; test "$STATUS" = 200; }
"""
        response = subprocess.run(  # noqa: S603
            ["/bin/bash", "-ec", stub + command[2], *command[3:]],
            env=os.environ | {"STATUS": str(status), "BODY": body},
            text=True,
            capture_output=True,
            check=False,
        )
        return CommandResult(response.returncode, response.stdout)

    monkeypatch.setattr(host, "run_in", answer)
    proxy = ticking(host)
    if accepted:
        proxy.check_instance("candidate", health)
    else:
        with pytest.raises(CheckFailed):
            proxy.check_instance("candidate", health)
    assert len(pages) == 1


def sign_in_at(returns_to: str) -> str:
    return "https://sign-in.example/authorize?" + urlencode({"client_id": "site", "redirect_uri": returns_to})


@pytest.mark.parametrize(
    ("health", "location", "accepted"),
    [
        ("/health", sign_in_at("http://candidate:80/auth_oauth/signin"), True),
        ("/", sign_in_at("http://candidate:80/auth_oauth/signin"), False),
        ("/health", sign_in_at("https://another-site.example/auth_oauth/signin"), False),
        ("/health", "https://another-site.example/", False),
    ],
)
def test_a_homepage_may_send_a_visitor_only_to_its_own_sign_in(
    monkeypatch: pytest.MonkeyPatch, health: str, location: str, *, accepted: bool
) -> None:
    host = ProxyHost({})
    stub = """
timeout() { shift; "$@"; }
wget() { printf '  HTTP/1.1 303 SEE OTHER\\n  location: /login\\n  HTTP/1.1 303 SEE OTHER\\n  location: %s\\n' "$TO" >&2; return 1; }
"""

    def answer(_container: str, command: list[str]) -> CommandResult:
        if command[0] == "wget":
            return CommandResult(0, "")
        response = subprocess.run(  # noqa: S603
            ["/bin/bash", "-ec", stub + command[2], *command[3:]],
            env=os.environ | {"TO": location},
            text=True,
            capture_output=True,
            check=False,
        )
        return CommandResult(response.returncode, response.stdout)

    monkeypatch.setattr(host, "run_in", answer)
    proxy = ticking(host)
    if accepted:
        proxy.check_instance("candidate", health)
    else:
        with pytest.raises(CheckFailed, match="own page"):
            proxy.check_instance("candidate", health)


def test_an_updated_copy_must_pass_its_kind_check_even_when_http_is_steady(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ProxyHost({}, answers=[True, True, True])
    http_checked = threading.Event()
    kind_started = threading.Event()
    run = host.run_in

    def answer(container: str, command: list[str]) -> CommandResult:
        if container != PROXY_NAME:
            kind_started.set()
            assert http_checked.wait(5)
            return CommandResult(1, "attachment mismatch")
        assert kind_started.wait(5)
        http_checked.set()
        return run(container, command)

    monkeypatch.setattr(host, "run_in", answer)
    with pytest.raises(CheckFailed, match="attachment mismatch"):
        ticking(host, steady_seconds=2, check_deadline_seconds=5).check_instance("candidate", "/", ["verify"], updated_copy=True)
    assert next(host.answers, None) is None


class SiteBesideItsPage(ProxyHost):
    """Live updates answer in the given spans of a clock that only sleep moves. The page and data checks end at `page_done`."""

    def __init__(
        self, page_done: float, *answering: tuple[float, float], failure: Exception | None = None, probe_seconds: float = 0
    ) -> None:
        super().__init__({})
        self.probe_seconds = probe_seconds
        self.now, self.page_done, self.answering, self.failure = 0.0, page_done, answering, failure
        self.page: Future[None] = Future()

    def run_in(self, container: str, command: list[str]) -> CommandResult:
        asked = urlsplit(command[-1])
        assert (container, asked.port, asked.path) == (PROXY_NAME, events_port_for(80), "/websocket/health")
        if self.probe_seconds:
            self.sleep(self.probe_seconds)
        answers = any(start <= self.now < end for start, end in self.answering)
        return CommandResult(0, "") if answers else CommandResult(1, "Connection refused")

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.now >= self.page_done and not self.page.done():
            if self.failure is None:
                self.page.set_result(None)
            else:
                self.page.set_exception(self.failure)

    def seconds_to_pass(self) -> float:
        proxy = TraefikProxy(self, steady_seconds=3, check_deadline_seconds=20, sleep=self.sleep, clock=lambda: self.now)
        proxy.check_websocket("candidate", 80, beside=self.page)
        return self.now


def test_live_updates_steady_beside_the_page_add_no_wait_of_their_own() -> None:
    site = SiteBesideItsPage(8, (1, 99))
    assert site.seconds_to_pass() == site.page_done


def test_live_updates_that_dropped_out_beside_the_page_must_be_steady_again() -> None:
    back_at = 7
    seconds = SiteBesideItsPage(8, (1, 6), (back_at, 99)).seconds_to_pass()
    assert seconds - back_at == pytest.approx(3, abs=0.5)


def test_live_updates_slower_than_the_page_keep_their_whole_deadline() -> None:
    page_done, last_moment = 15, 15 + 19.5
    seconds = SiteBesideItsPage(page_done, (last_moment, 99)).seconds_to_pass()
    assert seconds - last_moment == pytest.approx(3, abs=0.5)


def test_a_stalled_probe_beside_the_page_does_not_spend_the_live_updates_deadline() -> None:
    site = SiteBesideItsPage(30, (31, 999), probe_seconds=25)
    assert site.seconds_to_pass() > site.page_done


def test_live_updates_that_never_answer_fail_at_their_own_deadline() -> None:
    site = SiteBesideItsPage(15)
    with pytest.raises(CheckFailed, match="Connection refused"):
        site.seconds_to_pass()
    assert site.now - site.page_done == pytest.approx(20, abs=0.5)


def test_a_failed_page_ends_the_watch_on_live_updates_at_once() -> None:
    site = SiteBesideItsPage(8, failure=CheckFailed("The page is empty"))
    with pytest.raises(CheckFailed, match="The page is empty"):
        site.seconds_to_pass()
    assert site.now == site.page_done


def test_an_updated_copy_begins_its_page_data_and_live_updates_together(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ProxyHost({})
    together = threading.Barrier(3, timeout=5)
    begun: set[str] = set()

    def answer(container: str, command: list[str]) -> CommandResult:
        part = "data" if container != PROXY_NAME else str(urlsplit(command[-1]).port)
        if part not in begun:
            begun.add(part)
            together.wait()
        return CommandResult(0, "")

    monkeypatch.setattr(host, "run_in", answer)
    proxy = TraefikProxy(host, steady_seconds=0, sleep=lambda _: None)
    proxy.check_instance("candidate", "/", ["verify"], updated_copy=True, events=True)


@pytest.mark.parametrize("refusing", ["page", "live updates", "data"])
def test_a_site_with_live_updates_opens_only_when_every_part_answers(monkeypatch: pytest.MonkeyPatch, refusing: str) -> None:
    host = ProxyHost({})

    def answer(container: str, command: list[str]) -> CommandResult:
        live = str(events_port_for(80)) in command[-1]
        part = "data" if container != PROXY_NAME else "live updates" if live else "page"
        return CommandResult(int(part == refusing), f"{part} refused")

    monkeypatch.setattr(host, "run_in", answer)
    with pytest.raises(CheckFailed, match=f"{refusing} refused"):
        TraefikProxy(host, steady_seconds=0, check_deadline_seconds=0.2, sleep=lambda _: None).check_instance(
            "candidate", "/", ["verify"], events=True
        )


def test_an_instance_that_never_answers_fails_its_check_with_the_proxys_error() -> None:
    host = ProxyHost({}, answers=[False] * 10)
    with pytest.raises(CheckFailed, match="Connection refused"):
        ticking(host, steady_seconds=2, check_deadline_seconds=3).check_instance("site-t2", "/")


def test_showing_the_back_soon_page_starts_its_container_and_changes_only_that_lanes_route() -> None:
    host = ProxyHost({WEB_ADDRESS: "site-t1", OTHER: "site-p1"})
    host.running.discard(BACK_SOON)
    assert edit(TraefikProxy(host), WEB_ADDRESS, BACK_SOON) == DONE
    assert host.running == {PROXY_NAME, BACK_SOON}
    assert sends_visitors_to(host) == {WEB_ADDRESS: BACK_SOON, OTHER: "site-p1"}


def test_since_when_is_read_from_the_route_file_of_a_lane_in_maintenance_and_of_no_other() -> None:
    host = ProxyHost({WEB_ADDRESS: BACK_SOON, OTHER: "site-p1"})
    assert (lane_route(host).file, lane_route(host).back_soon_since) == (WrittenRoute(BACK_SOON, WRITTEN_AT), WRITTEN_AT)
    assert (lane_route(host, OTHER).written, lane_route(host, OTHER).back_soon_since) == ("site-p1", None)


def test_the_mark_of_maintenance_is_read_from_the_route_file_while_the_proxy_is_down() -> None:
    route = lane_route(ProxyHost({WEB_ADDRESS: BACK_SOON}, running=False))
    assert (route.in_maintenance, route.proxy_runs, route.loaded, route.back_soon_since) == (True, False, None, WRITTEN_AT)


def test_a_back_soon_page_whose_container_is_not_running_is_read_as_not_running() -> None:
    host = ProxyHost({WEB_ADDRESS: BACK_SOON})
    host.running.discard(BACK_SOON)
    assert lane_route(host).back_soon_runs is False


@pytest.mark.parametrize(
    ("stamp", "body", "expected"),
    [
        ("candidate", b"<title>New release</title>", None),
        ("previous", b"<title>New release</title>", "route to candidate"),
        ("candidate", b"<title>New release</title><p>Old content</p>", "differs from the page served by candidate"),
        ("candidate", b"<title>Previous release</title>", "differs from the page served by candidate"),
        ("candidate", b"<title>Welcome to nginx!</title>", "stock nginx"),
    ],
)
def test_public_page_must_come_from_the_candidate_and_match_its_content(
    stamp: str, body: bytes, expected: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Page(BaseHTTPRequestHandler):
        # noinspection PyPep8Naming
        def do_GET(self) -> None:
            assert self.headers["Host"] == WEB_ADDRESS
            self.send_response(200)
            self.send_header(INSTANCE_HEADER, stamp)
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        monkeypatch.setenv("LAUNCHPLANE_PUBLIC_ORIGIN", f"http://127.0.0.1:{server.server_port}")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            failure = asyncio.run(
                public_page_failure(WEB_ADDRESS, "candidate", AsyncMock(return_value="<title>New release</title>"))
            )
        finally:
            server.shutdown()
            thread.join()
    if expected is None:
        assert failure is None
    else:
        assert failure and expected in failure.why


# noinspection HttpUrlsUsage
@pytest.mark.parametrize(
    ("status", "links", "match_origin", "passes"),
    [
        (200, (f"https://{WEB_ADDRESS}:443/another-path",), True, True),
        (200, (f"https://{OTHER}/shop",), False, True),
        (200, (), False, False),
        (200, ("",), False, False),
        (200, (f"https://{OTHER}/shop",), True, False),
        (200, (f"http://{WEB_ADDRESS}/shop",), True, False),
        (200, (f"https://{WEB_ADDRESS}:8443/shop",), True, False),
        (302, (f"https://{WEB_ADDRESS}/shop",), False, False),
        (200, (f"https://{WEB_ADDRESS}/shop", f"https://{WEB_ADDRESS}/store"), True, False),
    ],
)
def test_canonical_page_must_serve_directly_and_matches_the_origin_in_production(
    status: int, links: tuple[str, ...], match_origin: bool, passes: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[tuple[str, str, str, str]] = []

    class Page(BaseHTTPRequestHandler):
        # noinspection PyPep8Naming
        def do_GET(self) -> None:
            received.append((self.path, self.headers["Host"], self.headers["X-Forwarded-Host"], self.headers["X-Forwarded-Proto"]))
            self.send_response(status)
            self.end_headers()
            for link in links:
                self.wfile.write(f'<link rel="canonical" href="{link}">'.encode())

    def run_in(container: str, command: list[str]) -> CommandResult:
        assert container == "candidate"
        process = subprocess.run([sys.executable, *command[3:]], capture_output=True, check=False, text=True)  # noqa: S603
        return CommandResult(process.returncode, process.stdout)

    host = ProxyHost({})
    monkeypatch.setattr(host, "run_in", run_in)
    proxy = TraefikProxy(host)
    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        server.timeout = 5
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        try:
            if passes:
                proxy.check_canonical("candidate", server.server_port, f"https://{WEB_ADDRESS}/café", match_origin=match_origin)
            else:
                with pytest.raises(CheckFailed):
                    proxy.check_canonical("candidate", server.server_port, f"https://{WEB_ADDRESS}/café", match_origin=match_origin)
        finally:
            thread.join()
    assert received == [("/caf%C3%A9", WEB_ADDRESS, WEB_ADDRESS, "https")]


def test_a_nonstandard_port_survives_writing_and_loading_the_route() -> None:
    host = ProxyHost({})
    filename = route_file_of(WEB_ADDRESS)
    host.files[filename] = route_text(WEB_ADDRESS, "site-v2", port=3000)
    host.load()
    route = lane_route(host)
    assert isinstance(route.file, WrittenRoute) and isinstance(route.loaded, LoadedRoute)
    assert route.file.port == route.loaded.port == 3000
    assert route.sends_visitors_to == "site-v2"
    host.files[filename] = route_text(WEB_ADDRESS, "site-v2", port=8080)
    assert not is_loaded_as_written(lane_route(host))


def test_a_prefork_odoo_switch_waits_for_its_own_websocket_route() -> None:
    host = ProxyHost({WEB_ADDRESS: "old"})
    filename = route_file_of(WEB_ADDRESS)
    host.files[filename] = route_text(WEB_ADDRESS, "new", events=True)
    host.load()
    route = lane_route(host)
    assert is_loaded_as_written(route)
    assert route.sends_visitors_to == "new"
    host.loaded = host.loaded.replace("http://new:8072", "http://old:8072")
    with pytest.raises(ProxyError, match="different instance"):
        lane_route(host)


def events_rule_written_for(web_address: str) -> str:
    routers = json.loads(route_body(web_address, "copy", web_address, 80, identified=True, events=True))["http"]["routers"]
    return str(routers[web_address + EVENTS_SUFFIX]["rule"])


def test_only_launchplane_itself_lets_a_seats_session_in() -> None:
    opened = {
        (product, lane): SESSION_PATH in events_rule_written_for(web_address_of(product, lane))
        for product in (CONTROL_PRODUCT, "another")
        for lane in ("testing", "preview-7", "production", "staging", "preview-0")
    }
    lanes = {lane for lane, is_open in opened.items() if is_open}
    assert lanes == {(CONTROL_PRODUCT, lane) for lane in ("testing", "preview-7", "production")}


def test_a_copy_opened_before_sessions_could_reach_it_stays_readable_until_its_next_switch() -> None:
    address = web_address_of(CONTROL_PRODUCT, "testing")
    before = route_body(address, "copy", address, 80, identified=True, events=True, noindex=True, sessions=False)
    host = ProxyHost({})
    host.files[route_file_of(address)] = before
    host.load()
    route = lane_route(host, address)
    assert is_loaded_as_written(route) and route.sends_visitors_to == "copy"
    TraefikProxy(host).switch(address, GENERATION, 1, "newer", events=True)
    assert is_loaded_as_written(lane_route(host, address))
    assert SESSION_PATH in host.files[route_file_of(address)]


def test_an_existing_route_without_an_instance_header_can_be_read_and_upgraded() -> None:
    host = ProxyHost({})
    host.files[route_file_of(WEB_ADDRESS)] = route_text(WEB_ADDRESS, "old", identified=False)
    host.load()
    route = lane_route(host)
    assert route.sends_visitors_to == "old"
    assert isinstance(route.file, WrittenRoute) and not route.file.identified


def test_a_running_process_does_not_prove_a_fresh_heartbeat() -> None:
    host = ProxyHost({})
    discord: dict[str, object] = {"status": "ok", "gateway": {"reason": "stale"}}
    host.run_in = lambda container, command: CommandResult(0, json.dumps({"status": "ok", "components": {"discord": discord}}))
    proxy = TraefikProxy(host)
    with pytest.raises(CheckFailed):
        proxy.heartbeat("candidate", "/health", 8787, wait=False)
    discord.update(gateway={"reason": "recent_ack"})
    proxy.heartbeat("candidate", "/health", 8787, wait=False)


@pytest.mark.parametrize(
    "answer",
    [
        CommandResult(1, ""),
        CommandResult(0, json.dumps({"status": "ok", "components": {"discord": {"gateway": {"reason": "stale"}}}})),
    ],
    ids=["hangs or crashed", "lost Discord"],
)
def test_a_live_bot_that_stops_answering_is_down_and_never_only_unread(answer: CommandResult) -> None:
    host = ProxyHost({})
    host.run_in = lambda container, command: answer
    failure = Lanes(PretendHost(), TraefikProxy(host)).check_heartbeat("bot", "/health", 8787, time.monotonic() + 60)
    assert failure is not None and failure.answers is False


def test_a_private_route_round_trips_and_a_public_listener_cannot_satisfy_the_wait() -> None:
    address = "preview-440.site.test"
    host = ProxyHost({WEB_ADDRESS: "unrelated"})
    proxy = TraefikProxy(host)
    proxy.switch(address, GENERATION, 1, "bot", private=True)

    def assert_private() -> None:
        route = proxy.read().route_of(address)
        assert route.written == "bot" and is_loaded_as_written(route)
        assert isinstance(route.loaded, LoadedRoute) and route.loaded.private

    assert_private()
    proxy.edit(address, "closing", 2, proxy.read().route_of(address).installed, BACK_SOON)
    proxy.edit(address, "opening", 3, proxy.read().route_of(address).installed, "bot", private=True)
    assert_private()

    exposed = ProxyHost({address: "bot"})
    host.loaded = exposed.loaded
    assert not is_loaded_as_written(proxy.read().route_of(address))
    host.loads_on_write = False
    with pytest.raises(ProxyError):
        TraefikProxy(host, load_deadline_seconds=0).await_route(address, "bot", private=True)


STUDIO = ("192.0.2.7",)


def test_a_bots_production_bridge_admits_only_its_sources_and_survives_maintenance() -> None:
    address = "production.bot.test"
    host = ProxyHost({WEB_ADDRESS: "unrelated"})
    proxy = TraefikProxy(host)
    proxy.switch(address, GENERATION, 1, "bot", 8787, private=True, bridge=STUDIO)

    def door() -> dict[str, object]:
        http = json.loads(routes_of(host)[address].partition("\n")[2])["http"]
        assert http["middlewares"][address + BRIDGE_SUFFIX] == {"ipAllowList": {"sourceRange": list(STUDIO)}}
        return http["routers"][address + BRIDGE_SUFFIX]

    route = proxy.read().route_of(address)
    assert route.bridge == STUDIO and is_loaded_as_written(route)
    assert door()["entryPoints"] == [BRIDGE]
    proxy.edit(address, "closing", 2, route.installed, BACK_SOON, private=True, bridge=route.bridge)
    assert proxy.read().route_of(address).bridge == STUDIO
    proxy.edit(address, "opening", 3, proxy.read().route_of(address).installed, "bot", 8787, private=True, bridge=STUDIO)
    assert door()["service"] == "opening"


@pytest.mark.parametrize(
    ("address", "private", "bridge"),
    [("testing.bot.test", True, STUDIO), ("production.bot.test", False, STUDIO), ("production.bot.test", True, ())],
)
def test_no_bridge_opens_for_testing_a_public_route_or_a_product_naming_no_sources(
    address: str, private: bool, bridge: tuple[str, ...]
) -> None:
    host = ProxyHost({WEB_ADDRESS: "unrelated"})
    TraefikProxy(host).switch(address, GENERATION, 1, "bot", private=private, bridge=bridge)
    assert BRIDGE_SUFFIX not in routes_of(host)[address]
    assert TraefikProxy(host).read().route_of(address).bridge == ()


@pytest.mark.parametrize(("field", "value"), [("service", WEB_ADDRESS), ("entryPoints", ["web"])])
def test_a_bridge_router_sending_callers_elsewhere_or_listening_publicly_is_reported(field: str, value: object) -> None:
    address = "production.bot.test"
    host = ProxyHost({WEB_ADDRESS: "unrelated"})
    TraefikProxy(host).switch(address, GENERATION, 1, "bot", private=True, bridge=STUDIO)
    loaded = json.loads(host.loaded)
    loaded["routers"][f"{address}{BRIDGE_SUFFIX}{FROM_ROUTES_FILE}"][field] = value
    host.loaded = json.dumps(loaded)
    with pytest.raises(ProxyError, match="bridge route"):
        lane_route(host, address)


@pytest.mark.parametrize("status", ["disabled", "warning"])
def test_a_declared_bridge_the_proxy_has_not_enabled_keeps_the_lane_from_reading_green(status: str) -> None:
    from launchplane.instance import LaneReading
    from launchplane.judge import Kind, route_findings

    address = "production.bot.test"
    host = ProxyHost({WEB_ADDRESS: "unrelated"})
    proxy = TraefikProxy(host)
    proxy.switch(address, GENERATION, 1, "bot", 8787, private=True, bridge=STUDIO)
    lane = LaneReading("bot", "production", proxy.read().route_of(address))
    assert not [finding for finding in route_findings(lane, private=True) if finding.kind is Kind.BRIDGE_CLOSED]
    loaded = json.loads(host.loaded)
    loaded["routers"][f"{address}{BRIDGE_SUFFIX}{FROM_ROUTES_FILE}"]["status"] = status
    host.loaded = json.dumps(loaded)
    route = proxy.read().route_of(address)
    assert is_loaded_as_written(route)
    [disabled] = [
        finding
        for finding in route_findings(LaneReading("bot", "production", route), private=True)
        if finding.kind is Kind.BRIDGE_CLOSED
    ]
    assert "8787" in disabled.sentence


def test_the_proxy_says_whether_it_listens_for_bridge_callers() -> None:
    host = ProxyHost({WEB_ADDRESS: "unrelated"})
    assert TraefikProxy(host).has_bridge_listener()
    host.bridge_listener = False
    assert not TraefikProxy(host).has_bridge_listener()


def test_a_fresh_bot_whose_discord_ack_comes_after_its_web_part_answers_passes_within_the_heartbeat_deadline() -> None:
    host = ProxyHost({})
    now = 0.0
    polls: list[float] = []

    def answer(container: str, command: list[str]) -> CommandResult:
        assert container == PROXY_NAME and command[-1].endswith("/health")
        polls.append(now)
        gateway = {"reason": "recent_ack" if now >= 20 else "connecting"}
        return CommandResult(0, json.dumps({"status": "ok", "components": {"discord": {"status": "ok", "gateway": gateway}}}))

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    host.run_in = answer
    TraefikProxy(host, sleep=advance, clock=lambda: now).heartbeat("candidate", "/health", 8787, wait=True)
    assert polls[-1] >= 20
    now = 0.0
    host.run_in = lambda container, command: CommandResult(0, json.dumps({"status": "ok"}))
    with pytest.raises(CheckFailed, match="no recent Discord acknowledgement"):
        TraefikProxy(host, sleep=advance, clock=lambda: now).heartbeat("candidate", "/health", 8787, wait=True)
    assert now >= 90
