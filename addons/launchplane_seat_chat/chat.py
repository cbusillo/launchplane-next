from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, NamedTuple, Self, cast

from lxml import html
from markupsafe import Markup
from odoo import api, fields, models
from odoo.addons.launchplane.brief import choices_of, tidy
from odoo.addons.launchplane.decisions import Decision, Question, Turn, is_director_session, refuse_secrets
from odoo.addons.launchplane.people import production_id
from odoo.addons.launchplane.requests import records
from odoo.exceptions import AccessError, UserError

from launchplane.secret_scan import transcript_matches

from .answers import plain_answers

LEFT_OUT = "[Not copied: this message looked like it had a secret in it.]"


def as_typed(body: object) -> str:
    """The exact words behind what the chat page sent, which marks line breaks, links and repeated spaces."""
    if not isinstance(body, Markup):
        return body if isinstance(body, str) else ""
    page = html.fragment_fromstring(str(body), create_parent="div")
    for line_break in page.iter("br"):
        line_break.tail = "\n" + (line_break.tail or "")
    return page.text_content().replace("\N{NO-BREAK SPACE}", " ")


class Entry(NamedTuple):
    entry: str
    speaker: str
    text: str
    said_at: str
    questions: list[int]


class ChatTurn(models.Model):
    _inherit = "launchplane.turn"

    chat_id = fields.Many2one("discuss.channel", ondelete="restrict", index="btree_not_null")
    chat_message_id = fields.Many2one("mail.message", ondelete="restrict")


class ChatQuestion(models.Model):
    _inherit = "launchplane.question"

    chat_id = fields.Many2one("discuss.channel", ondelete="restrict", index="btree_not_null")
    chat_number = fields.Integer()
    chat_message_id = fields.Many2one("mail.message", "Asked in", ondelete="restrict")

    _chat_number = models.UniqueIndex("(chat_id, chat_number) WHERE chat_id IS NOT NULL")


class SeatChat(models.Model):
    _inherit = "discuss.channel"

    seat_id = fields.Many2one("res.users", ondelete="restrict", index="btree_not_null")

    @api.model
    def _seat_chat(self, seat: models.BaseModel) -> Self:
        chat = self.sudo().search([("seat_id", "=", seat.id)], limit=1)
        if not chat:
            director = self.env["res.users"].sudo().browse(production_id(self.env, "admin"))
            chat = self.with_user(director)._get_or_create_chat([seat["partner_id"].id]).sudo()
            chat["seat_id"] = seat
        return chat

    def _lock(self) -> None:
        # Writing the row, not only locking it, makes a call that started earlier retry and see what this one added.
        self.env.cr.execute("UPDATE discuss_channel SET write_date = write_date WHERE id = %s", (self.id,))

    def message_post(self, **kwargs: object) -> models.BaseModel:
        if not self.sudo()["seat_id"]:
            return super().message_post(**kwargs)
        self.ensure_one()
        chris = self.sudo(False).env
        if not is_director_session(chris):
            raise AccessError(chris._("Only the Director, signed in, can write to a session."))
        if kwargs.get("attachment_ids") or kwargs.get("attachments"):
            raise UserError(chris._("A file can't reach the session. Send it as words."))
        text = as_typed(kwargs.get("body"))
        if not text.strip():
            raise UserError(chris._("Write something first."))
        refuse_secrets(chris, text)
        self._lock()
        message = super().message_post(**kwargs)
        said = message["date"].replace(tzinfo=UTC).isoformat()
        turn = self._keep(message, "launchplane", f"chat-{self.id}", Entry(str(message.id), "chris", text, said, []))
        self._settle(turn, message["parent_id"])
        return message

    def _check_can_update_message_content(self, message: models.BaseModel) -> None:
        if self.sudo()["seat_id"]:
            raise UserError(self.env._("Messages to a session are kept as written. Send a new message instead."))
        super()._check_can_update_message_content(message)

    def _keep(self, message: models.BaseModel, harness: str, session: str, entry: Entry) -> Turn:
        return (
            records(self.env, Turn)
            .sudo()
            .create(
                [
                    {
                        "harness": harness,
                        "session": session,
                        "entry": entry.entry,
                        "text": entry.text,
                        "text_sha256": sha256(entry.text.encode()).hexdigest(),
                        "said_at": entry.said_at,
                        "author_id": production_id(self.env, "admin") if entry.speaker == "chris" else self.sudo()["seat_id"].id,
                        "chat_id": self.id,
                        "chat_message_id": message.id,
                    }
                ]
            )
        )

    def _copy(self, session: str, entries: list[Entry]) -> str | None:
        """Copy what was said in the terminal, once each and in order. Returns the last entry held."""
        self._lock()
        turns = records(self.env, Turn).sudo()
        held = fields.Domain([("harness", "=", "claude_code"), ("session", "=", session), ("chat_id", "=", self.id)])
        for entry in entries:
            if not turns.search_count(held & fields.Domain("entry", "=", entry.entry), limit=1):
                self._copy_one(session, entry)
        return cast(str | None, turns.search(held, order="id desc", limit=1).entry or None)

    def _copy_one(self, session: str, entry: Entry) -> None:
        if transcript_matches(entry.text, ""):
            entry = entry._replace(text=LEFT_OUT)
        by_chris = entry.speaker == "chris"
        chris = self.env["res.users"].sudo().browse(production_id(self.env, "admin"))
        author = chris if by_chris else self["seat_id"]
        waiting = self._waiting()
        # Posting as nobody's own session leaves what Chris has and has not read alone.
        message = super(SeatChat, self.sudo()).message_post(
            body=Markup('<span style="white-space: pre-wrap">%s</span>') % entry.text,
            author_id=author["partner_id"].id,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
        )
        turn = self._keep(message, "claude_code", session, entry)
        if entry.questions:
            self._questions([("chat_number", "in", entry.questions), ("chat_message_id", "=", False)]).write(
                {"chat_message_id": message.id}
            )
        if by_chris:
            self._settle(turn, message.browse())
            if not waiting:
                self._reached(message)

    def _questions(self, more: list[Any]) -> Question:
        return records(self.env, Question).sudo().search([("chat_id", "=", self.id), *more], order="chat_number")

    def _open(self) -> Question:
        return self._questions([]).filtered(lambda row: not row["current_id"] and not row["withdrawn"])

    def _settle(self, turn: Turn, replied_to: models.BaseModel) -> None:
        # A withdrawal or an answer on the question's own page that started earlier is retried and sees this one.
        self.env.cr.execute("UPDATE launchplane_question SET write_date = write_date WHERE chat_id = %s", (self.id,))
        asked = self._open().filtered("chat_message_id")
        alone = False
        if replied_to:
            asked = asked.filtered(lambda row: row["chat_message_id"] == replied_to)
            alone = len(self._questions([("chat_message_id", "=", replied_to.id)])) == 1
        labels = {row["chat_number"]: [choice.label for choice in choices_of(row["choices"])] for row in asked}
        text = str(turn.text)
        answers = plain_answers(text, labels)
        if not answers and alone and asked:
            answers = plain_answers(f"{asked['chat_number']} {text}", labels)
        settled = asked.filtered(lambda row: row["chat_number"] in answers)
        # An answer belongs to one message; anything wider is for the session to ask about.
        if len(settled["chat_message_id"]) != 1:
            return
        chris = self.env(user=production_id(self.env, "admin"), su=False)
        for question in settled:
            decision = records(chris, Decision)._decide(question.with_env(chris), answers[question["chat_number"]])
            decision.sudo().write({"turn_id": turn.id})

    def _ask(self, values: dict[str, Any]) -> Question:
        """File a question, or return the same one when an earlier try's answer was lost."""
        self._lock()
        kept = tidy(values)
        asked = (kept.get("subject"), kept.get("choices"), kept.get("step") or False, kept.get("product_id") or False)
        if same := self._open().filtered(
            lambda row: (row["subject"], row["choices"], row["step"] or False, row["product_id"].id or False) == asked
        ):
            return same[0]
        last = self._questions([])[-1:]["chat_number"] or 0
        question = records(self.env(su=False), Question).create([values]).sudo()
        question.write({"chat_id": self.id, "chat_number": last + 1})
        return question

    def _waiting(self) -> Turn:
        written = [("harness", "=", "launchplane"), ("chat_id", "=", self.id)]
        if seen := self._seat_member()["seen_message_id"].id:
            written.append(("chat_message_id", ">", seen))
        return records(self.env, Turn).sudo().search(written, order="id")

    def _seat_member(self) -> models.BaseModel:
        chat = self.sudo()
        return chat["channel_member_ids"].filtered(lambda member: member["partner_id"] == chat["seat_id"]["partner_id"])

    def _reached(self, message: models.BaseModel) -> None:
        self._seat_member()._set_last_seen_message(message)

    def _tell(self) -> dict[str, object]:
        decisions = records(self.env, Decision).sudo()
        return {
            "messages": [
                {
                    "id": turn["chat_message_id"].id,
                    "text": turn.text,
                    "sha256": turn.text_sha256,
                    "said_at": datetime.fromisoformat(str(turn.said_at)).isoformat(),
                    "settled": {
                        str(row["question_id"]["chat_number"]): row.reading
                        for row in decisions.search([("turn_id", "=", turn.id), ("state", "=", "decided")])
                    },
                }
                for turn in self._waiting()
            ],
            "open": {str(row["chat_number"]): row["subject"] for row in self._open()},
        }
