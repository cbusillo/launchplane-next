# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
from typing import Any, Literal, Self, cast

from odoo import api, fields, models
from odoo.exceptions import ValidationError


class Team(models.Model):
    _inherit = "helpdesk.ticket.team"

    portal_partner_id = fields.Many2one("res.partner", string="Portal customer", ondelete="restrict", index=True)

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if "portal_partner_id" in vals and not vals["portal_partner_id"]:
            self._check_customer_tickets()
        return super().write(vals)

    @api.ondelete(at_uninstall=False)  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _check_customer_tickets(self) -> None:
        teams = self.filtered_domain([("portal_partner_id", "!=", False)])
        tickets = self.env["helpdesk.ticket"].sudo().with_context({"active_test": False})  # pyright: ignore[reportUnknownMemberType]
        if teams and tickets.search_count([("team_id", "in", teams.ids)], limit=1):
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("Keep the team and its portal customer while customer tickets exist."))  # pyright: ignore[reportUnknownMemberType]


class Ticket(models.Model):
    _inherit = "helpdesk.ticket"

    notes = fields.Html(groups="helpdesk_mgmt.group_helpdesk_user_own,base.group_system")
    portal_filing_key = fields.Char(copy=False, groups=fields.NO_ACCESS)
    _portal_filing_once = models.Constraint("UNIQUE(create_uid, portal_filing_key)", "This filing already has a ticket.")

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        tickets = super().create(vals_list)
        for ticket in tickets:
            if ticket.sudo()["portal_filing_key"] and ticket["user_id"]:
                owner_ticket: Any = ticket
                owner_ticket.activity_schedule("mail.mail_activity_data_todo", user_id=ticket["user_id"].id)
        # noinspection PyTypeChecker
        return tickets

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if "team_id" in vals and self.sudo()["team_id"]["portal_partner_id"]:
            team = self.env["helpdesk.ticket.team"].sudo().browse(vals["team_id"] or [])
            if not team["portal_partner_id"]:
                # noinspection PyProtectedMember
                raise ValidationError(self.env._("Choose a customer-scoped team for this ticket."))  # pyright: ignore[reportUnknownMemberType]
        return super().write(vals)

    def _notify_get_recipients(self, message: models.Model, **kwargs: object) -> list[dict[str, Any]]:
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        recipients = cast(list[dict[str, Any]], super()._notify_get_recipients(message, **kwargs))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if not self.sudo()["team_id"]["portal_partner_id"]:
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
        if (
            ticket.sudo().exists()
            and ticket.sudo()["team_id"]["portal_partner_id"]
            and not ticket.sudo(flag=False).has_access("read")
        ):
            return self.browse()
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._get_thread_with_access(thread_id, **kwargs)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
