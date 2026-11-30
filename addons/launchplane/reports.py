from typing import Any, cast

from odoo import fields, models

from .client import is_client
from .description import Description


class Product(models.Model):
    _name = "launchplane.product"
    _description = "Launchplane Product"
    _order = "name, id"

    name = fields.Char(required=True)
    description = Description()
    _unique_name = models.Constraint("unique(name)", "A product name identifies one product.")

    client_id = fields.Many2one("res.partner", string="Client", required=True, ondelete="restrict")
    responsible_id = fields.Many2one("res.users", string="Report owner", required=True, domain=[("share", "=", False)])

    def action_start_report(self) -> dict[str, Any]:
        self.ensure_one()
        self.check_access("read")
        filings = self.env["launchplane.report.filing"]
        values = filings.default_get(["lane", "release"])
        values["product_id"] = self.id
        filing = filings.with_context({}).create(values)  # pyright: ignore[reportUnknownMemberType]
        # noinspection PyProtectedMember
        title = self.env._("File an issue report")  # pyright: ignore[reportUnknownMemberType]
        return {
            "type": "ir.actions.act_window",
            "name": title,
            "res_model": "launchplane.report.filing",
            "res_id": filing.id,
            "views": [(False, "form")],
            "target": "current",
        }


class Task(models.Model):
    _inherit = "project.task"

    launchplane_product_id = fields.Many2one("launchplane.product", string="Product", ondelete="restrict", index=True)
    report_lane = fields.Char(string="Reported lane")
    report_release = fields.Char(string="Reported release")

    filing_key = fields.Char(copy=False, groups="base.group_system")
    _filing_once = models.Constraint("UNIQUE (launchplane_product_id, create_uid, filing_key)", "This filing already has a report.")

    def _portal_ensure_token(self) -> str | bool:
        if self.sudo()["launchplane_product_id"]:
            return False
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._portal_ensure_token()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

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
        task = self.browse(thread_id)
        if task.sudo().exists() and task.sudo()["launchplane_product_id"] and not task.sudo(False).has_access("read"):
            return self.browse()
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._get_thread_with_access(thread_id, **kwargs)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    def _message_get_suggested_recipients(self, *args: object, **kwargs: object) -> list[dict[str, Any]]:
        if is_client(self.env):
            return []
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._message_get_suggested_recipients(*args, **kwargs)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType, reportAttributeAccessIssue]
