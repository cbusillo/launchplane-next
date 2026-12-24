import json
from ipaddress import IPv4Address
from unittest.mock import Mock
from urllib.parse import urlunsplit

import pytest

from launchplane.container_host import CommandResult, ContainerHost
from launchplane.prepare_serving_route import PreparationError, Site, ingress_rule


def proposed_rule(
    *,
    events: bool = True,
    selected_events: bool = True,
    other: str | None = None,
    options: dict[str, object] | None = None,
) -> dict[str, object]:
    names = ("web@file", "events@file") if selected_events else ("web@file",)
    site = Site(
        product="fixture",
        docker_id="fixture",
        address="https://fixture.example.invalid",
        web="legacy-web",
        ingress="legacy-ingress",
        routers=names,
        overlay="legacy-overlay",
        events=events,
    )
    host_rule = f"Host(`{site.hostname}`)"
    web: dict[str, object] = {"rule": host_rule, "entryPoints": ["websecure"], "status": "enabled", "service": "web"}
    routers: dict[str, dict[str, object]] = {"web@file": web}
    if selected_events:
        routers["events@file"] = web | {"rule": f"{host_rule} && PathPrefix(`/websocket`)", "service": "events"}
    if other is not None:
        routers["custom@file"] = web | {"rule": other, "priority": 700}
    services = {
        f"{name}@file": {
            "loadBalancer": {
                "servers": [{"url": urlunsplit(("http", f"{site.web}:{port}", "", "", ""))}],
                **(options or {}),
            }
        }
        for name, port in (("web", 8069), ("events", 8072))
    }
    host = Mock(spec=ContainerHost)
    host.run_in.return_value = CommandResult(0, json.dumps({"routers": routers, "services": services}))
    return ingress_rule(host, site, IPv4Address("192.0.2.10"), cut=False)


def test_stage_requires_the_events_listener_when_it_routes_websockets_separately() -> None:
    with pytest.raises(PreparationError, match="dedicated legacy events router"):
        proposed_rule(selected_events=False)

    assert proposed_rule(events=False, selected_events=False)


def test_the_override_refuses_to_overtake_an_unknown_ingress_rule() -> None:
    with pytest.raises(PreparationError, match="overlapping router custom"):
        proposed_rule(other="HostRegexp(`.+`) && PathPrefix(`/web/database`)")

    assert proposed_rule(other="Host(`another.example.invalid`)")


@pytest.mark.parametrize("options", [{"passHostHeader": False}, {"serversTransport": "custom@file"}])
def test_the_override_does_not_drop_a_legacy_transport_policy(options: dict[str, object]) -> None:
    with pytest.raises(PreparationError, match="custom load balancer options"):
        proposed_rule(options=options)
