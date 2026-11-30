from typing import Any, Literal, Self, cast

from odoo import api, fields, models
from odoo.exceptions import ValidationError


from .description import Description


class Product(models.Model):
    _name = "launchplane.product"
    _description = "Launchplane Product"
    _order = "name, id"

    team_id = fields.Many2one("helpdesk.ticket.team", required=True, ondelete="restrict", copy=False)
    name = fields.Char(compute="_compute_name", inverse="_inverse_name", store=True, required=True, copy=True)
    description = Description()
    _unique_name = models.Constraint("unique(name)", "A product name identifies one product.")
    client_id = fields.Many2one("res.partner", string="Client", required=True, ondelete="restrict")
    responsible_id = fields.Many2one(
        related="team_id.user_id", string="Report owner", readonly=False, store=True, required=True, copy=True
    )
    _unique_team = models.Constraint("UNIQUE(team_id)", "A Helpdesk team can represent only one product.")

    @api.depends("team_id.name")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_name(self) -> None:
        for product in self:
            product["name"] = product["team_id"].with_context(lang="en_US").name

    def _inverse_name(self) -> None:
        for product in self:
            product["team_id"].with_context(lang="en_US").name = product["name"]

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        vals_list = [self._add_missing_default_values(values) for values in vals_list]
        for values in vals_list:
            if not values.get("team_id"):
                team = self.env["helpdesk.ticket.team"].create({"name": values.get("name"), "user_id": values.get("responsible_id")})
                values["team_id"] = team.id
        # noinspection PyTypeChecker
        return super().create(vals_list)

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if "team_id" in vals and self.filtered_domain([("team_id", "!=", vals["team_id"])]):
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("Edit the name or owner on this product to update its team."))  # pyright: ignore[reportUnknownMemberType]
        return super().write(vals)

    def action_start_report(self) -> dict[str, str]:
        self.ensure_one()
        self.check_access("read")
        return {"type": "ir.actions.act_url", "url": f"/new/ticket?team={self['team_id'].id}", "target": "self"}


class Team(models.Model):
    _inherit = "helpdesk.ticket.team"

    launchplane_product_ids = fields.One2many("launchplane.product", "team_id", bypass_search_access=True)


class Ticket(models.Model):
    _inherit = "helpdesk.ticket"

    launchplane_product_id = fields.Many2one(
        "launchplane.product", compute="_compute_product", store=True, ondelete="restrict", index=True
    )

    @api.depends("team_id.launchplane_product_ids")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_product(self) -> None:
        for ticket in self:
            ticket["launchplane_product_id"] = ticket["team_id"]["launchplane_product_ids"]

    filing_key = fields.Char(copy=False, groups=fields.NO_ACCESS)
    _filing_once = models.Constraint("UNIQUE(create_uid, filing_key)", "This filing already has a ticket.")

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        tickets = super().create(vals_list)
        for ticket in tickets:
            if ticket.sudo()["filing_key"] and ticket["user_id"]:
                owner_ticket: Any = ticket
                owner_ticket.activity_schedule("mail.mail_activity_data_todo", user_id=ticket["user_id"].id)
        # noinspection PyTypeChecker
        return tickets

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if "team_id" in vals and self.sudo()["launchplane_product_id"]:
            team = self.env["helpdesk.ticket.team"].sudo().browse(vals["team_id"] or [])
            if not team["launchplane_product_ids"]:
                # noinspection PyProtectedMember
                raise ValidationError(self.env._("Choose a product team for this report."))  # pyright: ignore[reportUnknownMemberType]
        return super().write(vals)

    def _notify_get_recipients(self, message: models.Model, **kwargs: object) -> list[dict[str, Any]]:
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        recipients = cast(list[dict[str, Any]], super()._notify_get_recipients(message, **kwargs))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if not self.sudo()["launchplane_product_id"]:
            return recipients
        return [
            recipient
            for recipient in recipients
            if recipient.get("uid")
            and self.with_user(recipient["uid"]).has_access("read")
            and message.with_user(recipient["uid"]).has_access("read")
        ]

    def _get_thread_with_access(self, thread_id: int, **kwargs: object) -> models.BaseModel:
        ticket = self.browse(thread_id)
        if ticket.sudo().exists() and ticket.sudo()["launchplane_product_id"] and not ticket.sudo(False).has_access("read"):
            return self.browse()
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._get_thread_with_access(thread_id, **kwargs)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
