import asyncio
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from ipaddress import IPv6Address, ip_address
from socket import AF_INET, AddressFamily
from urllib.parse import SplitResult, urljoin, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, TCPConnector, ThreadedResolver
from aiohttp.abc import ResolveResult

from launchplane.proxy import health_status_ok, page_redirect, page_text, product_page_identity, protected_root

REFERENCE = "https://www.google.com/generate_204"
CHECK_SECONDS = 5
SWEEP_SECONDS = 20
PARALLEL_CHECKS = 8
MAX_REDIRECTS = 5
DNS_NAME = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.ASCII | re.IGNORECASE)


class Outcome(StrEnum):
    HEALTHY = "Healthy"
    DOWN = "Down"
    STUCK = "Stuck"


@dataclass(frozen=True)
class Target:
    address: str
    health_path: str


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    reason: str = ""
    at: datetime = field(default_factory=lambda: datetime.now(UTC))


class PublicAddressError(ValueError):
    pass


def public_url(address: str) -> SplitResult:
    url = urlsplit(address)
    host = url.hostname
    if (
        url.scheme != "https"
        or not host
        or not DNS_NAME.fullmatch(host)
        or url.netloc.lower() not in (host, f"{host}:443")
        or url.query
        or url.fragment
        or any(ord(char) <= 32 or char == "\\" for char in address)
    ):
        raise PublicAddressError("Enter a public HTTPS address without sign-in details, a query, or a fragment.")
    if re.fullmatch(r"[0-9.]+", host):
        raise PublicAddressError("Enter the site's DNS name.")
    return url


def globally_routed(host: str) -> bool:
    address = ip_address(host)
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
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


async def read_health(visitor: ClientSession, url: SplitResult) -> Result | None:
    async with visitor.get(url.geturl(), allow_redirects=False) as response:
        if page_redirect(response.status, response.headers.get("Location")):
            return Result(Outcome.DOWN, "Health path redirected")
        if not health_status_ok(response.status):
            return Result(Outcome.DOWN, f"Health path returned HTTP {response.status}")
    return None


async def read_public_page(visitor: ClientSession, target: Target) -> Result:
    origin = public_url(target.address)
    if target.health_path != "/":
        health = public_url(origin._replace(path=target.health_path).geturl())
        if failure := await read_health(visitor, health):
            return failure

    url = origin
    for _ in range(MAX_REDIRECTS + 1):
        async with visitor.get(url.geturl(), allow_redirects=False) as response:
            location = response.headers.get("Location")
            if location and page_redirect(response.status, location):
                try:
                    url = public_url(urljoin(url.geturl(), location))
                except ValueError:
                    return Result(Outcome.DOWN, "Redirected")
                if url.hostname != origin.hostname:
                    return Result(Outcome.DOWN, "Redirected")
                continue
            if protected_root(response.status, target.health_path != "/", url.path or "/"):
                return Result(Outcome.HEALTHY)
            if response.status != 200:
                return Result(Outcome.DOWN, f"Site returned HTTP {response.status}")
            if product_page_identity(await page_text(response)) is None:
                return Result(Outcome.DOWN, "Empty or default web page")
            return Result(Outcome.HEALTHY)
    return Result(Outcome.DOWN, "Redirected")


async def check_product(visitor: ClientSession, target: Target, online: asyncio.Task[bool], slots: asyncio.Semaphore) -> Result:
    async with slots:
        try:
            async with asyncio.timeout(CHECK_SECONDS):
                return await read_public_page(visitor, target)
        except ValueError:
            return Result(Outcome.STUCK, "Public address or health path unavailable")
        except ClientError, TimeoutError, OSError:
            if await online:
                return Result(Outcome.DOWN, "Site unreachable")
            return Result(Outcome.STUCK, "Internet check unavailable")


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
            checks = {number: sweep.create_task(check_product(visitor, target, online, slots)) for number, target in targets.items()}
            _, pending = await asyncio.wait(checks.values(), timeout=SWEEP_SECONDS)
            for task in pending:
                task.cancel()
        return {number: task.result() for number, task in checks.items() if not task.cancelled()}
