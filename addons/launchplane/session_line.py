from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Self, cast
from uuid import uuid4

from lxml import html
from markupsafe import Markup
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from pydantic import BaseModel, ConfigDict, Field

from launchplane.instance import is_test_copy
from launchplane.secret_scan import SecretScanUnavailable, transcript_matches

from .brief import choices_of
from .decisions import Decision, Question, Turn, is_director_session, refuse_secrets
from .people import production_id, seat_scope
from .requests import records
from .seat_answers import answers_if_nothing_else

AWAY_AFTER = timedelta(minutes=2)
LONGEST_REPLY = 16_000


NOTHING = Markup("")
LEFT_OUT = "[Not copied: this looked like it had a secret in it.]"
UNCHECKED = "[Not copied: this couldn't be checked for secrets. It is in the terminal.]"
COMMAND = "message-"
QUOTED = 60
NAME = r"^[A-Za-z0-9_.:-]{1,128}$"
FROM_ANOTHER_SESSION = "<cross-session-message"
TRANSCRIPT = {"user_message", "turn_complete", "notice", "error"}


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


class Event(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    type: str
    session_id: str = Field(pattern=NAME)
    session_epoch: str = Field(pattern=NAME)
    session_kind: str = "spawned"
    message: str | None = None
    assistant_message: str | None = None
    command_id: str | None = None
    reason: str | None = None
    delivery_unconfirmed: bool = False
    capabilities: list[str] = []


def words_typed_in(body: object) -> str:
    if not isinstance(body, Markup):
        return body if isinstance(body, str) else ""
    page: Any = html.fragment_fromstring(str(body), create_parent="div")
    for ends_a_line in page.iter("br", "p", "div", "li"):
        ends_a_line.tail = "\n" + (ends_a_line.tail or "")
    return str(page.text_content()).replace("\N{NO-BREAK SPACE}", " ").removesuffix("\n")


# A session without a label may be an agent's, so it counts as one.
def was_started_by_an_agent(hello: Event) -> bool:
    return hello.session_kind != "director"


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
    scope = fields.Char(required=True, help="The kind of key that opens it, so a copy of Launchplane starts switched off.")
    session = fields.Char()
    epoch = fields.Char()
    connection = fields.Char()
    heard_at = fields.Datetime()
    takes_messages = fields.Boolean()
    is_an_agents_trial = fields.Boolean()

    _one_for_each_seat = models.UniqueIndex("(seat_id, scope)")

    @api.model
    def _of_seat(self, seat: int) -> Self:
        return self.sudo().search([("seat_id", "=", seat), ("scope", "=", seat_scope())])

    @api.model
    def _open_for(self, seat: models.BaseModel) -> Self:
        if line := self._of_seat(seat.ids[0]):
            return line
        director: Any = self.env["discuss.channel"].with_user(self._director()).sudo()
        # noinspection PyProtectedMember
        chat = director._get_or_create_chat([seat["partner_id"].id])
        return self.sudo().create([{"seat_id": seat.id, "chat_id": chat.id, "scope": seat_scope()}])

    def _director(self) -> models.BaseModel:
        return self.env["res.users"].sudo().browse(production_id(self.env, "admin"))

    # Odoo's own lock gives up at once, and would refuse the second of two messages sent together.
    def _wait_for_a_turn(self) -> None:
        cursor: Any = self.env.cr
        cursor.execute("SELECT id FROM launchplane_session_line WHERE id = %s FOR UPDATE", (self.ids[0],))

    def _is_held_by_another(self, session: str) -> bool:
        heard = self.heard_at
        lately = isinstance(heard, datetime) and heard > now() - AWAY_AFTER
        return bool(self.session) and self.session != session and lately

    def _begin(self, hello: Event, connection: str) -> bool:
        self._wait_for_a_turn()
        by_an_agent = was_started_by_an_agent(hello)
        if self._is_held_by_another(hello.session_id) or (by_an_agent and not is_test_copy()):
            return False
        self.write(
            {
                "session": hello.session_id,
                "epoch": hello.session_epoch,
                "connection": connection,
                "heard_at": now(),
                "takes_messages": "reply" in hello.capabilities,
                "is_an_agents_trial": by_an_agent,
            }
        )
        return True

    # What an earlier connection of the same session still sends is copied, since the client won't send it again.
    # Only the connection that holds the line now can confirm a message, keep the line or end it.
    def _hear(self, event: Event, connection: str) -> None:
        if (self.session, self.epoch) != (event.session_id, event.session_epoch):
            return
        if event.type in TRANSCRIPT:
            self._copy(event)
        if self.connection != connection:
            return
        self.write(
            {"heard_at": now()} | ({"session": False, "epoch": False, "connection": False} if event.type == "session_end" else {})
        )

    def _copy(self, event: Event) -> None:
        if event.type == "user_message":
            self._copy_what_was_typed(event)
        elif text := event.assistant_message if event.type == "turn_complete" else event.message:
            self._show(without_secrets(text))

    # The client reports a message from another session as typed too.
    def _copy_what_was_typed(self, event: Event) -> None:
        text = event.message or ""
        if not text.strip() or text.lstrip().startswith(FROM_ANOTHER_SESSION):
            return
        # noinspection PyProtectedMember
        body = Markup('<div class="small text-muted">%s</div>') % self.env._("Typed in the terminal:")  # pyright: ignore[reportUnknownMemberType]
        settled = self._settle_what_was_typed(text)
        self._show(without_secrets(text), before=body, after=Markup("").join(map(self._settled_line, settled)), is_new=False)

    def _settle_what_was_typed(self, text: str) -> Question:
        questions = records(self.env, Question).sudo().search([("create_uid", "=", self["seat_id"].id)])
        waiting = questions.filtered(lambda row: not row["current_id"] and not row["withdrawn"])
        labels = {row.ids[0]: [choice.label for choice in choices_of(row["choices"])] for row in waiting}
        answers = answers_if_nothing_else(text, labels, questions.ids)
        answered = waiting.filtered(lambda row: row.ids[0] in answers)
        # Replacing an older decision needs the buttons that say so.
        if self["is_an_agents_trial"] or not answers or any(row["older_id"] for row in answered):
            return questions.browse()
        words = {"harness": "claude_code", "session": self.session, "entry": uuid4().hex, "text": text}
        said = {"text_sha256": sha256(text.encode()).hexdigest(), "said_at": datetime.now(UTC).isoformat()}
        turn = records(self.env, Turn).sudo().create([words | said | {"author_id": self._director().id}])
        as_the_director = self.env(user=self._director().ids[0], su=False)
        for question in answered.with_env(as_the_director):
            # noinspection PyProtectedMember
            question._make_a_withdrawal_retry()  # pyright: ignore[reportPrivateUsage]
            # noinspection PyProtectedMember
            records(as_the_director, Decision)._decide(question, answers[question.ids[0]], typed=turn)  # pyright: ignore[reportPrivateUsage]
        return answered

    def _settled_line(self, question: models.BaseModel) -> Markup:
        path = self.env.ref("launchplane.action_needs_you").sudo()["path"]
        settled = f"Settled in the terminal: Q{question.ids[0]}, {question['answer']}."
        return Markup('<div>%s <a href="/odoo/%s/%s" target="_blank">Change answer</a></div>') % (settled, path, question.ids[0])

    def _show(self, text: str, *, before: Markup = NOTHING, after: Markup = NOTHING, is_new: bool = True) -> None:
        body = before + Markup('<span style="white-space: pre-wrap">%s</span>') % text + after
        # noinspection PyProtectedMember
        self["chat_id"]._post_from_session(self["seat_id"], body, is_new=is_new)

    def _next_message(self, connection: str) -> dict[str, object] | None:
        if self.connection != connection or not self.session or not self.takes_messages:
            return None
        waiting = self._first_waiting()
        if not waiting:
            return None
        return {
            "type": "command",
            "kind": "reply",
            "command_id": f"{COMMAND}{waiting.id}",
            "session_id": self.session,
            "session_epoch": self.epoch,
            "text": waiting.text,
            "issued_by": "Launchplane",
        }

    def _first_waiting(self) -> SessionMessage:
        return records(self.env, SessionMessage).sudo().search([("line_id", "=", self.id)], order="id", limit=1)

    def _settle(self, event: Event, connection: str) -> None:
        self._wait_for_a_turn()
        waiting = self._first_waiting()
        given = (self.connection, self.session, self.epoch, f"{COMMAND}{waiting.id}")
        if given != (connection, event.session_id, event.session_epoch, event.command_id):
            return
        if event.type == "command_ack":
            waiting.show_as_reached()
        else:
            self._say_it_did_not_arrive(str(waiting.text), event)
        waiting.unlink()

    def _say_it_did_not_arrive(self, text: str, event: Event) -> None:
        start = text if len(text) <= QUOTED else f"{text[:QUOTED]}…"
        note = f"“{start}” didn't reach the session: {event.reason}"
        if event.delivery_unconfirmed:
            note = f"“{start}” may not have reached the session. Look there before you send it again."
        self._show(note)

    def _tell(self) -> None:
        bus: Any = self.env["bus.bus"].sudo()
        # noinspection PyProtectedMember
        bus._sendone((self, "waiting"), "launchplane.session.line", {})


class SessionMessage(models.Model):
    _name = "launchplane.session.message"
    _description = "A message that waits for a Seat's session"

    line_id = fields.Many2one("launchplane.session.line", required=True, ondelete="cascade", index=True)
    message_id = fields.Many2one("mail.message", required=True, ondelete="cascade")
    text = fields.Text(required=True)

    @api.private
    def show_as_reached(self) -> None:
        line = self["line_id"]
        members = cast(models.BaseModel, line["chat_id"]["channel_member_ids"])
        seat: Any = members.filtered(lambda member: member["partner_id"] == line["seat_id"]["partner_id"])
        # noinspection PyProtectedMember
        seat._set_last_seen_message(self["message_id"])


class SessionChat(models.Model):
    _name = "discuss.channel"
    _inherit = "discuss.channel"

    def _line(self) -> SessionLine:
        return records(self.env, SessionLine).sudo().search([("chat_id", "in", self.ids), ("scope", "=", seat_scope())])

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
        refuse_secrets(env, text, str(kwargs.get("body")))
        # noinspection PyProtectedMember
        line._wait_for_a_turn()  # pyright: ignore[reportPrivateUsage]
        message = cast(models.BaseModel, parent.message_post(**kwargs))
        records(env, SessionMessage).sudo().create([{"line_id": line.id, "message_id": message.id, "text": text}])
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
    def _post_from_session(self, seat: models.BaseModel, body: Markup, *, is_new: bool) -> None:
        parent: Any = super(SessionChat, self.with_user(api.SUPERUSER_ID))
        # noinspection PyProtectedMember
        director = [("channel_id", "=", self.id), ("partner_id", "=", self._line()._director()["partner_id"].id)]  # pyright: ignore[reportPrivateUsage]
        reader: Any = self.env["discuss.channel.member"].sudo().search(cast(Any, director))
        has_read_all = reader["seen_message_id"].id == self.sudo()["message_ids"][:1].id
        message = parent.message_post(
            body=body, author_id=seat["partner_id"].id, message_type="comment", subtype_xmlid="mail.mt_comment"
        )
        if has_read_all and not is_new:
            reader._mark_as_read(message.id)
