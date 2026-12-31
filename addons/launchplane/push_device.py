import json
from typing import Any, Final

from odoo import api, fields, models

from .people import production_id

MORNING: Final = 8


class PushDevice(models.Model):
    _inherit = "mail.push.device"

    @api.model
    @api.readonly
    def is_registered(self, endpoint: str) -> bool:
        reader: Any = self.env.user
        mine: Any = [("endpoint", "=", endpoint), ("partner_id", "=", reader.partner_id.id)]
        return bool(self.sudo().search_count(mine, limit=1))

    @api.private
    def the_directors(self) -> models.BaseModel:
        owner: Any = self.env["res.users"].sudo().browse(production_id(self.env, "admin"))
        return self.sudo().search([("partner_id", "=", owner.partner_id.id or 0)], order="id")

    # Odoo's own queue sends it once this is saved, so a device that doesn't answer never holds anyone up.
    @api.private
    def ring(self, title: str, body: str, opens: models.BaseModel) -> None:
        clock: Any = self.env["res.users"].browse(production_id(self.env, "admin"))
        # noinspection PyProtectedMember
        waiting = sum(group["total_count"] for group in clock.with_user(clock)._get_activity_groups())
        data = {"model": opens._name, "res_id": opens.ids[0], "waiting": waiting}  # pyright: ignore[reportPrivateUsage]
        options = {"body": body, "icon": "/launchplane/app/icon-192.png", "silent": True, "data": data}
        thread: Any = self.env["mail.thread"]
        # noinspection PyProtectedMember
        payload = thread._web_push_truncate_payload({"title": title, "options": options})
        self.env["mail.push"].sudo().create([{"mail_push_device_id": device, "payload": json.dumps(payload)} for device in self.ids])
        sender: Any = self.env.ref("mail.ir_cron_web_push_notification").sudo()
        # noinspection PyProtectedMember
        sender._trigger()

    # An hourly job asks, so it's the Director's own morning all year. A question already rang when it was asked.
    @api.model
    def _ring_for_what_is_due(self) -> None:
        director: Any = self.env["res.users"].sudo().browse(production_id(self.env, "admin")).exists()
        devices: Any = self.the_directors()
        now = fields.Datetime.context_timestamp(director.with_context(tz=director.tz), fields.Datetime.now())  # pyright: ignore[reportUnknownMemberType]
        if not devices or now.hour != MORNING:
            return
        today: list[Any] = [
            ("user_id", "=", director.id),
            ("date_deadline", "=", now.date()),
            ("res_model", "!=", "launchplane.question"),
        ]
        due: Any = self.env["mail.activity"].sudo().search(today, order="id")
        if due:
            first = due[0]
            words = ", ".join(dict.fromkeys(each.summary or each.activity_type_id.name for each in due))
            title = "Due today" if len(due) == 1 else f"{len(due)} things are due today"
            devices.ring(title, words, self.env[first.res_model].browse(first.res_id) if first.res_model else first)
