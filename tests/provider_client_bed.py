"""Exercise product clients from staged source artifacts on a disposable bed."""

import argparse
import asyncio
import importlib
import importlib.util
import secrets
import sys
from datetime import UTC, datetime
from ipaddress import IPv4Address
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from urllib3.util import Timeout

from launchplane.test_settings import SIGN_IN_PROVIDER, TestEndpoint, TestingPolicy, TestService, TestSignIn
from tests.provider_stand_ins import FixtureAccess, authentik_stand_in, stand_in


def load_client(name: str, source: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, source)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load the staged {name} client.")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def source_package(name: str, folder: Path) -> None:
    package = ModuleType(name)
    package.__path__ = [str(folder)]
    sys.modules[name] = package


def shopify_package(opw: Path) -> str:
    name = "odoo.addons.shopify_sync"
    folder = opw / "addons/shopify_sync"
    source_package(name, folder)
    source_package(f"{name}.services", folder / "services")
    source_package(f"{name}.services.shopify", folder / "services/shopify")
    return f"{name}.services.shopify"


def bed_address(origin: str) -> tuple[IPv4Address, int]:
    target = urlsplit(origin)
    host, port = target.hostname, target.port
    if host is None or port is None:
        raise ValueError("A stand-in needs an isolated address and port.")
    return IPv4Address(host), port


def bed_service(name: str, origin: str, account: dict[str, str | bool | int]) -> TestService:
    address, port = bed_address(origin)
    policy = TestingPolicy(
        services={
            name: TestService(
                destination=TestEndpoint(hostname=f"{name}.fixture", address=address, port=port, private=True),
                parts=("website",),
                check_model="res.company",
                check_method="action_check_fixture_account",
                account=account,
                credentials={"fixture.key": "fixture-key", "fixture.refresh": "fixture-refresh", "fixture.token": "fixture-token"},
            )
        }
    )
    decisions: dict[str, object] = {name: True}
    policy.check(decisions)
    assert policy.service_endpoints(decisions, "website") == (policy.services[name].destination,)
    return policy.enabled_services(decisions)[name]


def bed_origin(service: TestService) -> str:
    endpoint = service.destination
    if endpoint.address is None:
        raise ValueError("A provider stand-in needs its isolated bed address.")
    # noinspection HttpUrlsUsage
    return f"http://{endpoint.address}:{endpoint.port}"


def bed_access(service: TestService, access: FixtureAccess) -> FixtureAccess:
    secrets_by_reference = {"fixture-key": access.key, "fixture-refresh": access.refresh, "fixture-token": access.token}
    return FixtureAccess(
        key=secrets_by_reference[service.credentials["fixture.key"]],
        refresh=secrets_by_reference[service.credentials["fixture.refresh"]],
        token=secrets_by_reference[service.credentials["fixture.token"]],
        client=access.client,
    )


def check_shopify(opw: Path, service: TestService, access: FixtureAccess) -> None:
    access = bed_access(service, access)
    package = shopify_package(opw)
    module = importlib.import_module(f"{package}.gql.client")
    with module.Client(
        url=f"{bed_origin(service)}/admin/api/2026-10/graphql.json", headers={"X-Shopify-Access-Token": access.key}
    ) as client:
        identity = client.get_shop_identity().shop
    assert identity.plan.partner_development
    assert identity.name == service.account["name"]


def check_ebay(opw: Path, service: TestService, access: FixtureAccess) -> None:
    access = bed_access(service, access)
    module = load_client("fixture_ebay", opw / "addons/ebay_connector/services/ebay_client.py")
    client = module.EbayReadClient(module.EbayCredentials("sandbox", access.client, access.key, access.refresh))
    origin = bed_origin(service)
    client.hosts = module.EbayHosts(api=origin, finances=origin)
    transactions = list(client.iter_transactions(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)))
    assert [row["transactionId"] for row in transactions] == [service.account["identity"]]
    assert client.get_orders([transactions[0]["orderId"]]) == [{"orderId": transactions[0]["orderId"]}]


def check_printnode(shared: Path, service: TestService, access: FixtureAccess, *, slow: bool = False) -> None:
    access = bed_access(service, access)
    module = load_client("fixture_printnode", shared / "printnode_direct_print/transport.py")

    def send(
        method: str, url: str, *, auth: tuple[str, str], timeout: Timeout, allow_redirects: bool, params: dict[str, str | int]
    ) -> requests.Response:
        target = urlsplit(url)
        assert target.hostname == "api.printnode.com"
        seconds = timeout.total
        assert isinstance(seconds, (float, int))
        return requests.request(
            method,
            bed_origin(service) + target.path,
            auth=auth,
            timeout=seconds,
            allow_redirects=allow_redirects,
            params=params,
        )

    with patch.object(module, "requests", SimpleNamespace(request=send, RequestException=requests.RequestException)):
        if slow:
            try:
                module.PrintNodeClient(access.key).printers()
            except module.Unconfirmed:
                return
            raise AssertionError("The PrintNode client accepted a response after its timeout.")
        printers = module.PrintNodeClient(access.key).printers()
        try:
            module.PrintNodeClient(secrets.token_urlsafe(32)).printers()
        except module.Rejected:
            pass
        else:
            raise AssertionError("The PrintNode client accepted a rejected fixture key.")
    assert [row["name"] for row in printers] == [service.account["name"]]


def check_shipstation(opw: Path, service: TestService, access: FixtureAccess) -> None:
    access = bed_access(service, access)
    shopify_package(opw)
    module = load_client("fixture_shipstation", opw / "addons/shipstation_connector/services/client.py")
    with patch.object(module, "API_BASE_URL", f"{bed_origin(service)}/v2"):
        labels = module.ShipStationClient(access.key).read_labels(datetime(2026, 12, 1, tzinfo=UTC))
    assert [label["order_number"] for label in labels] == [service.account["identity"]]


def check_quickbooks(cm: Path, service: TestService, access: FixtureAccess) -> None:
    access = bed_access(service, access)
    module = load_client("fixture_quickbooks", cm / "addons/cm_custom/models/quickbooks_online.py")
    origin = bed_origin(service)
    with (
        patch.object(module, "TOKEN_URL", f"{origin}/oauth2/v1/tokens/bearer"),
        patch.dict(module.API_HOSTS, {"sandbox": origin}),
        requests.Session() as caller,
    ):
        grant = module.refresh_authorization(access.client, access.key, access.refresh, caller)
        company = module.QuickBooksOnline("sandbox", "42", grant["access_token"], caller).read("CompanyInfo", "42")
    assert company["CompanyName"] == service.account["name"]


def check_timexpress(cm: Path, host: str, password: str) -> None:
    service = bed_service("timexpress", f"tcp://{host}:1433", {"badge": "fixture-badge", "employee": "42"})
    module = load_client("fixture_timexpress", cm / "addons/cm_data_import/services/timexpress.py")
    target = service.destination
    access = bed_access(service, FixtureAccess(key=password))
    client = module.TimeXpressConnection(str(target.address), "fixture_reader", access.key, target.port)
    batch = module.read_increment(client, (0, 0))
    assert batch.badges == [(service.account["badge"], service.account["employee"])]
    assert {row["source"] for row in batch.punches} == {"timexpress", "timexpress_deleted"}
    assert module.read_present_punch_ids(client, ["41", "99"]) == {"41"}


async def check_authentik(shared: Path, host: str) -> None:
    issuer = "https://auth.fixture.invalid/application/o/staff/"
    async with authentik_stand_in(issuer, host=host) as (origin, fixture):
        address, port = bed_address(origin)
        declaration = TestSignIn(
            client_id=fixture.client,
            auth_endpoint="https://auth.fixture.invalid/application/o/authorize/",
            validation_endpoint=f"https://auth.fixture.invalid:{port}/application/o/userinfo/",
        )
        policy = TestingPolicy(
            sign_in_providers={"fixture.staff": declaration},
            endpoints=(TestEndpoint(hostname="auth.fixture.invalid", address=address, port=port),),
        )
        decisions: dict[str, object] = {SIGN_IN_PROVIDER: "fixture.staff"}
        policy.check(decisions)
        (endpoint,) = policy.sign_in_endpoints(decisions)
        # noinspection HttpUrlsUsage
        local = f"http://{endpoint.address}:{endpoint.port}"
        form = {"grant_type": "authorization_code", "client_id": fixture.client, "code": fixture.code}
        tokens = await asyncio.to_thread(requests.post, f"{local}/application/o/token/", data=form, timeout=3)
        tokens.raise_for_status()
        grant = tokens.json()
        module = load_client("fixture_authentik", shared / "authentik_sso/models/id_token.py")

        def public_keys(url: str) -> object:
            assert url == f"{issuer}jwks/"
            response = requests.get(f"{local}/application/o/staff/jwks/", timeout=3)
            response.raise_for_status()
            return response.json()

        claims = await asyncio.to_thread(
            module.verified_id_token_claims,
            grant["id_token"],
            grant["access_token"],
            client_id=declaration.client_id,
            issuer_prefix=module.authentik_issuer_prefix(declaration.auth_endpoint),
            published_keys=public_keys,
        )
        assert claims["iss"] == issuer and claims["sub"] == "fixture-staff"


async def bed_http_clients(opw: Path, cm: Path, shared: Path, host: str) -> None:
    async with stand_in("shopify", host=host) as (origin, access):
        service = bed_service("shopify", origin, {"name": "Catalog fixture"})
        await asyncio.to_thread(check_shopify, opw, service, access)
    async with stand_in("ebay", host=host) as (origin, access):
        service = bed_service("ebay", origin, {"identity": "fixture-fee"})
        await asyncio.to_thread(check_ebay, opw, service, access)
    async with stand_in("printnode", host=host) as (origin, access):
        service = bed_service("printnode", origin, {"name": "Fixture label printer"})
        await asyncio.to_thread(check_printnode, shared, service, access)
    async with stand_in("printnode", host=host, delay=6.0) as (origin, access):
        service = bed_service("printnode", origin, {"name": "Fixture label printer"})
        await asyncio.to_thread(check_printnode, shared, service, access, slow=True)
    async with stand_in("shipstation", host=host, rate_limit=True) as (origin, access):
        service = bed_service("shipstation", origin, {"identity": "Fixture 42"})
        await asyncio.to_thread(check_shipstation, opw, service, access)
    async with stand_in("quickbooks", host=host) as (origin, access):
        service = bed_service("quickbooks", origin, {"name": "Fixture books"})
        await asyncio.to_thread(check_quickbooks, cm, service, access)
    await check_authentik(shared, host)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opw", required=True, type=Path)
    parser.add_argument("--cm", required=True, type=Path)
    parser.add_argument("--shared", required=True, type=Path)
    parser.add_argument("--host", required=True)
    parser.add_argument("--timexpress-host")
    parser.add_argument("--timexpress-password-file", type=Path)
    args = parser.parse_args()
    asyncio.run(bed_http_clients(args.opw, args.cm, args.shared, args.host))
    sys.stdout.write("The six HTTP provider clients passed against the declared bed stand-ins.\n")
    if args.timexpress_host and args.timexpress_password_file:
        check_timexpress(args.cm, args.timexpress_host, args.timexpress_password_file.read_text().strip())
        sys.stdout.write("The TimeXpress client passed against the declared TDS stand-in.\n")


if __name__ == "__main__":
    main()
