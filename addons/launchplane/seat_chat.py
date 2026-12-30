import re
from collections.abc import Callable
from datetime import UTC
from hashlib import sha256
from typing import Any, NamedTuple, Self, cast

from lxml import html
from markupsafe import Markup
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from launchplane.secret_scan import transcript_matches

from .brief import choices_of, tidy
from .decisions import Decision, Question, Turn, is_director_session, refuse_secrets
from .people import production_id
from .requests import records
from .seat_answers import answers_if_nothing_else

LEFT_OUT = "[Not copied: this message looked like it had a secret in it.]"


def words_typed_in(body: object) -> str:
    if not isinstance(body, Markup):
        return body if isinstance(body, str) else ""
    page: Any = html.fragment_fromstring(str(body), create_parent="div")
    for line_break in page.iter("br"):
        line_break.tail = "\n" + (line_break.tail or "")
    return str(page.text_content()).replace("\N{NO-BREAK SPACE}", " ")


class Entry(NamedTuple):
    entry: str
    speaker: str
    text: str
    said_at: str


class ChatTurn(models.Model):
    _inherit = "launchplane.turn"

    chat_id = fields.Many2one("discuss.channel", ondelete="restrict", index="btree_not_null")
    chat_message_id = fields.Many2one("mail.message", ondelete="restrict")
    pressed_id = fields.Many2one("launchplane.decision", ondelete="restrict")


class ChatQuestion(models.Model):
    _inherit = "launchplane.question"

    chat_id = fields.Many2one("discuss.channel", ondelete="restrict", index="btree_not_null")
    chat_message_id = fields.Many2one("mail.message", "Asked in", ondelete="restrict")

    def _show_change_in_chat(self) -> None:
        for chat in self.sudo()["chat_id"]:
            chat._bus_send("launchplane.questions", {"chat": chat.id})

    def _log(self, line: str) -> int:
        parent: Any = super()
        message = int(parent._log(line))
        self._show_change_in_chat()
        return message

    # noinspection PyMethodOverriding
    def message_post(self, **kwargs: object) -> models.BaseModel:
        parent: Any = super()
        message = cast(models.BaseModel, parent.message_post(**kwargs))
        self._show_change_in_chat()
        return message

    def action_choose(self, choice: object) -> bool:
        parent: Any = super()
        changing = bool(self["current_id"])
        parent.action_choose(choice)
        self._tell_session(f"{self['answer']} (changed)" if changing else str(self["answer"]))
        return True

    def action_confirm_reading(self) -> bool:
        parent: Any = super()
        parent.action_confirm_reading()
        self._tell_session(f"That's right: {self['answer']}")
        return True

    def action_not_quite(self) -> bool:
        parent: Any = super()
        parent.action_not_quite()
        self._tell_session("Not quite.", decided=False)
        return True

    def _tell_session(self, pressed: str, *, decided: bool = True) -> None:
        if chat := self.sudo()["chat_id"]:
            chat._say_what_was_pressed(self, pressed, self["current_id"] if decided else self["current_id"].browse())


class SeatChat(models.Model):
    _name = "discuss.channel"
    _inherit = "discuss.channel"

    seat_id = fields.Many2one("res.users", ondelete="restrict", index="btree_not_null")

    @api.model
    def _of_seat(self, seat: models.BaseModel) -> Self:
        if chat := self.sudo().search([("seat_id", "=", seat.id)], limit=1):
            return chat
        director: Any = self.with_user(self._director()).sudo()
        chat = cast(Self, director._get_or_create_chat([seat["partner_id"].id]).with_env(self.sudo().env))
        chat["seat_id"] = seat
        return chat

    def _director(self) -> models.BaseModel:
        return self.env["res.users"].sudo().browse(production_id(self.env, "admin"))

    def _make_overlapping_calls_retry(self) -> None:
        cursor: Any = self.env.cr
        cursor.execute("UPDATE discuss_channel SET write_date = write_date WHERE id = %s", (self.ids[0],))
        cursor.execute("UPDATE launchplane_question SET write_date = write_date WHERE chat_id = %s", (self.ids[0],))

    def message_post(self, **kwargs: object) -> models.BaseModel:
        parent: Any = super()
        if not self.sudo()["seat_id"]:
            return parent.message_post(**kwargs)
        self.ensure_one()
        env = self.sudo(False).env
        if not is_director_session(env):
            # noinspection PyProtectedMember
            raise AccessError(env._("Only the Director, signed in, can write to a session."))  # pyright: ignore[reportUnknownMemberType]
        if kwargs.get("attachment_ids") or kwargs.get("attachments"):
            # noinspection PyProtectedMember
            raise UserError(env._("A file can't reach the session. Send it as words."))  # pyright: ignore[reportUnknownMemberType]
        text = words_typed_in(kwargs.get("body"))
        if not text.strip():
            # noinspection PyProtectedMember
            raise UserError(env._("Write something first."))  # pyright: ignore[reportUnknownMemberType]
        refuse_secrets(env, text)
        self._make_overlapping_calls_retry()
        message: Any = parent.message_post(**kwargs)
        said = message.date.replace(tzinfo=UTC).isoformat()
        turn = self._keep(message, "launchplane", f"chat-{self.ids[0]}", Entry(str(message.id), "director", text, said))
        self._settle(turn, message.parent_id)
        return message

    def _check_can_update_message_content(self, message: models.BaseModel) -> None:
        if self.sudo()["seat_id"]:
            # noinspection PyProtectedMember
            raise UserError(self.env._("Messages to a session are kept as written. Send a new message instead."))  # pyright: ignore[reportUnknownMemberType]
        parent: Any = super()
        parent._check_can_update_message_content(message)

    def _keep(
        self, message: models.BaseModel, harness: str, session: str, entry: Entry, pressed: models.BaseModel | None = None
    ) -> Turn:
        author = self._director() if entry.speaker == "director" else self.sudo()["seat_id"]
        values: dict[str, Any] = {
            "harness": harness,
            "session": session,
            "entry": entry.entry,
            "text": entry.text,
            "text_sha256": sha256(entry.text.encode()).hexdigest(),
            "said_at": entry.said_at,
            "author_id": author.id,
            "chat_id": self.id,
            "chat_message_id": message.id,
            "pressed_id": pressed.id if pressed else False,
        }
        return records(self.env, Turn).sudo().create([values])

    def _copy_from_terminal(self, session: str, entries: list[Entry]) -> str | None:
        self._make_overlapping_calls_retry()
        turns = records(self.env, Turn).sudo()
        held = fields.Domain([("harness", "=", "claude_code"), ("session", "=", session), ("chat_id", "=", self.id)])
        for entry in entries:
            if not turns.search_count(held & fields.Domain("entry", "=", entry.entry), limit=1):
                self._copy_one(session, entry)
        last = turns.search(held, order="id desc", limit=1)
        return str(last.entry) if last else None

    def _copy_one(self, session: str, entry: Entry) -> None:
        if transcript_matches(entry.text, ""):
            entry = entry._replace(text=LEFT_OUT)
        by_director = entry.speaker == "director"
        author = self._director() if by_director else self["seat_id"]
        nothing_waits = not self._waiting()
        message = self._post_for(author, entry.text)
        turn = self._keep(message, "claude_code", session, entry)
        if not by_director:
            shown = self._questions(("chat_message_id", "=", False)).filtered(
                lambda row: row["subject"] in entry.text and bool(re.search(rf"\bQ{row.ids[0]}\b", entry.text))
            )
            shown.write({"chat_message_id": message.id})
            cast(Any, shown)._show_change_in_chat()
            return
        self._settle(turn, message.browse())
        if nothing_waits:
            self._reached(message)

    # Odoo marks a chat as read for whoever posts, so neither of them posts these lines.
    def _post_for(self, author: models.BaseModel, text: str) -> models.BaseModel:
        parent: Any = super(SeatChat, self.with_user(api.SUPERUSER_ID))
        director: Any = self._member(self._director())
        nothing_unread = director.seen_message_id.id == self.sudo()["message_ids"][:1].id
        message = parent.message_post(
            body=Markup('<span style="white-space: pre-wrap">%s</span>') % text,
            author_id=author["partner_id"].id,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
        )
        if nothing_unread and author == self._director():
            director._mark_as_read(message.id)
        return message

    def _say_what_was_pressed(self, question: models.BaseModel, pressed: str, decision: models.BaseModel) -> None:
        text = f"Q{question.ids[0]}: {pressed}"
        message = self._post_for(self._director(), text)
        said = message["date"].replace(tzinfo=UTC).isoformat()
        entry = Entry(str(message.id), "director", text, said)
        turn = self._keep(message, "launchplane", f"chat-{self.ids[0]}", entry, decision)
        if decision and not decision.sudo()["turn_id"]:
            decision.sudo().write({"turn_id": turn.id})

    def _store_channel_fields(self, res: Any) -> None:  # noqa: ANN401
        parent: Any = super()
        parent._store_channel_fields(res)
        is_seat_chat: Callable[[models.BaseModel], bool] = lambda chat: bool(chat.sudo()["seat_id"])  # noqa: E731
        res.attr("is_seat_chat", is_seat_chat)

    def _questions(self, *more: tuple[str, str, object]) -> Question:
        return records(self.env, Question).sudo().search([("chat_id", "=", self.id), *more], order="id")

    def _open_questions(self) -> Question:
        return self._questions().filtered(lambda row: not row["current_id"] and not row["withdrawn"])

    def _settle(self, turn: Turn, replied_to: models.BaseModel) -> None:
        # Replacing an older decision needs the buttons beside it, which say so.
        asked = self._open_questions().filtered(lambda row: bool(row["chat_message_id"]) and not row["older_id"])
        only_one_there = False
        if replied_to:
            asked = asked.filtered(lambda row: row["chat_message_id"] == replied_to)
            only_one_there = len(self._questions(("chat_message_id", "=", replied_to.id))) == 1
        labels = {row.ids[0]: [choice.label for choice in choices_of(row["choices"])] for row in self._open_questions()}
        text = str(turn.text)
        answers = answers_if_nothing_else(text, labels, self._questions().ids)
        # Beside a seat's reading, a bare "yes" could mean the reading or the choice called Yes.
        if not answers and only_one_there and asked and not asked["reading_id"]:
            answers = answers_if_nothing_else(f"{asked.ids[0]} {text}", labels)
        settled = asked.filtered(lambda row: row.ids[0] in answers)
        if len(settled) != len(answers) or len(settled["chat_message_id"]) != 1:
            return
        env = self.env(user=production_id(self.env, "admin"), su=False)
        for question in settled:
            reading = answers[question.ids[0]]
            # noinspection PyProtectedMember
            decision = records(env, Decision)._decide(question.with_env(env), reading)  # pyright: ignore[reportPrivateUsage]
            decision.sudo().write({"turn_id": turn.id})

    def _ask_once(self, values: dict[str, Any]) -> Question:
        self._make_overlapping_calls_retry()
        kept = tidy(values)
        wanted = (kept.get("subject"), kept.get("choices"), kept.get("step") or False, kept.get("product_id") or False)
        already = self._open_questions().filtered(
            lambda row: (row["subject"], row["choices"], row["step"] or False, row["product_id"].id or False) == wanted
        )
        if already:
            return already[0]
        question = records(self.env(su=False), Question).create([values]).sudo()
        question.write({"chat_id": self.id})
        return question

    def _take(self, number: int, choice: str, message: int) -> None:
        self._make_overlapping_calls_retry()
        question = self._open_questions().filtered(lambda row: row.ids[0] == number)
        if not question:
            # noinspection PyProtectedMember
            raise UserError(self.env._("That is not an open question of this session."))  # pyright: ignore[reportUnknownMemberType]
        if question["older_id"]:
            # noinspection PyProtectedMember
            raise UserError(self.env._("That question is about an older decision. Ask the Director to answer it."))  # pyright: ignore[reportUnknownMemberType]
        labels = [row.label for row in choices_of(question["choices"])]
        if choice not in labels:
            # noinspection PyProtectedMember
            raise UserError(self.env._("Name one of its choices: %s.", ", ".join(labels)))  # pyright: ignore[reportUnknownMemberType]
        # He posts only what he sends himself; copied lines and pressed buttons are posted for him.
        sent: list[Any] = [("chat_message_id", "=", message), ("chat_message_id.create_uid", "=", self._director().id)]
        turn = records(self.env, Turn).sudo().search([("chat_id", "=", self.id), *sent])
        if not turn:
            # noinspection PyProtectedMember
            raise UserError(self.env._("That is not a message the Director wrote in this chat."))  # pyright: ignore[reportUnknownMemberType]
        shown = question["reading_id"].sudo()
        if (shown["turn_id"], shown["reading"]) == (turn, choice):
            return
        if message < max(question["message_ids"].ids, default=0):
            # noinspection PyProtectedMember
            raise UserError(self.env._("That question changed after this message. Ask what was meant."))  # pyright: ignore[reportUnknownMemberType]
        reading = {"question_id": number, "reading": choice, "turn_id": turn.id}
        records(self.env(su=False), Decision).create([reading])

    def _waiting(self) -> Turn:
        written: list[Any] = [("harness", "=", "launchplane"), ("chat_id", "=", self.id)]
        if seen := self._member(self.sudo()["seat_id"])["seen_message_id"].id:
            written.append(("chat_message_id", ">", seen))
        return records(self.env, Turn).sudo().search(written, order="id")

    def _member(self, user: models.BaseModel) -> models.BaseModel:
        members = cast(models.BaseModel, self.sudo()["channel_member_ids"])
        return members.filtered(lambda member: member["partner_id"] == user["partner_id"])

    def _reached(self, message: models.BaseModel) -> None:
        member: Any = self._member(self.sudo()["seat_id"])
        member._set_last_seen_message(message)

    def _what_waits(self) -> dict[str, object]:
        return {
            "messages": [
                {
                    "id": turn["chat_message_id"].id,
                    "text": turn.text,
                    "sha256": turn.text_sha256,
                    "said_at": turn.said_at,
                    "settled": self._settled_by(turn),
                }
                for turn in self._waiting()
            ],
            "open": {f"Q{row.ids[0]}": row["subject"] for row in self._open_questions()},
        }

    def _settled_by(self, turn: Turn) -> dict[str, str]:
        decisions = records(self.env, Decision).sudo()
        decided = decisions.search([("turn_id", "=", turn.id), ("state", "=", "decided")]) | decisions.browse(turn["pressed_id"].ids)
        return {f"Q{row['question_id'].id}": str(row.reading) for row in decided}
