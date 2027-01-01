from datetime import timedelta
from typing import Any, Final

from odoo import api, models
from odoo.tools.misc import consteq

from .people import seat_scope
from .requests import records
from .seat_files import LARGEST, source_of_seat_files
from .session_line import SessionLine, now

# A screenshot can show a secret, and nothing here can check a picture for one. A seat fetches it within minutes.
KEPT_FOR: Final = timedelta(days=30)
LONGEST_NUMBER: Final = 9
SENT_TO_A_SEAT: Final = ("body", "=like", '<div class="lp_written"%')


@source_of_seat_files("chat")
def picture_in_the_chat(env: api.Environment, name: str) -> bytes | None:
    number = name.partition("-")[0]
    if not number.isdecimal() or len(number) > LONGEST_NUMBER:
        return None
    lines = records(env, SessionLine).sudo().search([("seat_id", "=", env.uid), ("scope", "=", seat_scope())])
    # noinspection PyProtectedMember
    his = [*lines._in_the_chat(lines._director()), SENT_TO_A_SEAT, ("attachment_ids", "in", [int(number)])]  # pyright: ignore[reportPrivateUsage]
    sent: Any = env["mail.message"].sudo().search([*his, ("date", ">=", now() - KEPT_FOR)], limit=1)
    # A message's time has no fraction of a second.
    line = lines.filtered(lambda each: each["chat_id"].id == sent.res_id and each["create_date"].replace(microsecond=0) <= sent.date)
    # noinspection PyProtectedMember
    if not line or not consteq(line._name_of_picture(int(number)), name):  # pyright: ignore[reportPrivateUsage]
        return None
    picture = sent.attachment_ids.browse(int(number))
    return bytes(picture.raw) if picture.file_size <= LARGEST else None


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
