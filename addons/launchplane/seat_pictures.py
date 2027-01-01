from datetime import timedelta
from typing import Any, Final

from odoo import api, models

from .requests import records
from .seat_files import LARGEST, source_of_seat_files
from .session_line import SessionLine, now

# A screenshot can show a secret, and nothing here can check a picture for one. A seat fetches it within minutes.
KEPT_FOR: Final = timedelta(days=30)
LONGEST_NUMBER: Final = 9
SENT_TO_A_SEAT: Final = ("body", "=like", '<div class="lp_written"%')


@source_of_seat_files("chat")
def picture_in_the_chat(env: api.Environment, number: str) -> bytes | None:
    # noinspection PyProtectedMember
    line = records(env, SessionLine)._of_seat(env.uid)  # pyright: ignore[reportPrivateUsage]
    if not line or not number.isdecimal() or len(number) > LONGEST_NUMBER:
        return None
    since = max(line["create_date"], now() - KEPT_FOR)
    # noinspection PyProtectedMember
    his = [*line._in_the_chat(line._director()), SENT_TO_A_SEAT, ("attachment_ids", "in", [int(number)])]  # pyright: ignore[reportPrivateUsage]
    sent: Any = env["mail.message"].sudo().search([*his, ("date", ">=", since)], limit=1)
    picture = sent.attachment_ids.browse(int(number)) if sent else None
    return bytes(picture.raw) if picture and picture.file_size <= LARGEST else None


class SeatPictures(models.Model):
    _name = "launchplane.session.line"
    _inherit = "launchplane.session.line"

    # The mark on the message says that it went to a seat, also once that seat's chat is switched off.
    @api.autovacuum
    def _delete_old_pictures(self) -> None:
        messages: Any = self.env["mail.message"].sudo()
        pictures: Any = [("model", "=", "discuss.channel"), ("attachment_ids", "!=", False)]
        old = messages.search([*pictures, SENT_TO_A_SEAT, ("date", "<", now() - KEPT_FOR)])
        elsewhere = messages.search([("attachment_ids", "in", old.attachment_ids.ids), ("id", "not in", old.ids)])
        (old.attachment_ids - elsewhere.attachment_ids).unlink()
