import asyncio
import secrets
from base64 import b64encode, urlsafe_b64encode
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from time import time
from typing import Literal

import jwt
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

Provider = Literal["shopify", "printnode", "ebay", "shipstation", "quickbooks"]
EBAY_READ_SCOPES = frozenset(
    f"https://api.ebay.com/oauth/api_scope/{scope}" for scope in ("sell.fulfillment.readonly", "sell.finances")
)


@dataclass(frozen=True)
class FixtureAccess:
    key: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    refresh: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    client: str = "fixture-client"

    @staticmethod
    def basic(client: str, password: str) -> str:
        return f"Basic {b64encode(f'{client}:{password}'.encode()).decode()}"


def require_header(request: web.Request, name: str, value: str) -> None:
    if not secrets.compare_digest(request.headers.get(name, ""), value):
        raise web.HTTPUnauthorized()


def shopify(access: FixtureAccess) -> web.Application:
    async def identity(request: web.Request) -> web.Response:
        require_header(request, "X-Shopify-Access-Token", access.key)
        payload = await request.json()
        if payload.get("operationName") != "GetShopIdentity" or "myshopifyDomain" not in payload.get("query", ""):
            raise web.HTTPBadRequest()
        return web.json_response(
            {
                "data": {
                    "shop": {
                        "id": "gid://shopify/Shop/42",
                        "name": "Catalog fixture",
                        "myshopifyDomain": "catalog-fixture.myshopify.com",
                        "plan": {"publicDisplayName": "Development", "partnerDevelopment": True, "shopifyPlus": False},
                        "primaryDomain": {"host": "catalog-fixture.myshopify.com", "url": "https://catalog-fixture.myshopify.com"},
                    },
                    "productsCount": {"count": 12, "precision": "EXACT"},
                    "productVariantsCount": {"count": 14, "precision": "EXACT"},
                }
            }
        )

    app = web.Application()
    app.router.add_post("/admin/api/{version}/graphql.json", identity)
    return app


def printnode(access: FixtureAccess) -> web.Application:
    async def printers(request: web.Request) -> web.Response:
        require_header(request, "Authorization", access.basic(access.key, ""))
        if request.query.get("after") != "0":
            raise web.HTTPBadRequest()
        if request.app[DELAY]:
            await asyncio.sleep(request.app[DELAY])
        return web.json_response([{"id": 42, "name": "Fixture label printer", "state": "online"}])

    app = web.Application()
    app.router.add_get("/printers", printers)
    return app


async def refresh_grant(request: web.Request, access: FixtureAccess) -> str:
    require_header(request, "Authorization", access.basic(access.client, access.key))
    form = await request.post()
    if form.get("grant_type") != "refresh_token" or form.get("refresh_token") != access.refresh:
        raise web.HTTPUnauthorized()
    return str(form.get("scope", ""))


def ebay(access: FixtureAccess) -> web.Application:
    async def token(request: web.Request) -> web.Response:
        scope = await refresh_grant(request, access)
        if frozenset(scope.split()) != EBAY_READ_SCOPES:
            raise web.HTTPBadRequest()
        return web.json_response({"access_token": access.token, "expires_in": 7200, "token_type": "Bearer"})

    async def transactions(request: web.Request) -> web.Response:
        require_header(request, "Authorization", f"Bearer {access.token}")
        require_header(request, "X-EBAY-C-MARKETPLACE-ID", "EBAY_US")
        if not request.query.get("filter", "").startswith("transactionDate:[") or request.query.get("offset") != "0":
            raise web.HTTPBadRequest()
        return web.json_response({"transactions": [{"transactionId": "fixture-fee", "orderId": "fixture-order"}]})

    async def orders(request: web.Request) -> web.Response:
        require_header(request, "Authorization", f"Bearer {access.token}")
        if request.query.get("orderIds") != "fixture-order":
            raise web.HTTPBadRequest()
        return web.json_response({"orders": [{"orderId": "fixture-order"}]})

    app = web.Application()
    app.router.add_post("/identity/v1/oauth2/token", token)
    app.router.add_get("/sell/finances/v1/transaction", transactions)
    app.router.add_get("/sell/fulfillment/v1/order", orders)
    return app


def shipstation(access: FixtureAccess) -> web.Application:
    async def labels(request: web.Request) -> web.Response:
        require_header(request, "API-Key", access.key)
        if request.query.get("label_status") == "voided":
            return web.json_response({"labels": [], "pages": 1})
        if not request.query.get("created_at_start"):
            raise web.HTTPBadRequest()
        if request.app[RATE_LIMIT]:
            request.app[RATE_LIMIT].pop()
            raise web.HTTPTooManyRequests(headers={"Retry-After": "1"})
        return web.json_response(
            {"labels": [{"label_id": "fixture-label", "shipment_id": "se-42", "status": "completed"}], "pages": 1}
        )

    async def shipments(request: web.Request) -> web.Response:
        require_header(request, "API-Key", access.key)
        if not request.query.get("modified_at_start"):
            raise web.HTTPBadRequest()
        return web.json_response({"shipments": [{"shipment_id": "se-42", "shipment_number": "Fixture 42"}], "pages": 1})

    app = web.Application()
    app.router.add_get("/v2/labels", labels)
    app.router.add_get("/v2/shipments", shipments)
    return app


def quickbooks(access: FixtureAccess) -> web.Application:
    async def token(request: web.Request) -> web.Response:
        await refresh_grant(request, access)
        return web.json_response({"access_token": access.token, "refresh_token": access.refresh, "token_type": "bearer"})

    async def company(request: web.Request) -> web.Response:
        require_header(request, "Authorization", f"Bearer {access.token}")
        if request.headers.get("Accept") != "application/json" or not request.query.get("minorversion", "").isdigit():
            raise web.HTTPBadRequest()
        return web.json_response({"CompanyInfo": {"Id": "42", "CompanyName": "Fixture books"}})

    app = web.Application()
    app.router.add_post("/oauth2/v1/tokens/bearer", token)
    app.router.add_get("/v3/company/42/companyinfo/42", company)
    return app


FACTORIES = {"shopify": shopify, "printnode": printnode, "ebay": ebay, "shipstation": shipstation, "quickbooks": quickbooks}
DELAY = web.AppKey("delay", float)
RATE_LIMIT = web.AppKey("rate_limit", list[bool])


@asynccontextmanager
async def stand_in(
    provider: Provider, *, delay: float = 0.0, rate_limit: bool = False, host: str = "127.0.0.1"
) -> AsyncGenerator[tuple[str, FixtureAccess]]:
    access = FixtureAccess()
    app = FACTORIES[provider](access)
    app[DELAY] = delay
    app[RATE_LIMIT] = [True] if rate_limit else []
    async with TestServer(app, host=host) as server:
        yield str(server.make_url("/")).rstrip("/"), access


@dataclass(frozen=True)
class LoginFixture:
    issuer: str
    client: str = "fixture-oidc-client"
    access: FixtureAccess = field(default_factory=FixtureAccess, repr=False)
    code: str = field(default_factory=lambda: secrets.token_urlsafe(28), repr=False)


@asynccontextmanager
async def authentik_stand_in(issuer: str, *, host: str = "127.0.0.1") -> AsyncGenerator[tuple[str, LoginFixture]]:
    fixture = LoginFixture(issuer)
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    jwk.update(kid="fixture-signing-key", use="sig", alg="RS256")
    claims = {"sub": "fixture-staff", "email": "staff@example.invalid", "email_verified": True}

    async def exchange(request: web.Request) -> web.Response:
        form = await request.post()
        if (form.get("grant_type"), form.get("code"), form.get("client_id")) != ("authorization_code", fixture.code, fixture.client):
            raise web.HTTPUnauthorized()
        issued_at = int(time())
        binding = urlsafe_b64encode(sha256(fixture.access.token.encode()).digest()[:16]).rstrip(b"=").decode()
        issued = jwt.encode(
            claims | {"iss": issuer, "aud": fixture.client, "iat": issued_at, "exp": issued_at + 60, "at_hash": binding},
            signing_key,
            algorithm="RS256",
            headers={"kid": "fixture-signing-key"},
        )
        return web.json_response({"access_token": fixture.access.token, "id_token": issued, "token_type": "Bearer"})

    async def keys(_request: web.Request) -> web.Response:
        return web.json_response({"keys": [jwk]})

    async def subject(request: web.Request) -> web.Response:
        require_header(request, "Authorization", f"Bearer {fixture.access.token}")
        return web.json_response(claims)

    app = web.Application()
    app.router.add_post("/application/o/token/", exchange)
    app.router.add_get("/application/o/staff/jwks/", keys)
    app.router.add_get("/application/o/userinfo/", subject)
    async with TestServer(app, host=host) as server:
        yield str(server.make_url("/")).rstrip("/"), fixture
