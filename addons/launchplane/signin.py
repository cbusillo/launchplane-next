import json
from typing import Any, cast

from odoo import api, models
from odoo.exceptions import AccessDenied
from odoo.tools import email_normalize, single_email_re  # pyright: ignore[reportUnknownVariableType]


class Users(models.Model):
    _inherit = "res.users"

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
        token = json.loads(params["state"]).get("t")
        # noinspection PyProtectedMember,PyUnresolvedReferences
        if token and self.env["res.partner"]._signup_retrieve_partner(token, check_validity=True) != contact:  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
            raise AccessDenied()
        return dict(values, partner_id=contact.id, name=contact.name, email=contact.email, login=address)
