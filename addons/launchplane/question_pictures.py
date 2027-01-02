import re
from typing import Any, Final

from markupsafe import Markup
from odoo import api, models

from .seat_files import LARGEST, source_of_seat_files

A_PICTURE: Final = re.compile(r"([0-9]{1,9})-([0-9]{1,9})")
# A session gets only words. The seat fetches the picture itself, with its own key.
PICTURE: Final = "[A picture on this question: {0}. To see it: picture.py {0}, or GET /seat-files/{0} with your key]"
ONLY_A_PICTURE: Final = "(A picture, without words)"


def names_of(message: models.BaseModel) -> str:
    return "\n".join(PICTURE.format(f"question-{message['res_id']}-{each}") for each in message["attachment_ids"].ids)


def as_images(message: models.BaseModel) -> Markup:
    image = Markup(
        '<a href="/web/image/%s" target="_blank" class="d-block mt-2">'
        '<img src="/web/image/%s/800x800" alt="Picture" class="img-fluid rounded" style="max-height: 16rem"/></a>'
    )
    return Markup("").join(image % (each, each) for each in message["attachment_ids"].ids)


# The seat's own rules say which questions it may read, and each picture goes with its question.
@source_of_seat_files("question")
def picture_on_a_question(env: api.Environment, name: str) -> bytes | None:
    if not (asked := A_PICTURE.fullmatch(name)):
        return None
    question: Any = env["launchplane.question"].search([("id", "=", int(asked[1]))])
    picture = question.sudo().message_ids.attachment_ids.filtered_domain([("id", "=", int(asked[2]))])
    if not picture:
        return None
    return bytes(picture.raw) if picture.file_size <= LARGEST else None


# What he takes back is gone, also for a seat that didn't look yet. His words stay, as on every question.
def take_back(question: models.BaseModel, turns: models.BaseModel) -> None:
    written = turns.filtered_domain([("harness", "=", "launchplane"), ("question_id", "=", question.ids[0])])
    numbers = [int(turn["entry"]) for turn in written]
    messages: Any = question.sudo()["message_ids"]
    messages.filtered_domain([("id", "in", numbers)]).attachment_ids.unlink()
