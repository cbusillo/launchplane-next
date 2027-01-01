import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from http.client import HTTPConnection, HTTPException
from typing import Any, Final, cast
from urllib.parse import urlsplit

from docker.models.containers import Container
from pydantic import TypeAdapter

from launchplane.act import EVERY_LANE, Lanes
from launchplane.container_host import ALWAYS_RUNS, ContainerHost, HelperContainer, helper_options, visible_log_tail
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, attempting
from launchplane.instance import BACK_SOON
from launchplane.product import Product
from launchplane.proxy import (
    BRIDGE_PORT,
    CHECK_REQUEST_SECONDS,
    PRODUCT_HTTPS_PORT,
    PROXY,
    PROXY_NAME,
    Loaded,
    ProxyError,
    TraefikProxy,
)
from launchplane.secret_boundary import cleaned

# The new proxy is made beside the old one, takes its name while the old one still serves, and only then its port. It may
# start by itself only once it passed its checks, so after a power cut the old one comes back. Every step can be cut off
# anywhere: the names and restart policies on the server say what is left to do.
NEXT: Final = f"{PROXY_NAME}-next"
BEFORE: Final = f"{PROXY_NAME}-before"
# It failed and nobody was told yet. Once the message is out it gets its last name.
WENT_BACK: Final = f"{PROXY_NAME}-went-back"
FAILED: Final = f"{PROXY_NAME}-failed"
UNPROVEN: Final = "no"
# Docker's stubs ask for a retry count too, which this policy has none of.
PROVEN_POLICY: Final[Any] = {"Name": ALWAYS_RUNS}
LOOPBACK_ADDRESS: Final = "127.0.0.1"
# The old proxy takes no new visitor while it finishes with the ones it has.
STOP_SECONDS: Final = 1
ANSWER_SECONDS: Final = 10
RETURN_SECONDS: Final = 60
# The first Docker API that takes the network a container's ports are opened on.
GATEWAY_API: Final = "1.48"
PORT_BINDINGS: Final = TypeAdapter(dict[str, list[dict[str, str]] | None])


class SwapFailed(Exception):
    pass


def proxy_version(image: str) -> str:
    return image.partition("@")[0].partition(":v")[2]


def settings_of(container: Container, part: str) -> dict[str, Any]:
    # noinspection PyUnnecessaryCast
    return cast(dict[str, Any], container.attrs[part])


def port_bindings(helper: HelperContainer) -> dict[str, list[dict[str, str]]]:
    asked = {inside: outside if isinstance(outside, tuple) else ("", outside) for inside, outside in helper.ports.items()}
    return {f"{inside}/tcp": [{"HostIp": address, "HostPort": str(port)}] for inside, (address, port) in asked.items()}


# Behind another proxy, or behind the control site's door, the proxy keeps to its local port: 443 is taken.
def wanted_proxy(running: Container) -> HelperContainer:
    bindings = PORT_BINDINGS.validate_python(settings_of(running, "HostConfig")["PortBindings"] or {})
    for binding in bindings.get(f"{PRODUCT_HTTPS_PORT}/tcp") or []:
        if binding["HostIp"] == LOOPBACK_ADDRESS:
            return replace(PROXY, ports={PRODUCT_HTTPS_PORT: (LOOPBACK_ADDRESS, int(binding["HostPort"]))})
    return PROXY


# A network somebody connected it to is theirs, and stays as it is.
def runs_as(container: Container, helper: HelperContainer) -> bool:
    config, host = settings_of(container, "Config"), settings_of(container, "HostConfig")
    mounts = {mount["Name"]: mount["Destination"] for mount in container.attrs["Mounts"] if mount["Type"] == "volume"}
    return (
        (config["Image"], config["Cmd"], mounts) == (helper.image, helper.command, helper.volumes)
        and host["PortBindings"] == port_bindings(helper)
        and set(helper.networks) <= settings_of(container, "NetworkSettings")["Networks"].keys()
    )


def restart_policy(container: Container) -> str:
    return str(settings_of(container, "HostConfig")["RestartPolicy"]["Name"])


def is_current(container: Container) -> bool:
    return restart_policy(container) == ALWAYS_RUNS and runs_as(container, wanted_proxy(container))


def failed_proxy(host: ContainerHost) -> Container | None:
    return host.find_container(WENT_BACK) or host.find_container(FAILED)


# What the proxy sends to whom, and which of the names visitors use answered.
@dataclass(frozen=True)
class Answers:
    routes: Mapping[str, Loaded]
    good: frozenset[str]
    bad: frozenset[str] = frozenset()

    def lost(self, now: Answers) -> list[str]:
        changed = {name for name, route in self.routes.items() if now.routes.get(name) != route}
        return sorted(changed | (self.good - now.good))


# Launchplane is no caller the bot knows, so the proxy's refusal is the right answer. Another one means another route.
def bridge_status(proxy: TraefikProxy) -> int | None:
    address = urlsplit(proxy.attached_address or os.environ.get("LAUNCHPLANE_CONTAINER_HOST", "")).hostname
    connection = HTTPConnection(address or LOOPBACK_ADDRESS, BRIDGE_PORT, timeout=CHECK_REQUEST_SECONDS)
    try:
        connection.request("GET", "/")
        return connection.getresponse().status
    except OSError, HTTPException:
        return None
    finally:
        connection.close()


def read_answers(proxy: TraefikProxy, lanes: Lanes) -> Answers:
    seen, deadline = proxy.read(), time.monotonic() + ANSWER_SECONDS
    if not seen.runs:
        raise ProxyError("The proxy is not running.")
    routes = dict(seen.enabled_routes())
    others: dict[str, tuple[str, int, str]] = {}
    for address, route in routes.items():
        if route.alias:
            described = lanes.description_of(address.split(".")[1])
            path = described.health_path if isinstance(described, Product) else "/"
            others[route.alias] = (route.container, route.port, path)
    # The lanes' own check leaves a lane on Back soon out.
    others |= {
        route.public_host or address: (route.container, route.port, "/")
        for address, route in routes.items()
        if route.container == BACK_SOON and not route.private
    }
    answers = {name: failure is None for name, failure in lanes.web_address_failures(seen, EVERY_LANE, deadline).items()}
    answers |= {name: failure is None for name, failure in proxy.check_web_addresses(others, deadline).items()}
    good = {name for name, answered in answers.items() if answered}
    bad = frozenset(answers) - good
    # A server may keep Launchplane off the port, or have a proxy from before it. Neither is a reason to wait.
    if any(route.bridge for route in routes.values()):
        status = bridge_status(proxy) or ("open" if proxy.has_bridge_listener() else None)
        good |= {f"port {BRIDGE_PORT} ({status})"} if status else set()
    return Answers(seen.loaded, frozenset(good), bad)


def join_network(host: ContainerHost, network: str, settings: Mapping[str, Any]) -> None:
    api = host.client.api
    joining = {"GwPriority": settings.get("GwPriority") or 0, "Aliases": [PROXY_NAME]}
    answer = api.post(
        f"{api.base_url}/v{GATEWAY_API}/networks/{network}/connect",
        json={"Container": NEXT, "EndpointConfig": joining},
        timeout=api.timeout,
    )
    answer.raise_for_status()


def make_ready(host: ContainerHost, running: Container, helper: HelperContainer) -> None:
    with attempting("Making the new proxy", host.address):
        host.prepare_helper(helper)
        for name in (NEXT, WENT_BACK, FAILED):
            if (earlier := host.find_container(name)) is not None:
                earlier.remove(force=True)
        host.create(replace(helper_options(helper), container=NEXT, restart=UNPROVEN))
        for network, settings in settings_of(running, "NetworkSettings")["Networks"].items():
            if network not in helper.networks:
                join_network(host, network, settings)


def switch(host: ContainerHost) -> Container:
    with attempting("Switching to the new proxy", host.address):
        old, new = host.client.containers.get(PROXY_NAME), host.client.containers.get(NEXT)
        old.rename(BEFORE)
        new.rename(PROXY_NAME)
        old.stop(timeout=STOP_SECONDS)
        new.start()
    return new


def go_back(host: ContainerHost, *, failed: bool) -> None:
    with attempting("Putting the old proxy back", host.address):
        new, old = host.find_container(PROXY_NAME), host.find_container(BEFORE)
        if old is None:
            return
        if new is not None:
            new.stop(timeout=STOP_SECONDS)
        old.start()
        if new is not None and failed:
            new.rename(WENT_BACK)
        elif new is not None:
            new.remove(force=True)
        old.rename(PROXY_NAME)


# An update that was cut off before the new proxy was proven goes back and is tried again another time.
def settle(host: ContainerHost) -> None:
    with attempting("Looking for an unfinished proxy update", host.address):
        if (old := host.find_container(BEFORE)) is not None:
            new = host.find_container(PROXY_NAME)
            if new is not None and new.status == "running" and restart_policy(new) == ALWAYS_RUNS:
                old.remove(force=True)
            else:
                go_back(host, failed=False)
        elif (ahead := host.find_container(NEXT)) is not None:
            ahead.remove(force=True)


# The container itself is asked, not its name: by now somebody else may have given the name back to the old proxy.
def require_running(host: ContainerHost, new: Container) -> None:
    with attempting("Reading the new proxy", host.address):
        new.reload()
    if new.status != "running":
        reason = f"it stopped with exit code {settings_of(new, 'State')['ExitCode']}"
        raise SwapFailed(reason)


def await_answers(
    host: ContainerHost, new: Container, before: Answers, read: Callable[[], Answers], sleep: Callable[[float], None]
) -> None:
    deadline = time.monotonic() + ANSWER_SECONDS
    while True:
        try:
            lost = before.lost(read())
            problem = f"no answer for {', '.join(lost)}"
        except (ContainerHostError, ProxyError) as error:
            lost, problem = [PROXY_NAME], str(error)
        require_running(host, new)
        if not lost:
            return
        if time.monotonic() >= deadline:
            raise SwapFailed(problem)
        sleep(0.5)


# The server may have stopped answering between the stop and the start, so this doesn't give up at the first try.
def return_to_old(host: ContainerHost, *, failed: bool, sleep: Callable[[float], None]) -> None:
    deadline = time.monotonic() + RETURN_SECONDS
    while True:
        try:
            go_back(host, failed=failed)
            return
        except ContainerHostError:
            if time.monotonic() >= deadline:
                raise
            sleep(1)


# Asked once the old proxy serves again, so no visitor waits for it. A visit explains no failure, and only visits have StartUTC.
def last_words(host: ContainerHost) -> str:
    try:
        with attempting("Reading the log of the new proxy", host.address):
            if (new := host.find_container(WENT_BACK)) is None:
                return "none"
            host.read_secrets()
            said = [line for line in visible_log_tail(new).strip().split("\n") if '"StartUTC":' not in line]
    except ContainerHostError:
        return "not readable"
    return "\n".join(said) or "none"


def replace_proxy(
    host: ContainerHost, before: Answers, read: Callable[[], Answers], sleep: Callable[[float], None] = time.sleep
) -> None:
    with attempting("Reading the proxy", host.address):
        running = host.client.containers.get(PROXY_NAME)
        wanted = wanted_proxy(running)
    make_ready(host, running, wanted)
    try:
        new = switch(host)
        await_answers(host, new, before, read, sleep)
    # Whatever went wrong, the sites are behind a proxy nobody has checked.
    except Exception as error:
        failed = isinstance(error, (ContainerHostRefused, SwapFailed))
        return_to_old(host, failed=failed, sleep=sleep)
        if failed:
            reason = cleaned(f"{error}. Its last lines: {last_words(host)}", host.secrets_seen())
            raise SwapFailed(reason) from error
        raise
    with attempting("Removing the old proxy", host.address):
        host.client.containers.get(PROXY_NAME).update(restart_policy=PROVEN_POLICY)  # pyright: ignore[reportUnknownMemberType]
        host.client.containers.get(BEFORE).remove(force=True)
