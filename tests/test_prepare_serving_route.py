import json
from ipaddress import IPv4Address
from unittest.mock import Mock
from urllib.parse import urlunsplit

import pytest

from launchplane.container_host import CommandResult, ContainerHost
from launchplane.prepare_serving_route import PreparationError, Site, ingress_rule, refuse_neighbors


def proposed_rule(
    *,
    events: bool = True,
    selected_events: bool = True,
    other: str | None = None,
    options: dict[str, object] | None = None,
    repeated: dict[str, object] | None = None,
    events_path: str = "PathPrefix(`/websocket`)",
    web_policy: dict[str, object] | None = None,
) -> dict[str, object]:
    names = ("web@file", "events@file") if selected_events else ("web@file",)
    if repeated is not None:
        names = (*names, "again@docker")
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
    web: dict[str, object] = {"rule": host_rule, "entryPoints": ["websecure"], "status": "enabled", "service": "web"} | (
        web_policy or {}
    )
    routers: dict[str, dict[str, object]] = {"web@file": web}
    if selected_events:
        routers["events@file"] = web | {"rule": f"{host_rule} && {events_path}", "service": "events"}
    if repeated is not None:
        routers["again@docker"] = web | {"service": "web@file"} | repeated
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


@pytest.mark.parametrize("label", ["com.docker.compose.project", "com.docker.swarm.service.name"])
def test_another_products_container_on_the_shared_network_stops_the_preparation(label: str) -> None:
    def container(name: str, labels: dict[str, str]) -> Mock:
        row = Mock(id=name, labels=labels)
        row.name = name
        return row

    web, ingress = container("web", {label: "shop"}), container("old-proxy", {})
    ours = [web, ingress, container("launchplane-proxy", {}), container("shop-part", {label: "shop"})]
    host = Mock()
    host.client.containers.list.return_value = ours
    refuse_neighbors(host, Mock(), web, ingress)
    host.client.containers.list.return_value = [*ours, container("bakery-web", {label: "bakery"}), container("loose", {})]
    with pytest.raises(PreparationError, match="It also has bakery-web, loose"):
        refuse_neighbors(host, Mock(), web, ingress)


def test_stage_requires_the_events_listener_when_it_routes_websockets_separately() -> None:
    with pytest.raises(PreparationError, match="dedicated legacy events router"):
        proposed_rule(selected_events=False)

    assert proposed_rule(events=False, selected_events=False)


def test_the_override_refuses_to_overtake_an_unknown_ingress_rule() -> None:
    with pytest.raises(PreparationError, match="overlapping router custom"):
        proposed_rule(other="HostRegexp(`.+`) && PathPrefix(`/web/database`)")

    with pytest.raises(PreparationError, match="overlapping router custom"):
        proposed_rule(other="Host(`another.example.invalid`) && Path(`/a`) || PathPrefix(`/`)")

    assert proposed_rule(other="Host(`another.example.invalid`)")
    assert proposed_rule(other="Host(`another.example.invalid`) && (Path(`/websocket`) || PathPrefix(`/websocket/`))")


@pytest.mark.parametrize("options", [{"passHostHeader": False}, {"serversTransport": "custom@file"}])
def test_the_override_does_not_drop_a_legacy_transport_policy(options: dict[str, object]) -> None:
    with pytest.raises(PreparationError, match="custom load balancer options"):
        proposed_rule(options=options)


def test_two_legacy_routers_to_the_same_page_do_not_stop_the_move() -> None:
    events = "(Path(`/websocket`) || PathPrefix(`/websocket/`))"

    assert proposed_rule(repeated={}, events_path=events) == proposed_rule(events_path=events)


@pytest.mark.parametrize(
    ("difference", "reason"),
    [
        ({"service": "events@file"}, "intended web listener"),
        ({"middlewares": ["private"]}, "differing path, TLS or middleware policy"),
        ({"tls": {"options": "strict"}}, "differing path, TLS or middleware policy"),
    ],
)
def test_a_second_legacy_router_with_its_own_policy_is_not_dropped(difference: dict[str, object], reason: str) -> None:
    with pytest.raises(PreparationError, match=reason):
        proposed_rule(repeated=difference)


def test_the_same_tls_name_from_two_providers_is_not_one_policy() -> None:
    with pytest.raises(PreparationError, match="differing path, TLS or middleware policy"):
        proposed_rule(web_policy={"tls": {"options": "strict"}}, selected_events=False, events=False, repeated={})
