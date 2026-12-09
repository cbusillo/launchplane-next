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


def egress_name(background_service: str) -> str:
    return f"{background_service}-egress"


class DestinationUnavailable(ValueError):
    pass


def command_for(endpoints: tuple[TestEndpoint, ...]) -> list[str]:
    return [
        "traefik",
        f"--providers.file.filename={EGRESS_RULES}",
        *(f"--entrypoints.port-{port}.address=:{port}" for port in sorted({endpoint.port for endpoint in endpoints})),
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
            f"Testing could not resolve {endpoint.hostname} to a public IPv4 address. "
            "Check the service hostname or declare its private source address."
        )
    return tuple(sorted(addresses))


def egress_revision(endpoints: tuple[TestEndpoint, ...]) -> str:
    if all(endpoint.address is not None and not endpoint.private for endpoint in endpoints):
        return sha256(routes_for(endpoints)).hexdigest()
    declaration = [endpoint.model_dump(mode="json") for endpoint in endpoints]
    return sha256(json.dumps(declaration, sort_keys=True).encode()).hexdigest()


def routes_for(endpoints: tuple[TestEndpoint, ...]) -> bytes:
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
    return json.dumps({"tcp": {"routers": routers, "services": services}}, sort_keys=True).encode()
