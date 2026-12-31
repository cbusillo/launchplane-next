import asyncio
import errno
import socket
import ssl
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from unittest.mock import MagicMock, patch

import pytest
from aiohttp import (
    ClientConnectorCertificateError,
    ClientConnectorDNSError,
    ClientResponse,
    ClientSession,
    ThreadedResolver,
)
from aiohttp.abc import ResolveResult

from launchplane.proxy import BACK_SOON_BODY
from launchplane.public_check import (
    NO_CONNECTION_OPENED,
    REFERENCE,
    SITE_UNREACHABLE,
    Outcome,
    PublicAddressError,
    PublicResolver,
    Result,
    Target,
    check_products,
    public_preview_host,
)

SITE = "https://example.com"
OTHER_SITE = "https://example.org"
NO_OPEN_FILES = OSError(errno.EMFILE, "Too many open files")


@dataclass(frozen=True)
class Page:
    status: int
    body: bytes = b"<title>Product</title>"
    location: str = ""


def run_two_names(pages: Mapping[str, Page | Exception], path: str = "/") -> tuple[tuple[Outcome, str], tuple[Outcome, str]]:
    site = sweep(pages, {1: Target(SITE, path, second_name="example.org")})[1]
    assert site.second is not None
    return (site.outcome, site.reason), (site.second.outcome, site.second.reason)


def sweep(
    pages: Mapping[str, Page | Exception],
    targets: dict[int, Target],
    *,
    later_reference: Page | Exception | None = None,
) -> dict[int, Result]:
    reference_reads = 0

    @asynccontextmanager
    async def get(url: str, *, allow_redirects: bool) -> AsyncGenerator[ClientResponse]:
        nonlocal reference_reads
        assert not allow_redirects
        page = pages[url]
        if url == REFERENCE:
            reference_reads += 1
            if reference_reads > 1 and later_reference is not None:
                page = later_reference
        if isinstance(page, Exception):
            raise page
        reply = MagicMock(spec=ClientResponse)
        reply.status = page.status
        reply.headers = {"Location": page.location} if page.location else {}
        reply.content.readexactly.side_effect = asyncio.IncompleteReadError(page.body, 65536)
        yield reply

    with patch.object(ClientSession, "get", side_effect=get) as requested:
        results = asyncio.run(check_products(targets))
    if later_reference is not None:
        assert sum(call.args == (REFERENCE,) for call in requested.call_args_list) == 2
        assert requested.call_args_list[-1].args == (REFERENCE,)
    return results


def run_checks(
    pages: Mapping[str, Page | Exception],
    targets: dict[int, Target],
    *,
    later_reference: Page | Exception | None = None,
) -> dict[int, tuple[Outcome, str]]:
    results = sweep(pages, targets, later_reference=later_reference)
    return {number: (result.outcome, result.reason) for number, result in results.items()}


@pytest.mark.parametrize("failure", [TimeoutError(), socket.gaierror(socket.EAI_NONAME, "no address")])
def test_transport_failure_uses_an_independent_reference_even_for_one_product(failure: Exception) -> None:
    targets = {1: Target(SITE, "/")}
    assert run_checks({SITE: failure, REFERENCE: Page(204)}, targets) == {1: (Outcome.DOWN, SITE_UNREACHABLE)}
    assert run_checks({SITE: failure, REFERENCE: TimeoutError()}, targets) == {1: (Outcome.STUCK, "Internet check unavailable")}


@pytest.mark.parametrize("failure", [NO_OPEN_FILES, ClientConnectorDNSError(MagicMock(), NO_OPEN_FILES)])
def test_a_site_is_not_down_when_launchplane_has_no_open_files_left(failure: OSError) -> None:
    pages = {SITE: failure, OTHER_SITE: TimeoutError(), REFERENCE: Page(204)}
    results = run_checks(pages, {1: Target(SITE, "/"), 2: Target(OTHER_SITE, "/")})
    assert results == {1: (Outcome.STUCK, NO_CONNECTION_OPENED), 2: (Outcome.DOWN, SITE_UNREACHABLE)}


def test_an_invalid_site_certificate_is_down_even_if_the_name_resolves() -> None:
    pages = {SITE: ClientConnectorCertificateError(MagicMock(), ssl.SSLCertVerificationError()), REFERENCE: Page(204)}
    targets = {1: Target(SITE, "/")}
    assert run_checks(pages, targets)[1][0] is Outcome.DOWN
    assert run_checks(pages, targets, later_reference=ssl.SSLCertVerificationError())[1][0] is Outcome.STUCK


@pytest.mark.parametrize("path", ["/", "/ready"])
def test_back_soon_is_distinct_from_an_unrelated_503(path: str) -> None:
    targets = {1: Target(SITE, path)}
    url = SITE if path == "/" else SITE + path
    pages = {url: Page(503, body=BACK_SOON_BODY.encode()), REFERENCE: Page(204)}
    assert run_checks(pages, targets)[1][0] is Outcome.STUCK
    pages[url] = Page(503)
    assert run_checks(pages, targets)[1][0] is Outcome.DOWN


def test_a_rejected_public_address_gives_no_site_verdict() -> None:
    results = run_checks({SITE: PublicAddressError("Fixture address"), REFERENCE: Page(204)}, {1: Target(SITE, "/")})
    assert results[1][0] is Outcome.STUCK


def test_shared_product_outage_stays_red_and_http_failure_does_not_need_a_reference() -> None:
    targets = {1: Target(SITE, "/"), 2: Target(OTHER_SITE, "/")}
    pages = {SITE: TimeoutError(), OTHER_SITE: TimeoutError(), REFERENCE: Page(204)}
    assert run_checks(pages, targets, later_reference=Page(204)) == {
        1: (Outcome.DOWN, SITE_UNREACHABLE),
        2: (Outcome.DOWN, SITE_UNREACHABLE),
    }
    assert run_checks({SITE: Page(503), REFERENCE: TimeoutError()}, {1: targets[1]}) == {1: (Outcome.DOWN, "Site returned HTTP 503")}


def test_reference_lost_after_the_first_probe_keeps_transport_failures_stuck() -> None:
    targets = {1: Target(SITE, "/"), 2: Target(OTHER_SITE, "/")}
    pages = {SITE: TimeoutError(), OTHER_SITE: TimeoutError(), REFERENCE: Page(204)}
    assert run_checks(pages, targets, later_reference=TimeoutError()) == {
        1: (Outcome.STUCK, "Internet check unavailable"),
        2: (Outcome.STUCK, "Internet check unavailable"),
    }


@pytest.mark.parametrize(
    ("page", "outcome"),
    [
        (Page(200), Outcome.HEALTHY),
        (Page(200, b" "), Outcome.DOWN),
        (Page(200, b"<title>Welcome to nginx!</title>"), Outcome.DOWN),
        (Page(204), Outcome.DOWN),
    ],
)
def test_public_root_uses_the_lane_page_rule(page: Page, outcome: Outcome) -> None:
    assert run_checks({SITE: page, REFERENCE: Page(204)}, {1: Target(SITE, "/")})[1][0] is outcome


@pytest.mark.parametrize("status", [401, 403])
def test_bare_access_refusal_proves_a_site_door_is_answering(status: int) -> None:
    assert run_checks({SITE: Page(status), REFERENCE: Page(204)}, {1: Target(SITE, "/")}) == {1: (Outcome.HEALTHY, "")}


@pytest.mark.parametrize("status", [401, 403])
def test_a_protected_health_path_keeps_an_answering_root_healthy(status: int) -> None:
    targets = {1: Target(SITE, "/health")}
    pages = {SITE: Page(200), f"{SITE}/health": Page(status), REFERENCE: Page(204)}
    assert run_checks(pages, targets) == {1: (Outcome.HEALTHY, "")}
    pages[SITE] = Page(503)
    assert run_checks(pages, targets) == {1: (Outcome.DOWN, "Site returned HTTP 503")}


def test_a_protected_root_still_reports_a_public_health_failure() -> None:
    targets = {1: Target(SITE, "/health")}
    pages = {SITE: Page(401), f"{SITE}/health": Page(204), REFERENCE: Page(204)}
    assert run_checks(pages, targets) == {1: (Outcome.HEALTHY, "")}
    pages[f"{SITE}/health"] = Page(503)
    assert run_checks(pages, targets) == {1: (Outcome.DOWN, "Health path returned HTTP 503")}


@pytest.mark.parametrize("path", ["/", "/health"])
def test_same_origin_sign_in_redirect_counts_as_answering_without_visiting_it(path: str) -> None:
    pages = {SITE: Page(200), REFERENCE: Page(204)}
    address = SITE if path == "/" else f"{SITE}{path}"
    pages[address] = Page(303, location=f"/authentik/login?redirect={path}")
    assert run_checks(pages, {1: Target(SITE, path)}) == {1: (Outcome.HEALTHY, "")}


def test_health_path_keeps_its_query() -> None:
    path = "/web/health?db_server_status=1&name=one%2Btwo"
    pages = {SITE: Page(200), f"{SITE}{path}": Page(204), REFERENCE: Page(204)}
    assert run_checks(pages, {1: Target(SITE, path)}) == {1: (Outcome.HEALTHY, "")}


@pytest.mark.parametrize("path", ["/", "/web/login?redirect=/"])
def test_cross_origin_redirect_is_reported_without_visiting_it(path: str) -> None:
    pages = {
        SITE: Page(301, location="/welcome"),
        f"{SITE}/welcome": Page(302, location=f"{OTHER_SITE}{path}"),
        REFERENCE: Page(204),
    }
    assert run_checks(pages, {1: Target(SITE, "/")}) == {1: (Outcome.DOWN, "Redirected")}


@pytest.mark.parametrize("page", [Page(200), Page(401), Page(308, location=f"{SITE}/")])
def test_a_second_name_may_serve_the_site_or_send_visitors_to_the_first(page: Page) -> None:
    pages = {SITE: Page(200), f"{SITE}/": Page(200), f"{SITE}/ready": Page(204), OTHER_SITE: page, REFERENCE: Page(204)}
    assert run_two_names(pages, "/ready") == ((Outcome.HEALTHY, ""), (Outcome.HEALTHY, ""))


@pytest.mark.parametrize(
    ("page", "problem"),
    [
        (socket.gaierror(socket.EAI_NONAME, "no address"), SITE_UNREACHABLE),
        (ClientConnectorCertificateError(MagicMock(), ssl.SSLCertVerificationError()), SITE_UNREACHABLE),
        (Page(404), "Site returned HTTP 404"),
        (Page(308, location="https://parked.example.net/"), "Redirected"),
        (Page(308, location="http://example.com/"), "Redirected"),
        (Page(308, location=f"{SITE}/gone"), "Site returned HTTP 404"),
    ],
)
def test_a_broken_second_name_never_takes_the_site_down(page: Page | Exception, problem: str) -> None:
    pages = {SITE: Page(200), f"{SITE}/gone": Page(404), OTHER_SITE: page, REFERENCE: Page(204)}
    assert run_two_names(pages) == ((Outcome.HEALTHY, ""), (Outcome.DOWN, problem))
    both = pages | {SITE: Page(502)}
    assert run_two_names(both)[0] == (Outcome.DOWN, "Site returned HTTP 502")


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


@pytest.mark.parametrize(
    ("address", "lane", "expected"),
    [
        ("https://shop-preview.example.com", "preview-7", "pr-7.shop-preview.example.com"),
        ("https://shop-preview.example.com", "testing", None),
        (None, "preview-7", None),
    ],
)
def test_a_preview_answers_under_its_products_own_address(address: str | None, lane: str, expected: str | None) -> None:
    assert public_preview_host(address, lane) == expected
