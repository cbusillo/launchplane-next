import json
import socket
from ipaddress import IPv4Address
from typing import Final

from launchplane.test_settings import TestEndpoint, TestServiceEndpoint

TRAEFIK_IMAGE: Final = "traefik:v3.7.18"
EGRESS_OUTSIDE: Final = "launchplane-job-egress-outside"
EGRESS_RULES: Final = "/etc/launchplane-jobs.yml"
EGRESS_STAMP: Final = "launchplane.job-egress"


def egress_name(background_service: str) -> str:
    return f"{background_service}-egress"


type TestingEndpoint = TestEndpoint | TestServiceEndpoint


class DestinationUnavailable(ValueError):
    pass


def command_for(endpoints: tuple[TestingEndpoint, ...]) -> list[str]:
    return [
        "traefik",
        f"--providers.file.filename={EGRESS_RULES}",
        *(f"--entrypoints.port-{port}.address=:{port}" for port in sorted({endpoint.port for endpoint in endpoints})),
    ]


def address_for(endpoint: TestingEndpoint) -> IPv4Address:
    if isinstance(endpoint, TestEndpoint):
        return endpoint.address
    if endpoint.private_address is not None:
        return endpoint.private_address
    try:
        answers = socket.getaddrinfo(endpoint.hostname, endpoint.port, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except OSError:
        answers = []
    addresses = {IPv4Address(answer[4][0]) for answer in answers}
    if not addresses or not all(address.is_global for address in addresses):
        raise DestinationUnavailable(
            f"Testing could not resolve {endpoint.hostname} to a public IPv4 address. "
            "Check the service hostname or declare its private source address."
        )
    return min(addresses)


def routes_for(endpoints: tuple[TestingEndpoint, ...]) -> bytes:
    routers: dict[str, object] = {}
    services: dict[str, object] = {}
    for number, endpoint in enumerate(endpoints):
        name = f"endpoint-{number}"
        private = isinstance(endpoint, TestServiceEndpoint) and endpoint.private_address is not None
        routers[name] = {
            "entryPoints": [f"port-{endpoint.port}"],
            "rule": "HostSNI(`*`)" if private else f"HostSNI(`{endpoint.hostname}`)",
            "service": name,
            **({} if private else {"tls": {"passthrough": True}}),
        }
        services[name] = {"loadBalancer": {"servers": [{"address": f"{address_for(endpoint)}:{endpoint.port}"}]}}
    return json.dumps({"tcp": {"routers": routers, "services": services}}, sort_keys=True).encode()
