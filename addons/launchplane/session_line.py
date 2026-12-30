from datetime import UTC, datetime, timedelta
from typing import Any, Self, cast

from lxml import html
from markupsafe import Markup
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from pydantic import BaseModel, ConfigDict

from launchplane.secret_scan import SecretScanUnavailable, transcript_matches

from .decisions import is_director_session, refuse_secrets
from .people import production_id
from .requests import records

AWAY_AFTER = timedelta(minutes=2)
LONGEST_REPLY = 16_000


LEFT_OUT = "[Not copied: this looked like it had a secret in it.]"
UNCHECKED = "[Not copied: this couldn't be checked for secrets. It is in the terminal.]"
COMMAND = "message-"


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


class Event(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    type: str
    session_id: str
    session_epoch: str
    message: str | None = None
    assistant_message: str | None = None
    command_id: str | None = None
    capabilities: list[str] = []


def words_typed_in(body: object) -> str:
    if not isinstance(body, Markup):
        return body if isinstance(body, str) else ""
    page: Any = html.fragment_fromstring(str(body), create_parent="div")
    for line_break in page.iter("br"):
        line_break.tail = "\n" + (line_break.tail or "")
    return str(page.text_content()).replace("\N{NO-BREAK SPACE}", " ")


def without_secrets(text: str) -> str:
    try:
        return LEFT_OUT if transcript_matches(text, "") else text
    except SecretScanUnavailable:
        return UNCHECKED


class SessionLine(models.Model):
    _name = "launchplane.session.line"
    _description = "A Seat's live conversation with the Director"

    seat_id = fields.Many2one("res.users", required=True, ondelete="restrict")
    chat_id = fields.Many2one("discuss.channel", required=True, ondelete="restrict", index=True)
    session = fields.Char()
    epoch = fields.Char()
    heard_at = fields.Datetime()
    takes_messages = fields.Boolean()

    _one_for_each_seat = models.UniqueIndex("(seat_id)")

    @api.model
    def _of_seat(self, seat: int) -> Self:
        return self.sudo().search([("seat_id", "=", seat)])

    @api.model
    def _open_for(self, seat: models.BaseModel) -> Self:
        if line := self._of_seat(seat.ids[0]):
            return line
        director: Any = self.env["discuss.channel"].with_user(self._director()).sudo()
        # noinspection PyProtectedMember
        chat = director._get_or_create_chat([seat["partner_id"].id])
        return self.sudo().create([{"seat_id": seat.id, "chat_id": chat.id}])

    def _director(self) -> models.BaseModel:
        return self.env["res.users"].sudo().browse(production_id(self.env, "admin"))

    def _is_held_by_another(self, session: str) -> bool:
        heard = self.heard_at
        lately = isinstance(heard, datetime) and heard > now() - AWAY_AFTER
        return bool(self.session) and self.session != session and lately

    def _begin(self, hello: Event) -> bool:
        self.lock_for_update()
        if self._is_held_by_another(hello.session_id):
            return False
        self.write(
            {
                "session": hello.session_id,
                "epoch": hello.session_epoch,
                "heard_at": now(),
                "takes_messages": "reply" in hello.capabilities,
            }
        )
        return True

    def _hear(self, event: Event) -> None:
        if (self.session, self.epoch) != (event.session_id, event.session_epoch):
            return
        self.write({"heard_at": now()})
        match event.type:
            case "user_message" if event.message:
                self._copy(self._director(), event.message, typed_in_the_terminal=True)
            case "turn_complete" if event.assistant_message:
                self._copy(self["seat_id"], event.assistant_message)
            case "notice" | "error" if event.message:
                self._copy(self["seat_id"], event.message)
            case "command_ack" if event.command_id:
                self._reached(event.command_id)
            case "session_end":
                self.write({"session": False, "epoch": False})
            case _:
                pass

    def _copy(self, author: models.BaseModel, text: str, *, typed_in_the_terminal: bool = False) -> None:
        body = Markup('<span style="white-space: pre-wrap">%s</span>') % without_secrets(text)
        if typed_in_the_terminal:
            # noinspection PyProtectedMember
            body += Markup('<div class="small text-muted">%s</div>') % self.env._("Typed in the terminal")  # pyright: ignore[reportUnknownMemberType]
        # noinspection PyProtectedMember
        self["chat_id"]._post_from_session(author, body)

    def _seat_in_chat(self) -> models.BaseModel:
        members = cast(models.BaseModel, self["chat_id"]["channel_member_ids"])
        return members.filtered(lambda member: member["partner_id"] == self["seat_id"]["partner_id"])

    def _waiting(self) -> models.BaseModel:
        written: list[Any] = [
            ("model", "=", "discuss.channel"),
            ("res_id", "=", self["chat_id"].id),
            ("message_type", "=", "comment"),
            ("create_uid", "=", self._director().id),
            ("id", ">", self._seat_in_chat()["seen_message_id"].id or 0),
        ]
        return self.env["mail.message"].sudo().search(written, order="id")

    def _next_message(self) -> dict[str, object] | None:
        waiting = self._waiting()[:1]
        if not waiting or not self.session or not self.takes_messages:
            return None
        return {
            "type": "command",
            "kind": "reply",
            "command_id": f"{COMMAND}{waiting.id}",
            "session_id": self.session,
            "session_epoch": self.epoch,
            "text": words_typed_in(waiting["body"]),
            "issued_by": "Launchplane",
        }

    def _reached(self, command: str) -> None:
        first = self._waiting()[:1]
        if first and command == f"{COMMAND}{first.id}":
            member: Any = self._seat_in_chat()
            # noinspection PyProtectedMember
            member._set_last_seen_message(first)

    def _tell(self) -> None:
        bus: Any = self.env["bus.bus"].sudo()
        # noinspection PyProtectedMember
        bus._sendone((self, "waiting"), "launchplane.session.line", {})


class SessionChat(models.Model):
    _name = "discuss.channel"
    _inherit = "discuss.channel"

    def _line(self) -> SessionLine:
        return records(self.env, SessionLine).sudo().search([("chat_id", "in", self.ids)])

    def message_post(self, **kwargs: object) -> models.BaseModel:
        parent: Any = super()
        if not (line := self._line()):
            return parent.message_post(**kwargs)
        env = self.sudo(False).env
        if not is_director_session(env):
            # noinspection PyProtectedMember
            raise AccessError(env._("Only the Director, signed in, can write to a session."))  # pyright: ignore[reportUnknownMemberType]
        if kwargs.get("attachment_ids") or kwargs.get("attachments"):
            # noinspection PyProtectedMember
            raise UserError(env._("A file can't reach the session. Send it as words."))  # pyright: ignore[reportUnknownMemberType]
        text = words_typed_in(kwargs.get("body"))
        if not text.strip() or len(text) > LONGEST_REPLY:
            # noinspection PyProtectedMember
            raise UserError(env._("Write between 1 and %s characters.", LONGEST_REPLY))  # pyright: ignore[reportUnknownMemberType]
        refuse_secrets(env, text)
        message = cast(models.BaseModel, parent.message_post(**kwargs))
        # noinspection PyProtectedMember
        line._tell()  # pyright: ignore[reportPrivateUsage]
        return message

    def _check_can_update_message_content(self, message: models.BaseModel) -> None:
        if self._line():
            # noinspection PyProtectedMember
            raise UserError(self.env._("Messages to a session are kept as written. Send a new message instead."))  # pyright: ignore[reportUnknownMemberType]
        parent: Any = super()
        parent._check_can_update_message_content(message)

    # Odoo marks a chat as read for whoever posts, so neither of the two posts these lines.
    def _post_from_session(self, author: models.BaseModel, body: Markup) -> None:
        parent: Any = super(SessionChat, self.with_user(api.SUPERUSER_ID))
        parent.message_post(
            body=body,
            author_id=author["partner_id"].id,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
        )
