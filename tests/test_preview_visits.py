import json
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import CommandResult
from launchplane.instance import LoadedRoute, ProxySeen, RouteStatus, WrittenRoute, web_address_of
from launchplane.proxy import PROBE_HEADER, has_open_page, lane_visits, route_body, written_route_from_file


def test_preview_idle_time_comes_from_visitors_and_ignores_internal_checks() -> None:
    preview = web_address_of("fixture", "preview-3")
    opened = datetime(2026, 12, 8, 15, tzinfo=UTC)
    lines = [
        {"RequestHost": preview, "StartUTC": opened.isoformat()},
        {"RequestHost": preview, "StartUTC": "2026-12-10T15:00:00Z", f"request_{PROBE_HEADER}": "1"},
        {"RequestHost": web_address_of("fixture", "production"), "StartUTC": "2026-12-10T15:00:00Z"},
        {"RequestHost": preview, "StartUTC": "invalid"},
    ]
    log = "\n".join(json.dumps(line) for line in lines)
    assert lane_visits(log, {}) == {
        ("fixture", "preview-3"): opened,
        ("fixture", "production"): datetime(2026, 12, 10, 15, tzinfo=UTC),
    }


def test_a_visit_to_the_public_preview_address_keeps_that_preview_awake() -> None:
    opened = datetime(2026, 12, 8, 15, tzinfo=UTC)
    route = WrittenRoute("preview", opened, public_host="pr-3.shop-preview.example")
    routes = ProxySeen(runs=True, back_soon_runs=True, written={web_address_of("fixture", "preview-3"): route})
    log = json.dumps({"RequestHost": "pr-3.shop-preview.example:443", "StartUTC": opened.isoformat()})
    assert lane_visits(log, routes.lanes_by_public_host()) == {("fixture", "preview-3"): opened}
    assert not lane_visits(log, {})


def test_existing_preview_routes_remain_readable_after_visit_logging_is_added() -> None:
    preview = web_address_of("fixture", "preview-3")
    written_at = datetime(2026, 12, 8, tzinfo=UTC)
    old = route_body(preview, "fixture-preview", preview, 80, True, visit_log=False)
    current = route_body(preview, "fixture-preview", preview, 80, True)
    assert written_route_from_file(old, preview, written_at) == written_route_from_file(current, preview, written_at)


def test_a_prelaunch_route_with_visit_logging_remains_readable_for_retirement() -> None:
    production = web_address_of("fixture", "production")
    route = route_body(production, "site", production, 80, True, noindex=True, visit_log=True)
    found = written_route_from_file(route, production, datetime.now(UTC))
    assert isinstance(found, WrittenRoute) and found.container == "site"


@pytest.mark.parametrize(("line", "is_open"), [("0200000A:1F88 0300000A:D431 01", True), ("0200000A:1F85 0300000A:D432 01", False)])
def test_an_open_odoo_page_is_a_live_connection_to_the_events_port(line: str, is_open: bool) -> None:
    preview = web_address_of("fixture", "preview-3")
    listening = "0: 00000000:1F88 00000000:0000 0A 0"
    host = Mock()
    host.run_in.return_value = CommandResult(0, f"sl local rem st\n{listening}\n1: {line} 0")
    route = WrittenRoute("web", datetime.now(UTC), events=True)
    loaded = LoadedRoute("web", RouteStatus.ENABLED)
    assert has_open_page(host, preview, ProxySeen(True, True, {preview: route}, {preview: loaded})) is is_open


def test_a_server_names_every_preview_that_left_anything_there() -> None:
    client = Mock()
    labels = {"launchplane.product": "shop", "launchplane.lane": "preview-3"}
    container: dict[str, object] = {
        "Names": ["/web"],
        "Image": "site",
        "ImageID": "sha256:1",
        "State": "exited",
        "Labels": labels,
        "Mounts": [],
        "NetworkSettings": {"Networks": {}},
    }
    client.api.containers.return_value = [container, container | {"Labels": labels | {"launchplane.lane": "testing"}}]
    volume = {"Name": "data", "Labels": labels | {"launchplane.lane": "preview-12"}}
    client.api.volumes.return_value = {"Volumes": [volume]}
    networks = [
        labels | {"launchplane.lane": "preview-15"},
        {"launchplane.product": "other", "launchplane.lane": "preview-99"},
        None,
    ]
    client.api.networks.return_value = [{"Name": "net", "Internal": True, "Options": None, "Labels": each} for each in networks]
    assert ContainerHost(client, "fixture").previews_of("shop") == {3, 12, 15}
