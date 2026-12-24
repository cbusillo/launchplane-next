import json
import socket
from hashlib import sha256
from ipaddress import IPv4Address
from typing import Final

from launchplane.test_settings import TestEndpoint

TRAEFIK_IMAGE: Final = "traefik:v3.7.18"
EGRESS_OUTSIDE: Final = "launchplane-job-egress-outside"
EGRESS_RULES: Final = "/etc/launchplane-jobs.yml"
EGRESS_STAMP: Final = "launchplane.job-egress"
READY_ENTRYPOINT: Final = "routes-ready"


def egress_name(background_service: str) -> str:
    return f"{background_service}-egress"


class DestinationUnavailable(ValueError):
    pass


def command_for(endpoints: tuple[TestEndpoint, ...], *, verify_routes: bool = False) -> list[str]:
    return [
        "traefik",
        f"--providers.file.filename={EGRESS_RULES}",
        *(f"--entrypoints.port-{port}.address=:{port}" for port in sorted({endpoint.port for endpoint in endpoints})),
        *readiness_flags(endpoints, verify_routes=verify_routes),
    ]


def readiness_flags(endpoints: tuple[TestEndpoint, ...], *, verify_routes: bool = False) -> list[str]:
    if not verify_routes and uses_pinned_https(endpoints):
        return []
    used = {endpoint.port for endpoint in endpoints}
    port = next(port for port in range(65535, 0, -1) if port not in used)
    return [
        "--ping=true",
        "--ping.manualrouting=true",
        f"--ping.entrypoint={READY_ENTRYPOINT}",
        f"--entrypoints.{READY_ENTRYPOINT}.address=127.0.0.1:{port}",
    ]


def addresses_for(endpoint: TestEndpoint) -> tuple[IPv4Address, ...]:
    if endpoint.address is not None:
        return (endpoint.address,)
    try:
        _canonical, _aliases, answers = socket.gethostbyname_ex(endpoint.hostname)
    except OSError:
        answers = []
    addresses = {IPv4Address(answer) for answer in answers}
    if not addresses or not all(address.is_global for address in addresses):
        raise DestinationUnavailable(
            f"The outside connection could not resolve {endpoint.hostname} to a public IPv4 address. "
            "Check the service hostname or declare its private source address."
        )
    return tuple(sorted(addresses))


def egress_revision(endpoints: tuple[TestEndpoint, ...], *, verify_routes: bool = False) -> str:
    if uses_pinned_https(endpoints):
        return sha256(routes_for(endpoints, verify_routes=verify_routes)).hexdigest()
    declaration = [endpoint.model_dump(mode="json") for endpoint in endpoints]
    return sha256(json.dumps(declaration, sort_keys=True).encode()).hexdigest()


def uses_pinned_https(endpoints: tuple[TestEndpoint, ...]) -> bool:
    return all(endpoint.address is not None and not endpoint.private for endpoint in endpoints)


def routes_for(endpoints: tuple[TestEndpoint, ...], *, verify_routes: bool = False) -> bytes:
    routers: dict[str, object] = {}
    services: dict[str, object] = {}
    for number, endpoint in enumerate(endpoints):
        name = f"endpoint-{number}"
        routers[name] = {
            "entryPoints": [f"port-{endpoint.port}"],
            "rule": "HostSNI(`*`)" if endpoint.private else f"HostSNI(`{endpoint.hostname}`)",
            "service": name,
            **({} if endpoint.private else {"tls": {"passthrough": True}}),
        }
        services[name] = {
            "loadBalancer": {"servers": [{"address": f"{address}:{endpoint.port}"} for address in addresses_for(endpoint)]}
        }
    config: dict[str, object] = {"tcp": {"routers": routers, "services": services}}
    if verify_routes or not uses_pinned_https(endpoints):
        config["http"] = {
            "routers": {"routes-ready": {"entryPoints": [READY_ENTRYPOINT], "rule": "Path(`/ping`)", "service": "ping@internal"}}
        }
    return json.dumps(config, sort_keys=True).encode()
