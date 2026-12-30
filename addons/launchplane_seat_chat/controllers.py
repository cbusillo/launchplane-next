from functools import partial
from http import HTTPStatus

from odoo import http
from odoo.addons.launchplane.brief import choices_of
from odoo.addons.launchplane.controllers import bearer_post, current, json_response
from odoo.addons.launchplane.decisions import CAPTURE
from odoo.addons.launchplane.people import has_group, is_seat
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from launchplane.secret_scan import SecretScanUnavailable

from .chat import Entry, SeatChat

copy_route = partial(
    http.route, auth="bearer", bearer_scope="launchplane.capture", type="json2", methods=["POST"], save_session=False
)


class EntryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    entry: str = Field(min_length=1)
    speaker: str = Field(pattern="^(chris|seat)$")
    text: str = Field(min_length=1)
    said_at: str
    questions: list[int]


class CopyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    seat: str
    session: str = Field(min_length=1)
    entries: list[EntryInput]


def refused(why: str, status: HTTPStatus = HTTPStatus.FORBIDDEN) -> http.Response:
    return json_response({"error": why}, status)


class SeatChatController(http.Controller):
    @staticmethod
    def own_chat() -> SeatChat | None:
        env = current.env
        # A key belongs to one seat, so it can only reach that seat's chat.
        return env["discuss.channel"]._seat_chat(env.user) if is_seat(env) else None

    @copy_route("/launchplane/seat-chat/copy")
    def copy(self, **values: object) -> http.Response:
        env = current.env
        if not has_group(env, CAPTURE):
            return refused("Use the scoped turn capture key.")
        try:
            data = CopyInput.model_validate(values)
        except ValidationError:
            return refused("The copied entries are malformed.", HTTPStatus.BAD_REQUEST)
        seat = env["res.users"].sudo().search([("login", "=", data.seat)])
        if not seat or not is_seat(seat.with_user(seat).env):
            return refused("No Seat has that login.", HTTPStatus.NOT_FOUND)
        try:
            last = env["discuss.channel"]._seat_chat(seat)._copy(data.session, [Entry(**row.model_dump()) for row in data.entries])
        except SecretScanUnavailable:
            return refused("The entries could not be checked for secrets.", HTTPStatus.SERVICE_UNAVAILABLE)
        return json_response({"last": last})

    @bearer_post("/launchplane/seat-chat/ask")
    def ask(self, **values: object) -> http.Response:
        if not (chat := self.own_chat()):
            return refused("Use a Seat's key.")
        question = chat._ask(dict(values))
        labels = [choice.label for choice in choices_of(question["choices"])]
        return json_response({"number": question["chat_number"], "subject": question["subject"], "choices": labels})

    @bearer_post("/launchplane/seat-chat/waiting")
    def waiting(self) -> http.Response:
        return json_response(chat._tell()) if (chat := self.own_chat()) else refused("Use a Seat's key.")

    @bearer_post("/launchplane/seat-chat/reached")
    def reached(self, message: int) -> http.Response:
        if not (chat := self.own_chat()):
            return refused("Use a Seat's key.")
        found = chat._waiting().filtered(lambda turn: turn["chat_message_id"].id == message)
        if found:
            chat._reached(found["chat_message_id"])
        return json_response({"reached": bool(found)})
