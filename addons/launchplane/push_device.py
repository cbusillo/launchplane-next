from typing import Any

from odoo import api, models


class PushDevice(models.Model):
    _inherit = "mail.push.device"

    @api.model
    @api.readonly
    def is_registered(self, endpoint: str) -> bool:
        reader: Any = self.env.user
        mine: Any = [("endpoint", "=", endpoint), ("partner_id", "=", reader.partner_id.id)]
        return bool(self.sudo().search_count(mine, limit=1))
