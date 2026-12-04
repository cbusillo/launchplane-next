import asyncio
import socket
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from unittest.mock import MagicMock, patch

import pytest
from aiohttp import ClientResponse, ClientSession, ThreadedResolver
from aiohttp.abc import ResolveResult

from launchplane.public_check import REFERENCE, Outcome, PublicAddressError, PublicResolver, Target, check_products

SITE = "https://example.com"
OTHER_SITE = "https://example.org"


@dataclass(frozen=True)
class Page:
    status: int
    body: bytes = b"<title>Product</title>"
    location: str = ""


def run_checks(pages: Mapping[str, Page | Exception], targets: dict[int, Target]) -> dict[int, tuple[Outcome, str]]:
    @asynccontextmanager
    async def get(url: str, *, allow_redirects: bool) -> AsyncGenerator[ClientResponse]:
        assert not allow_redirects
        page = pages[url]
        if isinstance(page, Exception):
            raise page
        reply = MagicMock(spec=ClientResponse)
        reply.status = page.status
        reply.headers = {"Location": page.location} if page.location else {}
        reply.content.readexactly.side_effect = asyncio.IncompleteReadError(page.body, 65536)
        yield reply

    with patch.object(ClientSession, "get", side_effect=get) as requested:
        results = asyncio.run(check_products(targets))
    assert sum(call.args == (REFERENCE,) for call in requested.call_args_list) == 1
    return {number: (result.outcome, result.reason) for number, result in results.items()}


@pytest.mark.parametrize("failure", [TimeoutError(), socket.gaierror(socket.EAI_NONAME, "no address")])
def test_transport_failure_uses_an_independent_reference_even_for_one_product(failure: Exception) -> None:
    targets = {1: Target(SITE, "/")}
    assert run_checks({SITE: failure, REFERENCE: Page(204)}, targets) == {1: (Outcome.DOWN, "Site unreachable")}
    assert run_checks({SITE: failure, REFERENCE: TimeoutError()}, targets) == {1: (Outcome.STUCK, "Internet check unavailable")}


def test_shared_product_outage_stays_red_and_http_failure_does_not_need_a_reference() -> None:
    targets = {1: Target(SITE, "/"), 2: Target(OTHER_SITE, "/")}
    pages = {SITE: TimeoutError(), OTHER_SITE: TimeoutError(), REFERENCE: Page(204)}
    assert run_checks(pages, targets) == {1: (Outcome.DOWN, "Site unreachable"), 2: (Outcome.DOWN, "Site unreachable")}
    assert run_checks({SITE: Page(503), REFERENCE: TimeoutError()}, {1: targets[1]}) == {1: (Outcome.DOWN, "Site returned HTTP 503")}


@pytest.mark.parametrize(
    ("page", "outcome"),
    [
        (Page(200), Outcome.HEALTHY),
        (Page(200, b" "), Outcome.DOWN),
        (Page(200, b"<title>Welcome to nginx!</title>"), Outcome.DOWN),
        (Page(204), Outcome.DOWN),
        (Page(403), Outcome.DOWN),
    ],
)
def test_public_root_uses_the_lane_page_rule(page: Page, outcome: Outcome) -> None:
    assert run_checks({SITE: page, REFERENCE: Page(204)}, {1: Target(SITE, "/")})[1][0] is outcome


@pytest.mark.parametrize("status", [401, 403])
def test_protected_root_needs_a_successful_public_health_path(status: int) -> None:
    targets = {1: Target(SITE, "/health")}
    pages = {SITE: Page(status), f"{SITE}/health": Page(204), REFERENCE: Page(204)}
    assert run_checks(pages, targets) == {1: (Outcome.HEALTHY, "")}
    pages[f"{SITE}/health"] = Page(503)
    assert run_checks(pages, targets) == {1: (Outcome.DOWN, "Health path returned HTTP 503")}


def test_cross_origin_redirect_is_reported_without_visiting_it() -> None:
    pages = {SITE: Page(301, location="/welcome"), f"{SITE}/welcome": Page(302, location=OTHER_SITE), REFERENCE: Page(204)}
    assert run_checks(pages, {1: Target(SITE, "/")}) == {1: (Outcome.DOWN, "Redirected")}


@pytest.mark.parametrize("private", ["127.0.0.1", "::ffff:127.0.0.1", "169.254.169.254", "224.0.0.1"])
def test_mixed_dns_answer_refuses_the_entire_destination(private: str) -> None:
    answers = [
        ResolveResult(hostname="example.com", host=host, port=443, family=socket.AF_UNSPEC, proto=0, flags=0)
        for host in ("93.184.215.14", private)
    ]

    async def resolve() -> None:
        with patch.object(ThreadedResolver, "resolve", return_value=answers), pytest.raises(PublicAddressError):
            await PublicResolver().resolve("example.com", 443)

    asyncio.run(resolve())
