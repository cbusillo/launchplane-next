from typing import Any, cast

from odoo import api, fields, models
from odoo.tools import email_normalize  # pyright: ignore[reportUnknownVariableType]


def is_client(env: api.Environment) -> bool:
    # noinspection PyUnresolvedReferences
    return env.user.has_groups("launchplane.group_client,!launchplane.group_staff,!base.group_system")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType, reportAttributeAccessIssue]


# The product's Client who gets an account by signing in with this address for the first time.
def first_visitor(env: api.Environment, address: str) -> models.BaseModel:
    products = env["launchplane.product"].sudo().with_context({"active_test": False})  # pyright: ignore[reportUnknownMemberType]
    contact = products.search([("client_id.email_normalized", "=", address)])["client_id"]
    return contact if len(contact) == 1 and contact.active and not contact.user_ids else contact.browse()


def client_address(client: models.BaseModel) -> str:
    address = cast(object, email_normalize(client["email"]))
    if not isinstance(address, str) or not address:
        return ""
    has_account = any(user["active"] and is_client(client.env(user=user.id, su=False)) for user in client["user_ids"])
    return address if has_account or first_visitor(client.env, address) == client else ""


class Access(models.Model):
    _inherit = "ir.access"

    def _get_all_access(self) -> dict[str, tuple[Any, ...]]:
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        rules = cast(dict[str, tuple[Any, ...]], super()._get_all_access())  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        if self.env.su or not self.env.uid or not is_client(self.env):
            return rules
        return self._client_grants(
            (self.env.ref("launchplane.group_client") | self.env.ref("helpdesk_mgmt_team_portal_scope.group_team_customer")).ids,
            rules,
        )

    @api.ormcache("tuple(client_group_ids)", cache="stable")
    def _client_grants(self, client_group_ids: list[int], rules: dict[str, tuple[Any, ...]]) -> dict[str, tuple[Any, ...]]:
        return {
            model: tuple(rule for rule in entries if not rule.group_id or rule.group_id in client_group_ids)
            for model, entries in rules.items()
        }


class Activities(models.AbstractModel):
    _inherit = "mail.activity.mixin"

    activity_ids = fields.One2many(bypass_search_access=False)
    activity_summary = fields.Char(related_sudo=False)
    activity_type_id = fields.Many2one(related_sudo=False)
    activity_type_icon = fields.Char(related_sudo=False)


class Users(models.Model):
    _inherit = "res.users"

    launchplane_product_ids = fields.One2many("launchplane.product", "responsible_id", readonly=True)
    launchplane_assigned_ids = fields.One2many("helpdesk.ticket", "user_id", readonly=True)
    launchplane_posted_ids = fields.One2many("mail.message", "create_uid", readonly=True)


class Thread(models.AbstractModel):
    _inherit = "mail.thread"

    # A Client writes to everyone who follows. Suggesting people asks the Client for our addresses.
    def _message_get_suggested_recipients_batch(self, *args: object, **kwargs: object) -> dict[int, list[dict[str, Any]]]:
        if is_client(self.env):
            # noinspection PyUnnecessaryCast
            return {cast(int, record.id): [] for record in self}
        # noinspection PyProtectedMember,PyUnnecessaryCast,PyUnresolvedReferences
        return cast(dict[int, list[dict[str, Any]]], super()._message_get_suggested_recipients_batch(*args, **kwargs))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]

    # Odoo reads every message here to suggest who to write to, and fails on one the reader can't open.
    def _sort_suggested_messages(self, messages: models.BaseModel) -> models.BaseModel:
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._sort_suggested_messages(messages._filtered_access("read"))  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
