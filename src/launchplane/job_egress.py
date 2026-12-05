import json
from typing import Final

from launchplane.test_settings import TestEndpoint

TRAEFIK_IMAGE: Final = "traefik:v3.7.18"
EGRESS_OUTSIDE: Final = "launchplane-job-egress-outside"
EGRESS_RULES: Final = "/etc/launchplane-jobs.yml"
EGRESS_STAMP: Final = "launchplane.job-egress"


def egress_name(background_service: str) -> str:
    return f"{background_service}-egress"


def command_for(endpoints: tuple[TestEndpoint, ...]) -> list[str]:
    return [
        "traefik",
        f"--providers.file.filename={EGRESS_RULES}",
        *(f"--entrypoints.port-{port}.address=:{port}" for port in sorted({endpoint.port for endpoint in endpoints})),
    ]


def routes_for(endpoints: tuple[TestEndpoint, ...]) -> bytes:
    routers: dict[str, object] = {}
    services: dict[str, object] = {}
    for number, endpoint in enumerate(endpoints):
        name = f"endpoint-{number}"
        routers[name] = {
            "entryPoints": [f"port-{endpoint.port}"],
            "rule": f"HostSNI(`{endpoint.hostname}`)",
            "service": name,
            "tls": {"passthrough": True},
        }
        services[name] = {"loadBalancer": {"servers": [{"address": f"{endpoint.address}:{endpoint.port}"}]}}
    return json.dumps({"tcp": {"routers": routers, "services": services}}, sort_keys=True).encode()
