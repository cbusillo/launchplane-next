import asyncio
import io
import subprocess
from pathlib import Path
from tarfile import TarInfo
from tarfile import open as open_tar

import jwt
import pytest
from aiohttp import ClientSession, ClientTimeout

from tests.provider_stand_ins import EBAY_READ_SCOPES, authentik_stand_in, stand_in


def test_provider_bed_refuses_production_before_opening_the_bundle(tmp_path: Path) -> None:
    deployment = tmp_path / "deployment"
    stage = tmp_path / "stage"
    deployment.mkdir()
    stage.mkdir()
    (deployment / ".env").write_text("LAUNCHPLANE_PRODUCTION_REVISION=fixture\n")
    payload = io.BytesIO()
    with open_tar(fileobj=payload, mode="w") as archive:
        archive.addfile(TarInfo("fixture"))
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", str(Path(__file__).with_name("provider_bed.sh")), str(stage), str(deployment), ""],
        input=payload.getvalue(),
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert not list(stage.iterdir())


def test_shopify_requires_the_credential_and_identity_query() -> None:
    async def check() -> None:
        async with stand_in("shopify") as (url, access), ClientSession() as caller:
            path = f"{url}/admin/api/2026-10/graphql.json"
            query = {"operationName": "GetShopIdentity", "query": "query GetShopIdentity { shop { myshopifyDomain } }"}
            async with caller.post(path, json=query) as response:
                assert response.status == 401
            async with caller.post(path, json=query, headers={"X-Shopify-Access-Token": access.key}) as response:
                assert response.status == 200
                assert (await response.json())["data"]["shop"]["plan"]["partnerDevelopment"] is True

    asyncio.run(check())


def test_printnode_discovers_printers_and_can_time_out() -> None:
    async def check() -> None:
        async with stand_in("printnode") as (url, access), ClientSession() as caller:
            headers = {"Authorization": access.basic(access.key, "")}
            async with caller.get(f"{url}/printers?after=0", headers=headers) as response:
                assert response.status == 200 and (await response.json())[0]["name"] == "Fixture label printer"
        async with stand_in("printnode", delay=0.3) as (url, access), ClientSession(timeout=ClientTimeout(total=0.05)) as caller:
            headers = {"Authorization": access.basic(access.key, "")}
            with pytest.raises(TimeoutError):
                await caller.get(f"{url}/printers?after=0", headers=headers)

    asyncio.run(check())


def test_ebay_joins_finance_and_order_reads_under_an_exchanged_token() -> None:
    async def check() -> None:
        async with stand_in("ebay") as (url, access), ClientSession() as caller:
            credentials = {"Authorization": access.basic(access.client, access.key)}
            grant = {"grant_type": "refresh_token", "refresh_token": access.refresh, "scope": " ".join(sorted(EBAY_READ_SCOPES))}
            async with caller.post(f"{url}/identity/v1/oauth2/token", headers=credentials, data=grant) as response:
                token = (await response.json())["access_token"]
            headers = {"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
            async with caller.get(
                f"{url}/sell/finances/v1/transaction",
                headers=headers,
                params={"filter": "transactionDate:[start..end]", "offset": "0"},
            ) as response:
                order = (await response.json())["transactions"][0]["orderId"]
            async with caller.get(f"{url}/sell/fulfillment/v1/order", headers=headers, params={"orderIds": order}) as response:
                assert (await response.json())["orders"][0]["orderId"] == order

    asyncio.run(check())


def test_shipstation_can_rate_limit_a_label_read() -> None:
    async def check() -> None:
        async with stand_in("shipstation", rate_limit=True) as (url, access), ClientSession() as caller:
            headers = {"API-Key": access.key}
            params = {"created_at_start": "2026-12-01T00:00:00Z"}
            async with caller.get(f"{url}/v2/labels", headers=headers, params=params) as response:
                assert response.status == 429 and response.headers["Retry-After"] == "1"
            async with caller.get(f"{url}/v2/labels", headers=headers, params=params) as response:
                assert (await response.json())["labels"][0]["shipment_id"] == "se-42"

    asyncio.run(check())


def test_quickbooks_requires_a_company_access_token() -> None:
    async def check() -> None:
        async with stand_in("quickbooks") as (url, access), ClientSession() as caller:
            company = f"{url}/v3/company/42/companyinfo/42"
            async with caller.get(company) as response:
                assert response.status == 401
            credentials = {"Authorization": access.basic(access.client, access.key)}
            grant = {"grant_type": "refresh_token", "refresh_token": access.refresh}
            async with caller.post(f"{url}/oauth2/v1/tokens/bearer", headers=credentials, data=grant) as response:
                token = (await response.json())["access_token"]
            async with caller.get(
                company, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}, params={"minorversion": 1}
            ) as response:
                assert (await response.json())["CompanyInfo"]["Id"] == "42"

    asyncio.run(check())


def test_authentik_exchanges_the_staff_code_for_the_application_issuer() -> None:
    async def check() -> None:
        issuer = "https://sign-in.example.invalid/application/o/staff/"
        async with authentik_stand_in(issuer) as (url, fixture), ClientSession() as caller:
            form = {"grant_type": "authorization_code", "client_id": fixture.client, "code": fixture.code}
            async with caller.post(f"{url}/application/o/token/", data=form) as response:
                tokens = await response.json()
            async with caller.get(f"{url}/application/o/staff/jwks/") as response:
                key = jwt.PyJWK((await response.json())["keys"][0]).key
            claims = jwt.decode(tokens["id_token"], key, algorithms=["RS256"], issuer=issuer, audience=fixture.client)
            headers = {"Authorization": f"Bearer {tokens['access_token']}"}
            async with caller.get(f"{url}/application/o/userinfo/", headers=headers) as response:
                assert (await response.json())["sub"] == claims["sub"]

    asyncio.run(check())
