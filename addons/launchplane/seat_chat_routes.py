from http import HTTPStatus

from odoo import http
from odoo.exceptions import UserError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from launchplane.secret_scan import SecretScanUnavailable

from .brief import choices_of
from .controllers import bearer_post, current, json_response
from .people import is_seat
from .requests import records
from .seat_chat import Entry, SeatChat


class EntryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    entry: str = Field(min_length=1)
    speaker: str = Field(pattern="^(director|seat)$")
    text: str = Field(min_length=1)
    said_at: str


class CopyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    session: str = Field(min_length=1)
    entries: list[EntryInput]


def refused(why: str, status: HTTPStatus = HTTPStatus.FORBIDDEN) -> http.Response:
    return json_response({"error": why}, status)


def chat_of_the_key() -> SeatChat | None:
    env = current.env
    # noinspection PyProtectedMember
    return records(env, SeatChat)._of_seat(env.user) if is_seat(env) else None  # pyright: ignore[reportPrivateUsage]


NOT_A_SEAT = "Use a Seat's key."


# noinspection PyProtectedMember
class SeatChatController(http.Controller):
    @bearer_post("/launchplane/seat-chat/copy")
    def copy(self, **values: object) -> http.Response:
        if not (chat := chat_of_the_key()):
            return refused(NOT_A_SEAT)
        try:
            data = CopyInput.model_validate(values)
        except ValidationError:
            return refused("The copied entries are malformed.", HTTPStatus.BAD_REQUEST)
        entries = [Entry(row.entry, row.speaker, row.text, row.said_at) for row in data.entries]
        try:
            last = chat._copy_from_terminal(data.session, entries)  # pyright: ignore[reportPrivateUsage]
        except SecretScanUnavailable:
            return refused("The entries could not be checked for secrets.", HTTPStatus.SERVICE_UNAVAILABLE)
        return json_response({"last": last})

    @bearer_post("/launchplane/seat-chat/ask")
    def ask(self, **values: object) -> http.Response:
        if not (chat := chat_of_the_key()):
            return refused(NOT_A_SEAT)
        if bool(values.get("product_id")) == bool(values.get("step")):
            return refused('Name one "step" or one "product_id".', HTTPStatus.UNPROCESSABLE_CONTENT)
        try:
            question = chat._ask_once(dict(values))  # pyright: ignore[reportPrivateUsage]
        except UserError as error:
            return refused(str(error), HTTPStatus.UNPROCESSABLE_CONTENT)
        labels = [choice.label for choice in choices_of(question["choices"])]
        return json_response({"number": f"Q{question.ids[0]}", "subject": question["subject"], "choices": labels})

    @bearer_post("/launchplane/seat-chat/took")
    def took(self, question: int, choice: str, message: int) -> http.Response:
        if not (chat := chat_of_the_key()):
            return refused(NOT_A_SEAT)
        try:
            taken = chat._take(question, choice, message)  # pyright: ignore[reportPrivateUsage]
        except UserError as error:
            return refused(str(error), HTTPStatus.UNPROCESSABLE_CONTENT)
        return json_response({"number": f"Q{question}", "subject": taken["subject"], "reading": choice})

    @bearer_post("/launchplane/seat-chat/waiting")
    def waiting(self) -> http.Response:
        if not (chat := chat_of_the_key()):
            return refused(NOT_A_SEAT)
        return json_response(chat._what_waits())  # pyright: ignore[reportPrivateUsage]

    @bearer_post("/launchplane/seat-chat/reached")
    def reached(self, message: int) -> http.Response:
        if not (chat := chat_of_the_key()):
            return refused(NOT_A_SEAT)
        found = chat._waiting().filtered(lambda turn: turn["chat_message_id"].id == message)  # pyright: ignore[reportPrivateUsage]
        if found:
            chat._reached(found["chat_message_id"])  # pyright: ignore[reportPrivateUsage]
        return json_response({"reached": bool(found)})
