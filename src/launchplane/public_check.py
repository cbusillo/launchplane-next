import asyncio
import errno
import re
import socket
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from http import HTTPStatus
from ipaddress import IPv6Address, ip_address
from socket import AF_INET, AddressFamily
from typing import Final
from urllib.parse import SplitResult, urljoin, urlsplit

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout, DummyCookieJar, TCPConnector, ThreadedResolver
from aiohttp.abc import ResolveResult

from launchplane.down_alert import Outcome as Outcome
from launchplane.instance import DNS_NAME, LANE_DOMAIN, PREVIEW
from launchplane.proxy import (
    BACK_SOON_BODY,
    access_refused,
    health_status_ok,
    health_url,
    https_host,
    page_redirect,
    page_text,
    product_page_identity,
)

REFERENCE: Final = "https://www.google.com/generate_204"
SITE_UNREACHABLE: Final = "No answer"
NO_CONNECTION_OPENED: Final = "Launchplane couldn't open a connection"
# This machine ran out of something, which says nothing about the site.
LOCAL_FAILURES: Final = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.ENOBUFS, errno.EADDRNOTAVAIL, socket.EAI_MEMORY})
CHECK_SECONDS: Final = 5
SWEEP_SECONDS: Final = 20
PARALLEL_CHECKS: Final = 8
MAX_REDIRECTS: Final = 5
WORST_LAST: Final = (Outcome.HEALTHY, Outcome.STUCK, Outcome.DOWN)
SIGN_IN_PATHS: Final = frozenset(
    {"/authentik/login", "/web/login", "/login", "/signin", "/sign-in", "/accounts/login", "/users/sign_in"}
)


@dataclass(frozen=True)
class Target:
    address: str
    health_path: str
    second_name: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    reason: str = ""
    at: datetime = field(default_factory=lambda: datetime.now(UTC))


class PublicAddressError(ValueError):
    pass


NOT_PUBLIC: Final = "Enter a public HTTPS address without sign-in details, a query, or a fragment."


def public_url(address: str, *, allow_query: bool = False) -> SplitResult:
    try:
        url = urlsplit(address)
    except ValueError:
        raise PublicAddressError(NOT_PUBLIC) from None
    host = https_host(url)
    if (
        not host
        or not DNS_NAME.fullmatch(host)
        or (url.query and not allow_query)
        or url.fragment
        or any(ord(char) <= 32 or char == "\\" for char in address)
    ):
        raise PublicAddressError(NOT_PUBLIC)
    if re.fullmatch(r"[0-9.]+", host):
        raise PublicAddressError("Enter the site's DNS name.")
    return url


def lane_public_host(address: str | None) -> str | None:
    if not address:
        return None
    host = public_url(address).hostname
    return host if host and not host.endswith(f".{LANE_DOMAIN}") else None


def public_preview_host(address: str | None, lane: str) -> str | None:
    parent, number = lane_public_host(address), PREVIEW.fullmatch(lane)
    return f"pr-{number[1]}.{parent}" if parent and number else None


def globally_routed(host: str) -> bool:
    address = ip_address(host)
    if isinstance(address, IPv6Address) and (mapped := address.ipv4_mapped) is not None:
        address = mapped
    return address.is_global and not address.is_multicast and not address.is_reserved


class PublicResolver(ThreadedResolver):
    async def resolve(self, host: str, port: int = 0, family: AddressFamily = AF_INET) -> list[ResolveResult]:
        answers = await super().resolve(host, port, family)
        if any(not globally_routed(answer["host"]) for answer in answers):
            raise PublicAddressError("The address resolves outside the public internet.")
        return answers


async def reference_online(visitor: ClientSession) -> bool:
    try:
        async with visitor.get(REFERENCE, allow_redirects=False) as response:
            return response.status == 204
    except ClientError, TimeoutError, OSError, PublicAddressError:
        return False


def redirect_destination(url: SplitResult, location: str, host: str | None = None) -> SplitResult | None:
    try:
        destination = public_url(urljoin(url.geturl(), location), allow_query=True)
    except ValueError:
        return None
    return destination if destination.hostname == (host or url.hostname) else None


def leads_to_sign_in(destination: SplitResult | None) -> bool:
    return destination is not None and destination.path.rstrip("/") in SIGN_IN_PATHS


async def unavailable(response: ClientResponse, page: str) -> Result:
    if response.status == HTTPStatus.SERVICE_UNAVAILABLE and await page_text(response) == BACK_SOON_BODY.strip():
        return Result(Outcome.STUCK, "Public address shows Back soon")
    return Result(Outcome.DOWN, f"{page} returned HTTP {response.status}")


async def read_health(visitor: ClientSession, url: SplitResult) -> Result | None:
    async with visitor.get(url.geturl(), allow_redirects=False) as response:
        location = response.headers.get("Location")
        if location and page_redirect(response.status, location):
            if not leads_to_sign_in(redirect_destination(url, location)):
                return Result(Outcome.DOWN, "Health path redirected")
        elif not (health_status_ok(response.status) or access_refused(response.status)):
            return await unavailable(response, "Health path")
    return None


async def read_public_page(visitor: ClientSession, target: Target, first_name: str | None = None) -> Result:
    origin = public_url(target.address)
    if target.health_path != "/":
        health = health_url(origin, target.health_path)
        if failure := await read_health(visitor, health):
            return failure

    url = origin
    for _ in range(MAX_REDIRECTS + 1):
        async with visitor.get(url.geturl(), allow_redirects=False) as response:
            location = response.headers.get("Location")
            if location and page_redirect(response.status, location):
                destination = redirect_destination(url, location)
                leads_to_first = first_name and redirect_destination(url, location, first_name)
                if leads_to_first or leads_to_sign_in(destination):
                    return Result(Outcome.HEALTHY)
                if destination is None or destination.query:
                    return Result(Outcome.DOWN, "Redirected")
                url = destination
                continue
            if access_refused(response.status):
                return Result(Outcome.HEALTHY)
            if response.status != 200:
                return await unavailable(response, "Site")
            if product_page_identity(await page_text(response)) is None:
                return Result(Outcome.DOWN, "Empty or default web page")
            return Result(Outcome.HEALTHY)
    return Result(Outcome.DOWN, "Redirected")


async def check_name(visitor: ClientSession, target: Target, first_name: str | None = None) -> Result | None:
    try:
        async with asyncio.timeout(CHECK_SECONDS):
            return await read_public_page(visitor, target, first_name)
    except (ClientError, OSError) as error:
        if isinstance(error, OSError) and error.errno in LOCAL_FAILURES:
            return Result(Outcome.STUCK, NO_CONNECTION_OPENED)
        return None
    except ValueError:
        return Result(Outcome.STUCK, "Public address or health path unavailable")


async def check_product(visitor: ClientSession, target: Target, slots: asyncio.Semaphore) -> list[Result | None]:
    async with slots:
        checks = [check_name(visitor, target)]
        if target.second_name:
            first = urlsplit(target.address)
            # The first name already proves the app's health, so this one only has to lead to the site.
            second = Target(first._replace(netloc=target.second_name).geturl(), "/")
            checks.append(check_name(visitor, second, first.hostname))
        return await asyncio.gather(*checks)


def worst_answer(target: Target, answers: Sequence[Result]) -> Result:
    first, *others = answers
    at = min(answer.at for answer in answers)
    for other in others:
        if WORST_LAST.index(other.outcome) > WORST_LAST.index(first.outcome):
            return Result(other.outcome, f"{target.second_name}: {other.reason}", at)
    return replace(first, at=at)


async def check_products(targets: dict[int, Target]) -> dict[int, Result]:
    if not targets:
        return {}
    slots = asyncio.Semaphore(PARALLEL_CHECKS)
    async with ClientSession(
        connector=TCPConnector(resolver=PublicResolver(), force_close=True, use_dns_cache=False),
        timeout=ClientTimeout(total=CHECK_SECONDS),
        cookie_jar=DummyCookieJar(),
        headers={"Cache-Control": "no-cache"},
    ) as visitor:
        async with asyncio.TaskGroup() as sweep:
            online = sweep.create_task(reference_online(visitor))
            checks = {number: sweep.create_task(check_product(visitor, target, slots)) for number, target in targets.items()}
            _, pending = await asyncio.wait(checks.values(), timeout=SWEEP_SECONDS - CHECK_SECONDS)
            for task in pending:
                task.cancel()
        read = {number: task.result() for number, task in checks.items() if not task.cancelled()}
        unreachable = Result(Outcome.DOWN, SITE_UNREACHABLE)
        if any(None in answers for answers in read.values()):
            still_online = await reference_online(visitor)
            if not (online.result() and still_online):
                unreachable = Result(Outcome.STUCK, "Internet check unavailable")
        return {
            number: worst_answer(targets[number], [answer or unreachable for answer in answers]) for number, answers in read.items()
        }
