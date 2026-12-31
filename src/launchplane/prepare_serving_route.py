import argparse
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from ipaddress import IPv4Address
from pathlib import Path
from typing import Annotated, Never
from urllib.parse import urlsplit

import docker
from docker.errors import DockerException
from docker.models.containers import Container
from docker.models.networks import Network
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from launchplane.adoption import COMPOSE_PROJECT_LABEL, SWARM_SERVICE_LABEL, serving_container
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import PRODUCT_LABEL, ContainerHostError
from launchplane.gate import LOST
from launchplane.instance import LaneRoute, RouteStatus, WebAlias, WrittenRoute, events_port_for, new_generation, web_address_of
from launchplane.judge import is_loaded_as_written
from launchplane.proxy import (
    INSTANCE_HEADER,
    LOADED_ROUTES_URL,
    PROXY_NAME,
    PROXY_UPLINK,
    CheckFailed,
    LoadedBalancer,
    LoadedRouter,
    ProxyError,
    TraefikProxy,
    health_status_ok,
    health_url,
)
from launchplane.public_check import lane_public_host, public_url

type Name = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")]


class PreparationError(Exception):
    pass


def refuse(reason: str) -> Never:
    raise PreparationError(reason)


class Site(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
    docker_id: str
    address: str
    production_alias: WebAlias | None = None
    web: Name
    ingress: Name
    routers: Annotated[tuple[str, ...], Field(min_length=1)]
    overlay: Name
    origin_port: int = Field(default=14443, ge=1024, le=65535)
    web_port: int = Field(default=8069, ge=1, le=65535)
    events: bool = True
    health: str = "/web/health"

    @property
    def hostname(self) -> str:
        if not (host := lane_public_host(self.address)) or public_url(self.address).path not in ("", "/"):
            refuse("Use the public HTTPS site root.")
        if host == self.production_alias:
            refuse("Use a different production alias from the public hostname.")
        return host

    @property
    def rule_name(self) -> str:
        return f"launchplane-{self.product}"

    @property
    def web_rules(self) -> tuple[str, ...]:
        host = f"Host(`{self.hostname}`)"
        return host, f"{host} && PathPrefix(`/`)"


class Router(LoadedRouter):
    priority: int = 0
    middlewares: list[str] = Field(default_factory=list)
    tls: dict[str, object] | None = None

    @property
    def precedence(self) -> int:
        return self.priority or len(self.rule.encode())


class LegacyBalancer(LoadedBalancer):
    model_config = ConfigDict(extra="allow", frozen=True)


class LegacyService(BaseModel):
    load_balancer: LegacyBalancer = Field(alias="loadBalancer")


class Ingress(BaseModel):
    routers: dict[str, Router]
    services: dict[str, LegacyService | dict[str, object]]


def events_rules(hostname: str) -> tuple[str, ...]:
    host = f"Host(`{hostname}`)"
    return f"{host} && PathPrefix(`/websocket`)", f"{host} && (Path(`/websocket`) || PathPrefix(`/websocket/`))"


def qualify(value: str, name: str) -> str:
    return value if "@" in value else f"{value}@{name.rpartition('@')[2]}"


def qualified_tls(tls: dict[str, object] | None, name: str) -> dict[str, object] | None:
    if tls and isinstance(options := tls.get("options"), str) and options not in ("", "default"):
        return {**tls, "options": qualify(options, name)}
    return tls


def invoke(command: list[str]) -> str:
    if not (path := shutil.which(command[0])):
        refuse(f"The operator host needs {command[0]}.")
    return subprocess.run([path, *command[1:]], check=True, capture_output=True, text=True, timeout=20).stdout  # noqa: S603


def overlay_ip(container: Container, overlay: Network) -> IPv4Address:
    endpoint: Mapping[str, object] = container.attrs["NetworkSettings"]["Networks"].get(overlay.name, {})
    address = endpoint.get("IPAddress")
    if container.status != "running" or endpoint.get("NetworkID") != overlay.id or not isinstance(address, str) or not address:
        refuse(f"{container.name} must be running on the expected overlay.")
    return IPv4Address(address)


def read_site(host: ContainerHost, site: Site) -> tuple[Network, Container, Container]:
    info = host.client.info()
    swarm = info.get("Swarm", {})
    if info.get("ID") != site.docker_id or swarm.get("LocalNodeState") != "active":
        refuse("Docker did not identify the expected Swarm host.")
    if swarm.get("Nodes") != 1:
        refuse("This Swarm has another server, so Docker can't say what else is on the ingress network.")
    web = serving_container(host, site.web)
    ingress = host.client.containers.get(site.ingress)
    network = host.client.networks.get(site.overlay)
    if (
        ingress.name != site.ingress
        or web.id == ingress.id
        or PRODUCT_LABEL in web.labels
        or network.attrs.get("Driver") != "overlay"
        or not network.attrs.get("Attachable")
    ):
        refuse("The source must be the old web container and a separate ingress on an attachable overlay.")
    return network, web, ingress


# The proxy believes what anything on this network says about a visitor's address.
def refuse_neighbors(host: ContainerHost, overlay: Network, web: Container, ingress: Container) -> None:
    ours = {(label, web.labels[label]) for label in (COMPOSE_PROJECT_LABEL, SWARM_SERVICE_LABEL) if web.labels.get(label)}
    known = {web.id, ingress.id}
    others = sorted(
        str(each.name)
        for each in host.client.containers.list(filters={"network": str(overlay.id)})
        if each.id not in known and each.name != PROXY_NAME and not ours & each.labels.items()
    )
    if others:
        refuse(f"The network {overlay.name} must hold only this site. It also has {', '.join(others)}.")


def ingress_rule(host: ContainerHost, site: Site, web_ip: IPv4Address, *, cut: bool) -> dict[str, object]:
    answer = host.run_in(site.ingress, ["wget", "-q", "-O", "-", "-T", "4", LOADED_ROUTES_URL])
    if not answer.succeeded:
        refuse("The ingress did not answer its existing local Traefik API.")
    ingress = Ingress.model_validate_json(answer.output)
    match = f"Host(`{site.hostname}`)"
    selected = {name: router for name, router in ingress.routers.items() if name in site.routers and "@" in name}
    web_router = next((row for row in selected.values() if row.rule in site.web_rules), None)
    if web_router is None or len(selected) != len(site.routers):
        refuse("Select the existing full-host ingress routers and any events routers.")
    if site.events != any(row.rule in events_rules(site.hostname) for row in selected.values()):
        refuse("Select a dedicated legacy events router when events are enabled, or disable the separate events listener.")
    installed = ingress.routers.get(f"{site.rule_name}@file")
    if cut != (installed is not None) or (installed and (installed.rule != match or installed.status != RouteStatus.ENABLED)):
        refuse("The ingress override is missing, inactive, or already installed. Use stage before and check after the cut.")
    expected = {
        name
        for name, row in ingress.routers.items()
        if match in row.rule and set(row.listeners).intersection(web_router.listeners) and name != f"{site.rule_name}@file"
    }
    if expected != selected.keys():
        refuse("Select all legacy routers for this hostname on its HTTPS entry point.")
    check_competing(site, ingress, selected, web_router)
    middleware, tls = router_policy(site, ingress, selected, web_router, web_ip)
    router: dict[str, object] = {
        "rule": match,
        "entryPoints": web_router.listeners,
        "service": site.rule_name,
        "priority": max(row.precedence for row in selected.values()) + 1,
    }
    if middleware:
        router["middlewares"] = middleware
    if tls is not None:
        router["tls"] = tls
    return {
        "http": {
            "routers": {site.rule_name: router},
            "services": {
                site.rule_name: {
                    "loadBalancer": {
                        "serversTransport": site.rule_name,
                        "servers": [{"url": f"https://{PROXY_NAME}:443"}],
                    }
                }
            },
            "serversTransports": {site.rule_name: {"insecureSkipVerify": True}},
        }
    }


def check_competing(site: Site, ingress: Ingress, selected: dict[str, Router], web_router: Router) -> None:
    for name, other in ingress.routers.items():
        if (
            name not in selected
            and name != f"{site.rule_name}@file"
            and other.precedence >= web_router.precedence
            and set(other.listeners).intersection(web_router.listeners)
        ):
            literal = re.match(r"^Host\(`([a-zA-Z0-9.-]+)`\)(?:$| && )", other.rule)
            if (
                literal is None
                or literal[1].lower() == site.hostname
                or ("||" in other.rule and other.rule not in events_rules(literal[1]))
            ):
                refuse(f"The ingress operator must account for overlapping router {name}.")


def router_policy(
    site: Site,
    ingress: Ingress,
    selected: dict[str, Router],
    web_router: Router,
    web_ip: IPv4Address,
) -> tuple[list[str], dict[str, object] | None]:
    primary = next(name for name, row in selected.items() if row is web_router)
    middleware = [qualify(each, primary) for each in web_router.middlewares]
    tls = qualified_tls(web_router.tls, primary)
    defaults: dict[str, object] = {
        "passHostHeader": True,
        "serversTransport": "",
        "strategy": "wrr",
        "responseForwarding": {"flushInterval": "100ms"},
    }
    for name, router in selected.items():
        service = ingress.services.get(qualify(router.service, name))
        if not isinstance(service, LegacyService):
            refuse(f"{name} needs one direct legacy service.")
        if any(
            value is not None and value != defaults.get(key) and (key, value) != ("serversTransport", "default@internal")
            for key, value in (service.load_balancer.model_extra or {}).items()
        ):
            refuse(f"The ingress operator must preserve the custom load balancer options for {name}.")
        target = urlsplit(service.load_balancer.servers[0].url)
        port = site.web_port if router.rule in site.web_rules else events_port_for(site.web_port)
        if (
            router.status != RouteStatus.ENABLED
            or target.scheme != "http"
            or target.hostname not in (site.web, str(web_ip))
            or (target.port or 80) != port
            or target.path not in ("", "/")
            or target.query
            or target.fragment
            or target.username is not None
        ):
            refuse(f"{name} does not serve the intended web listener.")
        if (
            not router.listeners
            or router.listeners != web_router.listeners
            or qualified_tls(router.tls, name) != tls
            or [qualify(each, name) for each in router.middlewares] != middleware
            or router.rule not in (*site.web_rules, *events_rules(site.hostname))
        ):
            refuse("The ingress operator must preserve this site's differing path, TLS or middleware policy.")
    return middleware, tls


def open_proxy(
    host: ContainerHost,
    site: Site,
    overlay: Network,
    *,
    cut: bool,
) -> TraefikProxy:
    proxy = TraefikProxy.on_control(host, site.origin_port)
    existing = host.find_container(PROXY_NAME)
    if existing is None and cut:
        refuse("The prepared Launchplane proxy is missing.")
    if existing is not None:
        host.client.networks.get(PROXY_UPLINK)
    helper = proxy.helper()
    trust = "--entrypoints.web.forwardedheaders.trustedips="
    # Docker gives the ingress another address when the server restarts, so trust the network it stays on.
    addresses = ",".join(row["Subnet"] for row in overlay.attrs["IPAM"]["Config"])
    command = [f"{flag},{addresses}" if flag.startswith(trust) else flag for flag in helper.command]
    helper = replace(helper, command=[*command, "--entrypoints.web.forwardedheaders.notappendxforwardedfor=true"])
    if existing is None:
        host.ensure_helper(helper)
        proxy.start()
        existing = host.client.containers.get(PROXY_NAME)
    config = existing.attrs["Config"]
    members = existing.attrs["NetworkSettings"]["Networks"]
    bindings = existing.attrs["HostConfig"]["PortBindings"]
    mounts = {mount["Name"]: mount["Destination"] for mount in existing.attrs["Mounts"] if mount["Type"] == "volume"}
    if (
        config.get("Image") != helper.image
        or config.get("Cmd") != helper.command
        or bindings != {"443/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(site.origin_port)}]}
        or not set(helper.networks) <= members.keys() <= {*helper.networks, overlay.name}
        or mounts != helper.volumes
    ):
        refuse("The Launchplane proxy has different settings. It was left in place.")
    if existing.status != "running":
        if cut:
            refuse("The prepared Launchplane proxy is stopped.")
        host.ensure_helper(helper)
        proxy.start()
        existing.reload()
    if overlay.name not in members:
        if cut:
            refuse("The prepared proxy has lost its overlay attachment.")
        read_route(proxy, web_address_of(site.product, "production"))
        invoke(["docker", "--host", f"unix://{host.address}", "network", "connect", "--gw-priority=-1", site.overlay, PROXY_NAME])
        existing.reload()
    overlay_ip(existing, overlay)
    return proxy


def read_route(proxy: TraefikProxy, lane: str) -> LaneRoute:
    seen = proxy.read()
    if (seen.written.keys() | seen.loaded.keys()) - {lane}:
        refuse("Launchplane already has another route on this host.")
    return seen.route_of(lane)


def stage_route(proxy: TraefikProxy, site: Site, started: datetime, *, cut: bool) -> None:
    proxy = replace(proxy, production_alias=site.production_alias)
    lane = web_address_of(site.product, "production")
    route = read_route(proxy, lane)
    file = route.file
    missing = file is None and route.loaded is None
    if not (missing and not cut) and (
        not isinstance(file, WrittenRoute)
        or not file.identified
        or file.private
        or file.bridge
        or file.alias != site.production_alias
        or (file.container, file.port, file.events, file.public_host) != (site.web, site.web_port, site.events, site.hostname)
    ):
        refuse("The installed route differs from the legacy route. It was left in place.")
    restarted = isinstance(file, WrittenRoute) and started.replace(microsecond=0) > file.written_at
    if restarted and cut:
        refuse(f"{site.web} restarted or was replaced after preparation. Undo the cut and run stage again.")
    if missing or restarted:
        edited = proxy.edit(
            lane,
            new_generation(),
            1,
            route.installed.rstrip("\n"),
            site.web,
            site.web_port,
            events=site.events,
            public_host=site.hostname,
        )
        if edited == LOST:
            refuse("The route changed while it was being prepared.")
    proxy.await_route(lane, site.web, enabled=True, port=site.web_port, events=site.events, public_host=site.hostname)
    if not is_loaded_as_written(proxy.read().route_of(lane)):
        refuse("The live route differs from the route on disk.")


def check_page(proxy: TraefikProxy, site: Site, label: str) -> None:
    if problem := proxy.why_web_address_fails(site.hostname, site.web, site.web_port, site.health):
        refuse(f"{label}: {problem.why}")


def check_overlay(host: ContainerHost, site: Site) -> None:
    answer = host.run_in(
        site.ingress,
        [
            "wget",
            "-T",
            "5",
            "-S",
            "-O",
            "/dev/null",
            "--no-check-certificate",
            "--header",
            f"Host: {site.hostname}",
            f"https://{PROXY_NAME}{site.health}",
        ],
    )
    stamp = rf"(?im)^\s*{INSTANCE_HEADER}:\s*{re.escape(site.web)}\s*$"
    if not answer.succeeded or not re.search(stamp, answer.output):
        refuse("The ingress did not identify the web container over the overlay.")


def check_outside(site: Site) -> None:
    response = invoke(
        [
            "curl",
            "--disable",
            "--silent",
            "--show-error",
            "--max-time",
            "8",
            "--output",
            "/dev/null",
            "--write-out",
            f"%{{http_code}}\n%header{{{INSTANCE_HEADER.lower()}}}",
            health_url(public_url(site.address), site.health).geturl(),
        ]
    )
    status, _, instance = response.partition("\n")
    if not health_status_ok(int(status)) or instance.strip() != site.web:
        refuse("Outside HTTPS did not identify the legacy container through Launchplane.")


def prepare(host: ContainerHost, site: Site, worker: str | None) -> None:
    if not site.health.startswith("/") or site.health.startswith("//") or "#" in site.health:
        refuse("Use a health path on the site.")
    cut = worker is not None
    overlay, web, ingress = read_site(host, site)
    web_at = web.attrs["State"]["StartedAt"]
    overlay_ip(ingress, overlay)
    refuse_neighbors(host, overlay, web, ingress)
    rule = ingress_rule(host, site, overlay_ip(web, overlay), cut=cut)
    if not cut:
        current = host.read_once(None, storage=False)
        if current.instances or current.background_services or current.data_sets:
            refuse("This host already has a managed lane or data set.")
    proxy = open_proxy(host, site, overlay, cut=cut)
    stage_route(proxy, site, datetime.fromisoformat(web_at), cut=cut)
    check_page(proxy, site, "Private origin")
    if site.events:
        proxy.check_websocket(site.web, site.web_port)
    check_overlay(host, site)
    if worker is not None:
        check_page(TraefikProxy(host, direct_origin=worker), site, "Worker origin")
        check_outside(site)
    if serving_container(host, site.web).id != web.id:
        refuse("The legacy web container was replaced during preparation.")
    web.reload()
    ingress.reload()
    overlay_ip(ingress, overlay)
    if web.attrs["State"]["StartedAt"] != web_at:
        refuse("The web container restarted during the checks.")
    if cut:
        sys.stdout.write("Private, worker and outside checks identify the same legacy web container.\n")
    else:
        sys.stdout.write(json.dumps(rule, indent=2) + "\n")
        sys.stderr.write(
            f"Private checks passed. Install this as {site.rule_name}.yml in the watched ingress directory.\n"
            "Before takeover, remove that same file to undo the cut.\n"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage and check the legacy site without editing ingress.")
    parser.add_argument("action", choices=("stage", "check"))
    parser.add_argument("settings", type=Path)
    parser.add_argument("--docker-socket", type=Path, default=Path("/var/run/docker.sock"))
    parser.add_argument("--worker-origin")
    args = parser.parse_args()
    try:
        site = Site.model_validate_json(args.settings.read_text())
        worker: str | None = args.worker_origin
        origin = urlsplit(worker or "")
        if args.action == "check" and (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username is not None
            or origin.port not in (None, 443)
            or origin.path not in ("", "/")
            or origin.query
            or origin.fragment
        ):
            refuse("Supply the assigned worker HTTPS origin on port 443.")
        if args.action == "stage" and worker is not None:
            refuse("Give the worker origin to check after the cut.")
        with closing(ContainerHost(docker.DockerClient(base_url=f"unix://{args.docker_socket}"), str(args.docker_socket))) as host:
            prepare(host, site, worker)
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"Preparation stopped: {error.stderr.strip() or error}\n")
    except (
        PreparationError,
        DockerException,
        ContainerHostError,
        ProxyError,
        CheckFailed,
        subprocess.TimeoutExpired,
        ValueError,
        OSError,
    ) as error:
        parser.exit(1, f"Preparation stopped: {error}\n")


if __name__ == "__main__":
    main()
