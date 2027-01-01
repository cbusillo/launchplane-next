from datetime import timedelta
from typing import Any, Final

from odoo import api, models

from .requests import records
from .seat_files import source_of_seat_files
from .session_line import SessionLine, now

# A screenshot can show a secret, and nothing here can check a picture for one. A seat fetches it within minutes.
KEPT_FOR: Final = timedelta(days=30)
LONGEST_NUMBER: Final = 9


@source_of_seat_files("chat")
def picture_in_the_chat(env: api.Environment, number: str) -> bytes | None:
    # noinspection PyProtectedMember
    line = records(env, SessionLine)._of_seat(env.uid)  # pyright: ignore[reportPrivateUsage]
    if not line or not number.isdecimal() or len(number) > LONGEST_NUMBER:
        return None
    # noinspection PyProtectedMember
    his = [*line._in_the_chat(line._director()), ("attachment_ids", "in", [int(number)])]  # pyright: ignore[reportPrivateUsage]
    sent: Any = env["mail.message"].sudo().search([*his, ("date", ">=", line["create_date"])], limit=1)
    return bytes(sent.attachment_ids.browse(int(number)).raw) if sent else None


class SeatPictures(models.Model):
    _name = "launchplane.session.line"
    _inherit = "launchplane.session.line"

    @api.autovacuum
    def _delete_old_pictures(self) -> None:
        chats = self.sudo().search([])["chat_id"]
        old: Any = [
            ("model", "=", "discuss.channel"),
            ("res_id", "in", chats.ids),
            ("date", "<", now() - KEPT_FOR),
            ("attachment_ids", "!=", False),
        ]
        self.env["mail.message"].sudo().search(old)["attachment_ids"].unlink()
