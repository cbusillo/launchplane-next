from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, cast
from unittest.mock import Mock

import pytest
from docker import DockerClient
from docker.errors import APIError, NotFound
from requests import ConnectionError as NoConnection

from launchplane import proxy_swap
from launchplane.container_host import ContainerHost, HelperContainer, RunOptions, helper_options
from launchplane.instance import LoadedRoute, ProxySeen, RouteStatus
from launchplane.proxy import PROXY, PROXY_NAME, ProxyError
from launchplane.proxy_swap import (
    BEFORE,
    FAILED,
    NEXT,
    WENT_BACK,
    Answers,
    SwapFailed,
    port_bindings,
    replace_proxy,
    runs_as,
    settle,
)

OLD = replace(PROXY, image="traefik:v3.0.0")
SITE = {"production.site.test": LoadedRoute("web", RouteStatus.ENABLED)}


# As Traefik writes a visit, and why it can't start.
SAID = (
    b'{"RequestHost":"visitor.example","StartUTC":"2027-01-01T03:32:03.7Z","request_X-Launchplane-Probe":"\xc2\x85visitor.example"}',
    b'{"level":"error","error":"cannot start with hunter2","time":"2027-01-01T03:32:00Z","message":"Command error"}',
)


class PowerCut(BaseException):
    pass


# One name each, one owner of a port, and what is told to stay on comes back after a power cut if it ever ran.
@dataclass
class Server:
    made: list[Proxy] = field(default_factory=list["Proxy"])
    steps: int = 0
    fails_at: int = 0
    failure: Callable[[], BaseException] = PowerCut
    joined: list[tuple[str, object]] = field(default_factory=list[tuple[str, object]])

    def step(self) -> None:
        self.steps += 1
        if self.steps == self.fails_at:
            raise self.failure()

    def get(self, name: str) -> Proxy:
        if found := next((each for each in self.made if each.name == name), None):
            return found
        raise NotFound(name)

    def create(self, options: RunOptions) -> Proxy:
        made = Proxy(self, options)
        self.made.append(made)
        return made

    def serving(self) -> list[Proxy]:
        return [each for each in self.made if each.status == "running"]

    def names(self) -> dict[str, str]:
        return {each.name: each.status for each in self.made}

    def lose_power(self) -> None:
        self.fails_at = 0
        for each in self.made:
            each.status = "exited"
        for each in reversed(self.made):
            if each.policy == "always" and each.ran and not self.serving():
                each.status = "running"


@dataclass
class Proxy:
    server: Server
    options: RunOptions
    status: str = "created"
    ran: bool = False
    exit_code: int = 0
    log: bytes | Exception = b""
    extra: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])

    def __post_init__(self) -> None:
        self.name, self.policy, self.labels = self.options.container, self.options.restart, self.options.labels

    @property
    def attrs(self) -> dict[str, Any]:
        helper = HelperContainer("", "", [], [], ports=self.options.ports)
        return {
            "State": {"ExitCode": self.exit_code},
            "Config": {"Image": self.options.image, "Cmd": self.options.command},
            "HostConfig": {"PortBindings": port_bindings(helper), "RestartPolicy": {"Name": self.policy}},
            "NetworkSettings": {"Networks": {name: {} for name in self.options.networks} | self.extra},
            "Mounts": [{"Type": "volume", "Name": name, "Destination": path} for name, path in self.options.volumes.items()],
        }

    def reload(self) -> None:
        if self not in self.server.made:
            reason = f"No such container: {self.name}"
            raise NotFound(reason)

    def logs(self, tail: int) -> bytes:
        if isinstance(self.log, Exception):
            raise self.log
        return b"".join(self.log.splitlines(keepends=True)[-tail:])

    def rename(self, name: str) -> None:
        assert name not in self.server.names()
        self.name = name
        self.server.step()

    def start(self) -> None:
        if self.status != "running":
            if self.server.serving():
                raise APIError("port is already allocated")
            self.status, self.ran = "running", True
        self.server.step()

    def stop(self, timeout: int) -> None:
        assert timeout
        self.status = "exited"
        self.server.step()

    def update(self, restart_policy: dict[str, str]) -> None:
        self.policy = restart_policy["Name"]
        self.server.step()

    def remove(self, *, force: bool) -> None:
        assert force
        self.server.made.remove(self)
        self.server.step()


@pytest.fixture
def server() -> Server:
    server = Server()
    server.create(helper_options(OLD)).start()
    server.steps = 0
    return server


@pytest.fixture
def host(server: Server, monkeypatch: pytest.MonkeyPatch) -> ContainerHost:
    def join(url: str, *, json: object, timeout: object) -> Mock:
        assert timeout
        server.joined.append((url, json))
        return Mock()

    host = ContainerHost(cast(DockerClient, Mock(containers=server, api=Mock(base_url="https://server:2396", post=join))), "server")
    monkeypatch.setattr(host, "prepare_helper", Mock())
    monkeypatch.setattr(host, "create", server.create)
    monkeypatch.setattr(host, "read_secrets", lambda: host.secrets.seen)
    monkeypatch.setattr(proxy_swap, "ANSWER_SECONDS", 0)
    return host


# The site answers through any proxy, or only through the old one.
def visitor(server: Server, *, works: bool = True) -> Callable[[], Answers]:
    def read() -> Answers:
        good = works or server.get(PROXY_NAME).options.image == OLD.image
        return Answers(SITE, frozenset(["site.example"] if good else []))

    return read


def swap(host: ContainerHost, read: Callable[[], Answers]) -> None:
    replace_proxy(host, read(), read, sleep=Mock())


def test_the_new_proxy_takes_over_and_nothing_else_is_left(server: Server, host: ContainerHost) -> None:
    swap(host, visitor(server))
    assert server.names() == {PROXY_NAME: "running"}
    assert runs_as(host.client.containers.get(PROXY_NAME), PROXY)


def test_an_address_that_stops_answering_brings_the_old_proxy_back(server: Server, host: ContainerHost) -> None:
    with pytest.raises(SwapFailed, match=r"site\.example"):
        swap(host, visitor(server, works=False))
    assert server.names() == {PROXY_NAME: "running", WENT_BACK: "exited"}
    assert server.get(PROXY_NAME).options.image == OLD.image
    assert proxy_swap.failed_proxy(host) is server.get(WENT_BACK)
    server.lose_power()
    assert [each.name for each in server.serving()] == [PROXY_NAME]


def test_a_route_the_new_proxy_does_not_load_counts_as_lost() -> None:
    assert Answers(SITE, frozenset()).lost(Answers({}, frozenset())) == list(SITE)
    # One that was already failing is no reason to go back.
    assert not Answers(SITE, frozenset()).lost(Answers(SITE, frozenset(["another.example"])))


def test_a_proxy_that_cannot_start_goes_back(server: Server, host: ContainerHost) -> None:
    server.fails_at, server.failure = 4, partial(APIError, "cannot start")
    with pytest.raises(SwapFailed, match="cannot start"):
        swap(host, visitor(server))
    assert server.names() == {PROXY_NAME: "running", WENT_BACK: "exited"}


@pytest.mark.parametrize("works", [True, False])
@pytest.mark.parametrize("power", [True, False], ids=["power cut", "Launchplane stopped"])
def test_an_update_cut_off_after_any_step_ends_with_one_working_proxy(
    server: Server, host: ContainerHost, *, works: bool, power: bool
) -> None:
    for step in range(1, 20):
        server.made.clear()
        server.create(helper_options(OLD)).start()
        server.steps, server.fails_at = 0, step
        try:
            swap(host, visitor(server, works=works))
        except PowerCut:
            pass
        except SwapFailed:
            break
        else:
            break
        server.fails_at = 0
        if power:
            server.lose_power()
            [serving] = server.serving()
            assert works or serving.options.image == OLD.image, f"The bad proxy came up by itself after step {step}."
        settle(host)
        settle(host)
        names = server.names()
        assert names.pop(PROXY_NAME) == "running", step
        # A proxy that failed stays as the mark that it did. One that was only cut off leaves nothing.
        assert names in ({}, {WENT_BACK: "exited"}), step
        assert not works or not names, step
        # Whichever comes up by itself, visitors reach their site.
        assert visitor(server, works=works)().good, step
    else:
        pytest.fail("The update never ended.")
    assert server.steps > 4


def test_a_server_that_stops_answering_halfway_gets_its_old_proxy_back_and_no_failure(server: Server, host: ContainerHost) -> None:
    server.fails_at, server.failure = 3, NoConnection
    with pytest.raises(proxy_swap.ContainerHostError):
        swap(host, visitor(server))
    assert server.names() == {PROXY_NAME: "running"}


def test_an_answer_nobody_expected_after_the_switch_goes_back_too(server: Server, host: ContainerHost) -> None:
    def read() -> Answers:
        if server.steps:
            raise LookupError("no database")
        return Answers(SITE, frozenset())

    with pytest.raises(LookupError):
        swap(host, read)
    assert server.names() == {PROXY_NAME: "running"}
    assert server.get(PROXY_NAME).options.image == OLD.image


def test_a_good_update_stays_when_the_old_proxy_could_not_be_removed(server: Server, host: ContainerHost) -> None:
    server.fails_at, server.failure = 5, NoConnection
    with pytest.raises(proxy_swap.ContainerHostError):
        swap(host, visitor(server))
    server.fails_at = 0
    settle(host)
    assert server.names() == {PROXY_NAME: "running"}
    assert server.get(PROXY_NAME).options.image == PROXY.image


def test_a_proxy_behind_another_keeps_its_local_port_and_that_network(server: Server, host: ContainerHost) -> None:
    server.made.clear()
    behind = server.create(helper_options(replace(OLD, ports={443: ("127.0.0.1", 14443)})))
    behind.extra["front"] = {"GwPriority": -1}
    behind.start()
    swap(host, visitor(server))
    assert server.get(PROXY_NAME).options.ports == {443: ("127.0.0.1", 14443)}
    [(url, asked)] = server.joined
    assert url.endswith("/networks/front/connect")
    assert asked == {"Container": NEXT, "EndpointConfig": {"GwPriority": -1, "Aliases": [PROXY_NAME]}}


@pytest.mark.parametrize(
    "different",
    [
        replace(PROXY, image="traefik:v0"),
        replace(PROXY, command=[*PROXY.command, "--new=1"]),
        replace(PROXY, ports={443: 443}),
        replace(PROXY, volumes={}),
        replace(PROXY, quiet_networks=[]),
    ],
    ids=["image", "command", "ports", "volumes", "networks"],
)
def test_any_different_setting_makes_a_proxy_due(server: Server, different: HelperContainer) -> None:
    host = cast(Any, server.create(helper_options(different)))
    assert not runs_as(host, PROXY)


@pytest.mark.parametrize("readable", [True, False])
def test_a_proxy_that_stops_goes_back_at_once_and_says_why_without_a_secret(
    server: Server, host: ContainerHost, monkeypatch: pytest.MonkeyPatch, *, readable: bool
) -> None:
    # It doesn't wait for answers that can't come from a server without sites.
    monkeypatch.setattr(proxy_swap, "ANSWER_SECONDS", 60)
    known: set[str] = set()

    def read_secrets() -> None:
        assert server.serving(), "Visitors wait for a log to be read."
        known.add("hunter2")

    monkeypatch.setattr(host, "read_secrets", read_secrets)
    monkeypatch.setattr(host, "secrets_seen", lambda: frozenset(known))

    def read() -> Answers:
        if (running := server.get(PROXY_NAME)).options.image == PROXY.image:
            running.status, running.exit_code = "exited", 41
            running.log = b"\n".join(SAID) if readable else NoConnection()
        return Answers({}, frozenset())

    with pytest.raises(SwapFailed, match="41") as failure:
        replace_proxy(host, Answers({}, frozenset()), read, sleep=Mock(side_effect=AssertionError("It waited.")))
    assert ("cannot start with" in str(failure.value)) == readable
    assert not [private for private in ("hunter2", "visitor.example") if private in str(failure.value)]
    assert server.names() == {PROXY_NAME: "running", WENT_BACK: "exited"}
    assert server.get(PROXY_NAME).options.image == OLD.image


def test_an_update_undone_by_somebody_else_says_the_new_proxy_is_gone(server: Server, host: ContainerHost) -> None:
    def read() -> Answers:
        if server.get(PROXY_NAME).options.image == PROXY.image:
            settle(host)
        return Answers(SITE, frozenset())

    with pytest.raises(SwapFailed):
        swap(host, read)
    assert server.names() == {PROXY_NAME: "running"}
    assert server.get(PROXY_NAME).options.image == OLD.image


def test_a_stopped_proxy_gives_no_answers() -> None:
    proxy = Mock(read=Mock(return_value=ProxySeen(runs=False, back_soon_runs=False)))
    with pytest.raises(ProxyError, match="not running"):
        proxy_swap.read_answers(proxy, Mock())


def test_a_new_try_clears_the_mark_of_an_earlier_failure(server: Server, host: ContainerHost) -> None:
    server.create(replace(helper_options(OLD), container=FAILED))
    swap(host, visitor(server))
    assert BEFORE not in server.names()
    assert server.names() == {PROXY_NAME: "running"}
