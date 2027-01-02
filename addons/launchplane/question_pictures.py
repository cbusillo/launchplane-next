import re
from typing import Any, Final

from markupsafe import Markup
from odoo import api, fields, models

from .seat_files import KEPT_FOR, LARGEST, source_of_seat_files

A_PICTURE: Final = re.compile(r"([0-9]{1,9})-([0-9]{1,9})")
# A session gets only words. The seat fetches the picture itself, with its own key.
PICTURE: Final = "[A picture on this question: {0}. To see it: picture.py {0}, or GET /seat-files/{0} with your key]"
ONLY_A_PICTURE: Final = "(A picture, without words)"


# It says later that a picture was here.
WITH_A_PICTURE: Final = Markup('<div class="lp_with_a_picture">%s</div>')
MARK: Final = str(WITH_A_PICTURE).partition("%")[0]


def _is_too_old(message: models.BaseModel) -> bool:
    return message["date"] < fields.Datetime.now() - KEPT_FOR  # pyright: ignore[reportUnknownMemberType]


def _what_became_of_it(message: models.BaseModel) -> str:
    if message["attachment_ids"] or not str(message["body"]).startswith(MARK):
        return ""
    if _is_too_old(message):
        return str(message.env._("The picture that was here is gone after %s days.", KEPT_FOR.days))  # pyright: ignore[reportUnknownMemberType]
    return str(message.env._("The picture that was here went with the retracted answer."))  # pyright: ignore[reportUnknownMemberType]


def names_of(message: models.BaseModel) -> str:
    named = [PICTURE.format(f"question-{message['res_id']}-{each}") for each in message["attachment_ids"].ids]
    return "\n".join(named) or _what_became_of_it(message)


def as_images(message: models.BaseModel) -> Markup:
    image = Markup(
        '<a href="/web/image/%s" target="_blank" class="d-block mt-2">'
        '<img src="/web/image/%s/800x800" alt="Picture" class="img-fluid rounded" style="max-height: 16rem"/></a>'
    )
    shown = Markup("").join(image % (each, each) for each in message["attachment_ids"].ids)
    gone = _what_became_of_it(message)
    return shown or (Markup('<div class="small fst-italic mt-1">%s</div>') % gone if gone else shown)


# Every seat may read every question, but a screenshot can show more than words. So only the one that asked gets it.
@source_of_seat_files("question")
def picture_on_a_question(env: api.Environment, name: str) -> bytes | None:
    if not (asked := A_PICTURE.fullmatch(name)):
        return None
    question: Any = env["launchplane.question"].search([("id", "=", int(asked[1])), ("create_uid", "=", env.uid)])
    sent = question.sudo().message_ids.filtered_domain([("attachment_ids", "in", [int(asked[2])])])
    if not sent or _is_too_old(sent):
        return None
    picture = sent.attachment_ids.browse(int(asked[2]))
    return bytes(picture.raw) if picture.file_size <= LARGEST else None


# What he takes back is gone, also for a seat that didn't look yet. His words stay, as on every question.
def take_back(question: models.BaseModel, turns: models.BaseModel) -> None:
    written = turns.filtered_domain([("harness", "=", "launchplane"), ("question_id", "=", question.ids[0])])
    numbers = [int(turn["entry"]) for turn in written]
    messages: Any = question.sudo()["message_ids"]
    messages.filtered_domain([("id", "in", numbers)]).attachment_ids.unlink()
