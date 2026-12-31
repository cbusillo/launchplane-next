import json
import os
from collections.abc import MutableMapping
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, Protocol, cast
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from odoo import api, fields, http, models
from odoo.addons.authentik_sso.controllers.oauth_login import AuthentikOAuthLogin
from odoo.exceptions import AccessDenied
from odoo.http import request
from odoo.tools import email_normalize, single_email_re  # pyright: ignore[reportUnknownVariableType]

from launchplane.down_alert import CHECKS_HEADER, CHECKS_STOPPED
from launchplane.instance import is_test_copy

from .client import first_visitor, is_client
from .contact_references import remove_unused_contact
from .controllers import IncomingHTTP, client_home, current
from .people import Configuration, is_seat, production_id
from .reports import ARCHIVED_TOO

HOME = "/odoo/launchplane-home"
# Where Odoo opens when nobody asked for a page.
STARTS = (HOME, "/odoo", "/web")
# The Authentik group whose account a copy lets in with the Director's roles except billing, and production refuses.
TEST_AGENTS = "Launchplane Watch Viewers"
# An agent's picture of a copy can end up on a public pull request, so it gets no role that opens billing papers.
BILLING_ROLES = ("account.group_account_invoice", "account.group_account_readonly", "sales_team.group_sale_salesman")


class SignInRequest(Protocol):
    httprequest: IncomingHTTP
    params: MutableMapping[str, object]


class WebRoot(Protocol):
    def index(self, s_action: str | None = None, db: str | None = None, **kwargs: object) -> http.Response: ...
    def web_client(self, s_action: str | None = None, **kwargs: object) -> http.Response: ...


def local_destination(target: object) -> str:
    if not isinstance(target, str) or not target.startswith("/") or "#" in target:
        return HOME
    path = unquote(target.partition("?")[0])
    if path.startswith("//") or "\\" in path or any(ord(char) < 32 or ord(char) == 127 for char in target + path):
        return HOME
    return HOME if target == "/" else target


class ProductionLogin(AuthentikOAuthLogin):
    @http.route()
    def index(self, s_action: str | None = None, db: str | None = None, **kwargs: object) -> http.Response:
        if os.getenv("PLATFORM_INSTANCE") == "prod" and not current.session.uid:
            return http.Response(status=HTTPStatus.UNAUTHORIZED)
        return cast(WebRoot, super()).index(s_action=s_action, db=db, **kwargs)

    @http.route()
    def web_client(self, s_action: str | None = None, **kwargs: object) -> http.Response:
        # Home is the Director's. A Client starts on their own site.
        if current.httprequest.path.rstrip("/") in STARTS and current.session.uid:
            client = current.env(user=current.session.uid)
            if is_client(client):
                return http.Response(status=303, headers={"Location": client_home(client)})
        return cast(WebRoot, super()).web_client(s_action=s_action, **kwargs)

    @http.route()
    def authentik_login(self, **kwargs: object) -> object:  # pyright: ignore[reportIncompatibleMethodOverride]
        from .home import checks_have_stopped

        if os.getenv("PLATFORM_INSTANCE") == "prod":
            signin = cast(SignInRequest, cast(object, request))
            if original := signin.httprequest.headers.get("X-Launchplane-Return-Path"):
                destination = local_destination(original)
                if destination.partition("?")[0] == "/web/login":
                    redirect = parse_qs(urlsplit(destination).query).get("redirect", ["/web"])[0]
                    destination = local_destination(redirect)
                query = urlencode({"redirect": destination}, safe="/")
                headers = {"Location": f"/authentik/login?{query}"}
                if original == "/" and checks_have_stopped(current.env, datetime.now(UTC)):
                    headers[CHECKS_HEADER] = CHECKS_STOPPED
                return http.Response(status=303, headers=headers)
            signin.params["redirect"] = local_destination(signin.params.get("redirect"))
        return super().authentik_login(**kwargs)


class Users(models.Model):
    _inherit = "res.users"

    launchplane_fallback_partner_id = fields.Many2one("res.partner", copy=False, groups=fields.NO_ACCESS)

    # Production signs in only accounts it already has. A Client the company names in Authentik gets one on the first visit.
    @property
    def _authentik_callback_mode(self) -> str | None:
        return "provision" if self.env.context.get("launchplane_client_sign_in") else None  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]

    def _check_credentials(self, credential: dict[str, Any], env: Any) -> dict[str, Any]:  # noqa: ANN401
        if is_seat(self.env(user=self, su=False)):
            raise AccessDenied()
        return super()._check_credentials(credential, env)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    @api.model
    def auth_oauth(self, provider: int, params: dict[str, str]) -> tuple[str, str, str]:
        allowed = production_id(self.env, "provider")
        if allowed:
            if provider != allowed:
                raise AccessDenied()
            configured = self.env["auth.oauth.provider"].sudo().browse(allowed).exists()
            if not configured or configured["name"] != self._authentik_provider_name():  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
                raise AccessDenied()
        # noinspection PyUnresolvedReferences
        return super().auth_oauth(provider, params)  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownVariableType]

    def _authentik_published_keys(self, url: str) -> object:
        # A copy signs in through its own application, and the token must already name that one.
        if production_id(self.env, "provider") and not is_test_copy():
            parameters = cast(Configuration, cast(object, self.env["ir.config_parameter"].sudo()))
            issuer = parameters.get_str("launchplane.production_issuer")
            if not issuer or url != f"{issuer}jwks/":
                raise AccessDenied()
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._authentik_published_keys(url)  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownVariableType]

    def _create_user_from_template(self, values: dict[str, Any]) -> models.BaseModel:
        # noinspection PyUnresolvedReferences
        signup_type: object = self.env.context.get("authentik_signup_user_type")  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownVariableType]
        makes_contact = (
            isinstance(signup_type, str)
            and signup_type == "internal"
            and not values.get("partner_id")
            and not self.default_get(["partner_id"]).get("partner_id")
        )
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        user = cast(models.BaseModel, super()._create_user_from_template(values))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        if makes_contact:
            user.sudo().write({"launchplane_fallback_partner_id": user["partner_id"].id})
        return user

    @api.model
    def _auth_oauth_signin(self, provider: int, validation: dict[str, Any], params: dict[str, Any]) -> str | None:
        # The shared callback refreshes the token before it reconciles groups.
        with self.env.cr.savepoint() as attempt:
            self._admit_test_agent(provider, validation)
            users = self.with_context(launchplane_client_sign_in=self._signs_in_as_client(provider, validation))  # pyright: ignore[reportUnknownMemberType]
            # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
            login = cast(str | None, super(Users, users)._auth_oauth_signin(provider, validation, params))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
            if not login:
                attempt.rollback()
            return login

    # Production refuses an agent outright: it matches people by address, and an agent's could be somebody's there.
    # On a copy it always gets its own account, whoever held its sign-in on the live site.
    def _admit_test_agent(self, provider: int, validation: dict[str, Any]) -> None:
        configured = self.env["auth.oauth.provider"].sudo().browse(provider)
        claims = self._normalize_authentik_validation(validation)
        # noinspection PyUnresolvedReferences
        if configured["name"] != self._authentik_provider_name() or TEST_AGENTS not in self._extract_authentik_groups(claims):  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
            return
        if not is_test_copy():
            raise AccessDenied()
        users = self.sudo().with_context({"active_test": False, "no_reset_password": True})  # pyright: ignore[reportUnknownMemberType]
        director = users.browse(production_id(self.env, "admin")).exists()
        identity = {"oauth_provider_id": provider, "oauth_uid": claims.get("user_id")}
        linked = users.search([(name, "=", value) for name, value in identity.items()])
        if not director or linked["login"] == claims["preferred_username"]:
            return
        linked.write({"oauth_uid": False})
        linked.flush_recordset()
        roles = {"group_ids": [fields.Command.set(self._roles_without_billing(director).ids)], "action_id": director["action_id"].id}
        users.create(identity | roles | {"name": claims["name"], "login": claims["preferred_username"]})
        # Left for later, the new account's picture would be saved as nobody, which fails.
        users.env.flush_all()

    def _roles_without_billing(self, director: models.BaseModel) -> models.BaseModel:
        billing = [role.ids[0] for name in BILLING_ROLES if (role := self.env.ref(name, raise_if_not_found=False))]
        return director["group_ids"] - director["group_ids"].search([("all_implied_ids", "in", billing)])

    def _normalize_authentik_validation(self, validation: dict[str, Any]) -> dict[str, Any]:
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        normalized = cast(dict[str, Any], super()._normalize_authentik_validation(validation))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        if not validation.get("email"):
            normalized.pop("email_verified", None)
        return normalized

    # Only an account that is a Client, or can only become one, has its groups read from Authentik.
    def _signs_in_as_client(self, provider: int, validation: dict[str, Any]) -> bool:
        # noinspection PyUnresolvedReferences
        if self.env["auth.oauth.provider"].sudo().browse(provider)["name"] != self._authentik_provider_name():  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
            return False
        claims = self._normalize_authentik_validation(validation)
        # noinspection PyProtectedMember,PyUnresolvedReferences
        _, named = self._authentik_group_mappings(claims)  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownVariableType]
        granted, client = cast(models.BaseModel, named)["odoo_groups"], self.env.ref("launchplane.group_client")
        if granted["all_implied_ids"] - client["all_implied_ids"]:
            return False
        linked = fields.Domain("oauth_provider_id", "=", provider) & fields.Domain("oauth_uid", "=", claims.get("user_id"))
        account = self.with_context({"active_test": False}).search(linked)  # pyright: ignore[reportUnknownMemberType]
        if not account:
            return granted == client
        only_a_client = not (account["all_group_ids"] - client["all_implied_ids"])
        return is_client(account.env(user=account.ids[0], su=False)) or (granted == client and only_a_client)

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
        contact = first_visitor(self.env, address)
        if not contact:
            raise AccessDenied()
        return contact

    def _sync_authentik_groups(self, oauth_user: models.BaseModel, validation: dict[str, Any], provider_id: int) -> bool:
        if is_seat(oauth_user.env(user=oauth_user, su=False)):
            raise AccessDenied()
        previous_contact = oauth_user["partner_id"]
        if self._is_client_signup(provider_id, validation):
            new_role = self.env.ref("launchplane.group_client") not in oauth_user["all_group_ids"]
            fallback = oauth_user.sudo()["launchplane_fallback_partner_id"]
            if new_role or fallback == oauth_user["partner_id"]:
                self._link_client(oauth_user, validation)
            if fallback and (fallback == oauth_user["partner_id"] or remove_unused_contact(fallback, oauth_user.ids[0])):
                oauth_user.sudo().write({"launchplane_fallback_partner_id": False})
        # noinspection PyProtectedMember,PyUnresolvedReferences
        if super()._sync_authentik_groups(oauth_user, validation, provider_id):  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
            return True
        return oauth_user["partner_id"] != previous_contact

    def _link_client(self, user: models.BaseModel, validation: dict[str, Any]) -> None:
        if self.env["launchplane.product"].sudo().search_count([("client_id", "=", user["partner_id"].id), ARCHIVED_TOO], limit=1):
            return
        contact = self._matched_client(validation)
        contact.write({"user_ids": [fields.Command.link(user.ids[0])]})
