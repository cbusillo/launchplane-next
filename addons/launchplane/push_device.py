from odoo import api, fields, models


class PushDevice(models.Model):
    _inherit = "mail.push.device"

    @api.model
    @api.readonly
    def is_registered(self, endpoint: str) -> bool:
        mine = fields.Domain("endpoint", "=", endpoint) & fields.Domain("partner_id", "=", self.env.user.partner_id.id)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType, reportAttributeAccessIssue]
        return bool(self.sudo().search_count(mine, limit=1))
