import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

import pytest
from aiohttp import ClientResponse, ClientSession

from launchplane.instance import PageState, ProxySeen, WrittenRoute
from launchplane.proxy import INSTANCE_HEADER, public_page_failure
from tests import test_updating as updating
from tests.pretend_host import GENERATION, WEB_ADDRESS, PretendProxy

if TYPE_CHECKING:
    from launchplane.instance import PageFailure


def response(container: str | None) -> MagicMock:
    reply = MagicMock(spec=ClientResponse)
    reply.status = 200
    reply.headers = {INSTANCE_HEADER: container} if container else {}
    reply.content = MagicMock(readexactly=AsyncMock(return_value=b"Product homepage"))
    request = MagicMock()
    request.__aenter__.return_value = reply
    return request


def serve_without_header(proxy: PretendProxy, old: str) -> None:
    read = proxy.read

    def read_route() -> ProxySeen:
        seen = read()
        route = seen.written[WEB_ADDRESS]
        if isinstance(route, WrittenRoute) and route.container == old:
            return replace(seen, written={WEB_ADDRESS: replace(route, identified=False)})
        return seen

    proxy.read = read_route

    def visit(web_address: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        assert port == 80
        with patch.object(ClientSession, "get", return_value=response(None if container == old else container)):
            return asyncio.run(public_page_failure(web_address, container, AsyncMock(return_value="Product homepage"), health_path))

    proxy.why_web_address_fails = visit


def test_an_odoo_update_can_copy_the_serving_data_set_behind_a_headerless_route() -> None:
    lanes, proxy, old = updating.serving()
    serve_without_header(proxy, old)
    moved = lanes.move(updating.BUILD_B, GENERATION, 1, updating.first())
    assert moved.container_receiving_visitors == proxy.loaded_to(WEB_ADDRESS) != old
    assert updating.copy_on(proxy).data_set == moved.data_set


@pytest.mark.parametrize(
    ("returns_to", "healthy", "state"),
    [
        (WEB_ADDRESS, "ok", None),
        (WEB_ADDRESS, "another build", PageState.WRONG),
        ("another-site.example", "ok", PageState.REDIRECTED),
    ],
)
def test_a_lane_may_send_a_visitor_only_to_its_own_sign_in(returns_to: str, healthy: str, state: PageState | None) -> None:
    health, page = response("candidate"), response("candidate")
    health.__aenter__.return_value.content.readexactly.return_value = healthy.encode()
    leaving = urlencode({"redirect_uri": f"https://{returns_to}/auth_oauth/signin"})
    page.__aenter__.return_value.status = 303
    page.__aenter__.return_value.headers["Location"] = f"https://sign-in.example/authorize?{leaving}"
    with patch.object(ClientSession, "get", side_effect=[health, page]):
        failure = asyncio.run(public_page_failure(WEB_ADDRESS, "candidate", AsyncMock(return_value="ok"), "/health"))
    assert (failure and failure.state) == state
