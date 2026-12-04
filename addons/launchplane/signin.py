import json
import os
from base64 import urlsafe_b64encode
from collections.abc import MutableMapping
from functools import lru_cache
from hashlib import sha256
from hmac import compare_digest
from typing import Any, Protocol, cast
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import jwt
from jwt import PyJWKClient, PyJWTError
from odoo import api, fields, http, models
from odoo.addons.authentik_sso.controllers.oauth_login import AuthentikOAuthLogin
from odoo.exceptions import AccessDenied
from odoo.http import request
from odoo.tools import email_normalize, single_email_re  # pyright: ignore[reportUnknownVariableType]

from .contact_references import remove_unused_contact
from .controllers import IncomingHTTP
from .people import production_id

HOME = "/odoo/launchplane-home"


class SignInRequest(Protocol):
    httprequest: IncomingHTTP
    params: MutableMapping[str, object]


def local_destination(target: object) -> str:
    if not isinstance(target, str) or not target.startswith("/") or "#" in target:
        return HOME
    path = unquote(target.partition("?")[0])
    if path.startswith("//") or "\\" in path or any(ord(char) < 32 or ord(char) == 127 for char in target + path):
        return HOME
    return HOME if target == "/" else target


class ProductionLogin(AuthentikOAuthLogin):
    @http.route()
    def authentik_login(self, **kwargs: object) -> object:  # pyright: ignore[reportIncompatibleMethodOverride]
        if os.getenv("PLATFORM_INSTANCE") == "prod":
            current = cast(SignInRequest, cast(object, request))
            if original := current.httprequest.headers.get("X-Launchplane-Return-Path"):
                destination = local_destination(original)
                if destination.partition("?")[0] == "/web/login":
                    redirect = parse_qs(urlsplit(destination).query).get("redirect", ["/web"])[0]
                    destination = local_destination(redirect)
                query = urlencode({"redirect": destination}, safe="/")
                return http.Response(status=303, headers={"Location": f"/authentik/login?{query}"})
            current.params["redirect"] = local_destination(current.params.get("redirect"))
        return super().authentik_login(**kwargs)


@lru_cache(maxsize=4)
def signing_keys(issuer: str) -> PyJWKClient:
    return PyJWKClient(f"{issuer}jwks/", timeout=5)


def ensure_token_pair(issuer: str, client_id: str, identity_token: str, access_token: str) -> None:
    if not (issuer and client_id and identity_token and access_token and access_token.isascii()):
        raise AccessDenied()
    try:
        key = signing_keys(issuer).get_signing_key_from_jwt(identity_token)
        claims = jwt.decode(
            identity_token,
            key,
            algorithms=["RS256"],
            issuer=issuer,
            audience=client_id,
            options={"require": ["iss", "aud", "exp", "at_hash"], "strict_aud": True},
        )
    except PyJWTError, ValueError, TypeError:
        raise AccessDenied() from None
    claimed_hash = claims["at_hash"]
    expected_hash = urlsafe_b64encode(sha256(access_token.encode("ascii")).digest()[:16]).rstrip(b"=")
    if not isinstance(claimed_hash, str) or not compare_digest(claimed_hash.encode(), expected_hash):
        raise AccessDenied()


class Users(models.Model):
    _inherit = "res.users"

    launchplane_fallback_partner_id = fields.Many2one("res.partner", copy=False, groups=fields.NO_ACCESS)

    @api.model
    def auth_oauth(self, provider: int, params: dict[str, str]) -> tuple[str, str, str]:
        allowed = production_id(self.env, "provider")
        if allowed:
            if provider != allowed:
                raise AccessDenied()
            client_id = self.env["auth.oauth.provider"].sudo().browse(allowed)["client_id"]
            settings = self.env["ir.config_parameter"].sudo()
            issuer = settings.search([("key", "=", "launchplane.production_issuer")])["value"]
            if not isinstance(issuer, str) or not isinstance(client_id, str):
                raise AccessDenied()
            ensure_token_pair(issuer, client_id, params.get("id_token", ""), params.get("access_token", ""))
        # noinspection PyUnresolvedReferences
        return super().auth_oauth(provider, params)  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownVariableType]

    def _create_user_from_template(self, values: dict[str, Any]) -> models.BaseModel:
        # noinspection PyUnresolvedReferences
        internal = bool(self.env.context.get("oauth_use_internal_template"))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType, reportAttributeAccessIssue]
        makes_contact = internal and not values.get("partner_id") and not self.default_get(["partner_id"]).get("partner_id")
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        user = cast(models.BaseModel, super()._create_user_from_template(values))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        if makes_contact:
            user.sudo().write({"launchplane_fallback_partner_id": user["partner_id"].id})
        return user

    @api.model
    def _auth_oauth_signin(self, provider: int, validation: dict[str, Any], params: dict[str, Any]) -> str | None:
        # The shared callback refreshes the token before it reconciles groups.
        with self.env.cr.savepoint() as attempt:
            # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
            login = cast(str | None, super()._auth_oauth_signin(provider, validation, params))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
            if not login:
                attempt.rollback()
            return login

    def _normalize_authentik_validation(self, validation: dict[str, Any]) -> dict[str, Any]:
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        normalized = cast(dict[str, Any], super()._normalize_authentik_validation(validation))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        if not validation.get("email"):
            normalized.pop("email_verified", None)
        return normalized

    def _is_client_signup(self, provider: int, validation: dict[str, Any]) -> bool:
        # noinspection PyUnresolvedReferences
        if self.env["auth.oauth.provider"].sudo().browse(provider)["name"] != self._authentik_provider_name():  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
            return False
        # noinspection PyUnresolvedReferences,PyUnnecessaryCast
        claimed = cast(set[str], self._extract_authentik_groups(validation))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        names = {name.casefold() for name in claimed}
        client = self.env.ref("launchplane.group_client")
        mappings = (
            self.env["authentik.sso.group.mapping"]
            .sudo()
            .search([("active", "=", True), ("odoo_groups.all_implied_ids", "in", client.ids)])
        )
        return any(
            (mapping["authentik_group"] or "").casefold() in names if names else mapping["is_fallback"] for mapping in mappings
        )

    @api.model
    def _generate_signup_values(self, provider: int, validation: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        values = cast(dict[str, Any], super()._generate_signup_values(provider, validation, params))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        if not self._is_client_signup(provider, validation):
            return values
        contact = self._matched_client(validation)
        token = json.loads(params["state"]).get("t")
        # noinspection PyProtectedMember,PyUnresolvedReferences
        if token and self.env["res.partner"]._signup_retrieve_partner(token, check_validity=True) != contact:  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
            raise AccessDenied()
        return dict(values, partner_id=contact.id, name=contact["name"], email=contact["email"], login=contact["email_normalized"])

    def _matched_client(self, validation: dict[str, Any]) -> models.BaseModel:
        email = validation.get("email")
        if (
            validation.get("email_verified") is not True
            or not isinstance(email, str)
            or not single_email_re.fullmatch(email.strip())
        ):
            raise AccessDenied()
        address = email_normalize(email)  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(address, str) or not address:
            raise AccessDenied()
        products = self.env["launchplane.product"].sudo().with_context({"active_test": False})  # pyright: ignore[reportUnknownMemberType]
        products = products.search([("client_id.email_normalized", "=", address)])
        contact = products["client_id"]
        if len(contact) != 1 or not contact.active or contact.user_ids:
            raise AccessDenied()
        return contact

    def _sync_authentik_groups(self, oauth_user: models.BaseModel, validation: dict[str, Any], provider_id: int) -> None:
        if self._is_client_signup(provider_id, validation):
            new_role = self.env.ref("launchplane.group_client") not in oauth_user["all_group_ids"]
            fallback = oauth_user.sudo()["launchplane_fallback_partner_id"]
            if new_role or fallback == oauth_user["partner_id"]:
                self._link_client(oauth_user, validation)
            if fallback and (fallback == oauth_user["partner_id"] or remove_unused_contact(fallback, oauth_user.ids[0])):
                oauth_user.sudo().write({"launchplane_fallback_partner_id": False})
        # noinspection PyProtectedMember,PyUnresolvedReferences
        super()._sync_authentik_groups(oauth_user, validation, provider_id)  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]

    def _link_client(self, user: models.BaseModel, validation: dict[str, Any]) -> None:
        if self.env["launchplane.product"].sudo().search_count([("client_id", "=", user["partner_id"].id)], limit=1):
            return
        contact = self._matched_client(validation)
        contact.write({"user_ids": [fields.Command.link(user.ids[0])]})
