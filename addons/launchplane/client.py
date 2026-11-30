from typing import Any, cast

from odoo import api, fields, models


def is_client(env: api.Environment) -> bool:
    # noinspection PyUnresolvedReferences
    return env.user.has_groups("launchplane.group_client,!launchplane.group_staff,!base.group_system")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType, reportAttributeAccessIssue]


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


class Users(models.Model):
    _inherit = "res.users"

    launchplane_product_ids = fields.One2many("launchplane.product", "responsible_id", readonly=True)
    launchplane_assigned_ids = fields.One2many("helpdesk.ticket", "user_id", readonly=True)
    launchplane_posted_ids = fields.One2many("mail.message", "create_uid", readonly=True)
