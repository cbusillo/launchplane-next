import logging
import re
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Self, cast
from uuid import uuid4

from lxml import html
from markupsafe import Markup
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from psycopg2 import OperationalError
from pydantic import BaseModel, ConfigDict, Field

from launchplane.instance import is_test_copy
from launchplane.secret_scan import SecretScanUnavailable, transcript_matches

from .assistant_waits import AssistantWait, refresh_homes
from .brief import choices_of
from .decisions import Decision, Question, Turn, is_director_session, refuse_secrets
from .people import production_id, seat_scope
from .requests import records
from .seat_answers import Answer, answers_in, numbers_answered_in, only_label_in, questions_put_in
from .seat_files import LARGEST, ONLY_PICTURES, is_a_picture
from .session_markdown import formatted
from .slow_work import SlowWork

_logger = logging.getLogger(__name__)
AWAY_AFTER = timedelta(minutes=2)
LONGEST_REPLY = 16_000
# A session gets only words. The seat fetches the picture itself, with its own key.
PICTURE = "[A picture in Launchplane's chat: chat-{0}. To see it: picture.py chat-{0}, or GET /seat-files/chat-{0} with your key]"
# A seat may write a question's number down right after it filed it, within the same second.
NAMED_BEFORE = timedelta(seconds=1)


NOTHING = Markup("")
# More stands under the Director's name than he wrote, such as Launchplane's wording of a press. Only these are his words.
TYPED = Markup('<span class="lp_typed" style="white-space: pre-wrap">%s</span>')
FINISHED = '<div class="lp_formatted'
WRITTEN = Markup('<div class="lp_written">%s</div>')
LEFT_OUT = "[Not copied: this looked like it had a secret in it.]"
UNCHECKED = "[Not copied: this couldn't be checked for secrets. It is in the terminal.]"
COMMAND = "message-"
QUOTED = 60
NAME = r"^[A-Za-z0-9_.:-]{1,128}$"
FROM_ANOTHER_SESSION = "<cross-session-message"
NOT_COUNTED = {
    "short": "a number this short needs its Q.",
    "unknown": "Launchplane has no question with that number.",
    "twice": "the line answers it twice.",
    "unclear": "the line has other words too, so none of it counts.",
}
RECEIPTS = "event_receipts"
PICTURES = "pictures"
WORDED_FIELDS = {"question_id", "reading", "words", "replaces"}
ANSWERS = {"command_ack", "command_reject"}
# A title is often taken from the first thing that was typed, so it is checked for secrets like a line.
TRANSCRIPT = {
    "user_message",
    "in_between",
    "turn_complete",
    "notice",
    "error",
    "title_changed",
    "picture",
    "approval_request",
    "request_user_input",
}


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


class Event(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    type: str
    session_id: str = Field(pattern=NAME)
    session_epoch: str = Field(pattern=NAME)
    session_kind: str = "spawned"
    cwd: str = ""
    branch: str | None = None
    title: str | None = None
    message: str | None = None
    typed_by: str | None = None
    assistant_message: str | None = None
    # The client has proof from Claude Code's record that no person started or joined this turn.
    is_by_nobody: bool = False
    # Whether the session works on something now. Without it, a status says nothing about that.
    works: bool | None = None
    at: float | None = Field(default=None, gt=0, lt=2**33)
    command_id: str | None = None
    approval_id: str | None = Field(default=None, pattern=NAME)
    approval_kind: str | None = None
    call_id: str | None = None
    command_text: str | None = None
    content_text: str | None = None
    reason: str | None = None
    picture: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    file_name: str | None = None
    delivery_unconfirmed: bool = False
    capabilities: list[str] = []
    client_features: list[str] = []
    event_stream: str | None = Field(default=None, pattern=NAME)
    event_seq: int | None = Field(default=None, ge=1, lt=2**31)

    def wants_receipts(self) -> bool:
        return RECEIPTS in self.client_features and self.event_stream is not None


def _has_whole(text: str, words: str) -> bool:
    said = " ".join(words.split())
    return bool(said) and bool(re.search(rf"(?<!\w){re.escape(said)}(?!\w)", " ".join(text.split())))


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


def needs_a_persons_label(hello: Event) -> bool:
    return was_started_by_an_agent(hello) and not is_test_copy()


def _quoted_start(text: str) -> str:
    return f"“{text if len(text) <= QUOTED else f'{text[:QUOTED]}…'}”"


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
    stream = fields.Char(help="The client run that numbers what it sends.")
    last_stored = fields.Integer(help="The last number of that run whose line is in the chat.")
    is_an_agents_trial = fields.Boolean()
    just_asked_id = fields.Many2one(
        "launchplane.question",
        ondelete="set null",
        help="The one question the session last asked, until it asks something else or the Director writes.",
    )

    own_session = fields.Char(help="Which of the Director's own sessions this is. A seat has one chat for all of its sessions.")

    _one_for_each_seat = models.UniqueIndex("(seat_id, scope, COALESCE(own_session, ''))")

    @api.model
    def _of_seat(self, seat: int) -> Self:
        return self.sudo().search([("seat_id", "=", seat), ("scope", "=", seat_scope()), ("own_session", "=", False)])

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

    def _session_here(self) -> str | bool:
        heard = self.heard_at
        return isinstance(heard, datetime) and heard > now() - AWAY_AFTER and self.session

    def _can_be_told(self) -> bool:
        return bool(self._session_here() and self.takes_messages)

    # Home says whether anyone hears a person who waits.
    def _keep(self, values: Mapping[str, object]) -> None:
        could = self._can_be_told()
        self.write(dict(values))
        if self._can_be_told() != could:
            refresh_homes(self.env)

    def _is_held_by_another(self, session: str) -> bool:
        return bool(here := self._session_here()) and here != session

    def _begin(self, hello: Event, connection: str) -> bool:
        self._wait_for_a_turn()
        if self._is_held_by_another(hello.session_id) or needs_a_persons_label(hello):
            return False
        is_the_same = (self.session, self.epoch) == (hello.session_id, hello.session_epoch)
        self._say_who_goes_on(hello)
        self._keep_back_what_was_meant_for_another(hello.session_id)
        self._keep(
            {
                "session": hello.session_id,
                "epoch": hello.session_epoch,
                "connection": connection,
                "heard_at": now(),
                "takes_messages": "reply" in hello.capabilities,
                "is_an_agents_trial": was_started_by_an_agent(hello),
                "just_asked_id": self["just_asked_id"].id if is_the_same else False,
            }
            | ({} if hello.event_stream == self.stream else {"stream": hello.event_stream, "last_stored": 0})
        )
        return True

    # Nobody takes over a conversation unseen. A run that ended said goodbye, so there is nothing to say then.
    def _say_who_goes_on(self, hello: Event) -> None:
        if self.session and (self.session, self.stream or None) != (hello.session_id, hello.event_stream):
            took_over, goes_on = "Another run took over this conversation.", "A new run goes on with this conversation."
            self._show(took_over if self._session_here() else goes_on, is_new=False)

    # What he wrote while nobody was there belongs to the first session that comes.
    def _keep_back_what_was_meant_for_another(self, session: str) -> None:
        waiting = records(self.env, SessionMessage).sudo().search([("line_id", "=", self.id)], order="id")
        waiting.filtered(lambda message: not message.session).session = session
        for message in waiting.filtered(lambda message: message.session != session):
            self._show(
                f"{_quoted_start(str(message.text))} may not have reached the session it was for. Send it again if it still counts."
            )
            message.unlink()

    # What an earlier connection of the same session still sends is taken too. Only the connection that holds the line now
    # can confirm a message, keep the line or end it. Says whether the client may forget the event.
    def _hear(self, event: Event, connection: str) -> bool:
        if not self._is_from_its_session(event):
            return False
        # A goodbye that comes once more, because its confirmation was lost, still ends what has begun again meanwhile.
        if self._has_stored(event) and event.type != "session_end":
            return True
        if event.type in TRANSCRIPT:
            self._copy(event)
        elif event.type in ANSWERS:
            self._settle(event, connection)
        if self.connection == connection:
            ended = {"session": False, "epoch": False, "connection": False} if event.type == "session_end" else {}
            self._keep({"heard_at": now()} | ended)
        return True

    def _is_from_its_session(self, event: Event) -> bool:
        return (self.session, self.epoch) == (event.session_id, event.session_epoch)

    # The number is kept together with the line, so a repeat after a lost confirmation shows once.
    def _has_stored(self, event: Event) -> bool:
        if event.event_seq is None:
            return False
        if event.event_seq <= self.last_stored:
            return True
        self.last_stored = event.event_seq
        return False

    def _copy(self, event: Event) -> None:
        if event.type == "user_message":
            self._copy_what_was_typed(event)
        elif event.type == "turn_complete" and event.assistant_message:
            self._show_finished(event.assistant_message)
        elif event.type != "turn_complete" and event.message:
            self._show(without_secrets(event.message))
        if event.type == "notice":
            self["just_asked_id"] = False
        elif event.type == "turn_complete":
            self._note_what_it_asks(event.assistant_message or "")

    def _show_a_prompt(self, event: Event, text: str) -> None:
        # noinspection PyProtectedMember
        body = Markup('<div class="small text-muted">%s</div>') % self.env._("Typed in the terminal:")  # pyright: ignore[reportUnknownMemberType]
        self._show(text, before=body, is_new=False)

    def _show_finished(self, answer: str) -> None:
        self._show_body(self._formatted(answer))

    def _formatted(self, answer: str) -> Markup:
        return formatted(without_secrets(answer), self._address_of_question)

    def _address_of_question(self, number: int) -> str:
        question = records(self.env, Question).sudo().browse(number).exists()
        return f"/odoo/{self.env.ref('launchplane.action_needs_you').sudo()['path']}/{number}" if question else ""

    # The client reports a message from another session as typed too.
    def _copy_what_was_typed(self, event: Event) -> None:
        text = event.message or ""
        if not text.strip() or text.lstrip().startswith(FROM_ANOTHER_SESSION):
            return
        if self._is_the_directors_own(event):
            told = self._settle_what_was_typed(text)
            # noinspection PyProtectedMember
            self["chat_id"]._post_what_was_typed(self, without_secrets(text))
            if told:
                self._show_body(told, is_new=False)
            self["just_asked_id"] = False
        else:
            self._show_a_prompt(event, without_secrets(text))

    # Notices, scheduled prompts and messages from other sessions start a turn like a typed line does. Only what the harness
    # recorded as a person's gets his name and can answer. Everything else, a kind nobody knows yet included, stays the seat's.
    def _is_the_directors_own(self, event: Event) -> bool:
        return event.typed_by == "human" and not self["is_an_agents_trial"]

    # A line about a closed question is a report. One about a question Launchplane doesn't know may still ask it.
    def _note_what_it_asks(self, text: str) -> None:
        named, asks_more = questions_put_in(text)
        known = records(self.env, Question).sudo().search([("id", "in", list(named))])
        put = named - set(known.filtered(lambda row: row["current_id"] or row["withdrawn"]).ids)
        if put or asks_more:
            own = known.filtered(lambda row: {row.ids[0]} == put and row["create_uid"] == self["seat_id"])
            self["just_asked_id"] = own if not asks_more else False

    def _answers_typed_in(self, text: str) -> list[Answer]:
        asked = records(self.env, Question).sudo().browse(self["just_asked_id"].ids)
        if asked and (label := only_label_in(text, self._labels(asked))):
            return [Answer(asked.ids[0], label)]
        return self._numbered_answers_in(text)

    def _numbered_answers_in(self, text: str) -> list[Answer]:
        if not (numbers := numbers_answered_in(text)):
            return []
        named = records(self.env, Question).sudo().search([("id", "in", numbers)])
        return answers_in(text, {row.ids[0]: self._labels(row) for row in named})

    @staticmethod
    def _labels(question: Question) -> list[str]:
        return [choice.label for choice in choices_of(question["choices"])]

    def _settle_what_was_typed(self, text: str) -> Markup:
        source = {"harness": "claude_code", "session": str(self.session), "entry": uuid4().hex}
        return self._settle_answers(self._answers_typed_in(text), source | {"text": text}, "terminal")

    # The Director wrote this in the chat, signed in. What came of it shows under it.
    def _settle_what_was_written(self, text: str, message: models.BaseModel) -> None:
        source = {"harness": "launchplane", "session": f"chat-{self['chat_id'].id}", "entry": str(message.ids[0])}
        if told := self._settle_answers(self._numbered_answers_in(text), source | {"text": text}, "chat"):
            # noinspection PyProtectedMember
            self["chat_id"]._post_from_session(self["seat_id"], told, is_new=False)

    def _settle_answers(self, answers: list[Answer], source: dict[str, str], where: str) -> Markup:
        turn = records(self.env, Turn)
        told = NOTHING
        for answer in answers:
            question = records(self.env(user=self._director().ids[0], su=False), Question)
            if answer.problem not in {"short", "unknown"}:
                question = question.browse(answer.question)
            why = NOT_COUNTED.get(answer.problem) or self._why_closed(question.sudo())
            if why:
                told += self._not_counted(answer, question, why, where)
                continue
            turn = turn or self._keep_as_a_turn(source)
            told += self._settled(answer, question, turn, where)
        return told

    def _settled(self, answer: Answer, question: Question, turn: Turn, where: str) -> Markup:
        # noinspection PyProtectedMember
        question._make_a_withdrawal_retry()  # pyright: ignore[reportPrivateUsage]
        decisions = records(question.env, Decision)
        older = question["older_id"].sudo()
        replaces = not any(row.keeps for row in choices_of(question["choices"]) if row.label == answer.label)
        # noinspection PyProtectedMember
        decisions._decide(question, answer.label, replaces=replaces, typed=turn)  # pyright: ignore[reportPrivateUsage]
        # noinspection PyProtectedMember
        effect = decisions._effect(older, replaces=replaces).replace("\n", " ")  # pyright: ignore[reportPrivateUsage]
        return self._linked(f"Settled in the {where}: Q{answer.question}, {answer.label}.{effect}", question, "Change answer")

    def _why_closed(self, question: Question) -> str:
        if question["create_uid"] != self["seat_id"]:
            return "it's another seat's question."
        if question["current_id"]:
            return "it already has an answer."
        return "it was withdrawn." if question["withdrawn"] else ""

    # A retracted answer, or anything he wrote on the question since, makes an earlier line too old to settle it.
    def _line_with(self, words: str, question: Question) -> models.BaseModel:
        # noinspection PyProtectedMember
        since = question._turns(question.ids)[question.ids[0]].floor  # pyright: ignore[reportPrivateUsage]
        his = [
            *self._in_the_chat(self._director()),
            ("id", ">", since),
            ("date", ">", max(question["create_date"], self["create_date"])),
            "|",
            ("body", "=like", '<span class="lp_typed"%'),
            ("body", "=like", '<div class="lp_written"%'),
        ]
        for line in self.env["mail.message"].sudo().search(cast(Any, his), order="id desc"):
            text = words_typed_in(line["body"]).strip()
            if text not in (LEFT_OUT, UNCHECKED) and _has_whole(text, words):
                return line
        return self.env["mail.message"]

    # What he wrote on the question, signed in, is kept as a turn of his. What a seat says that he said never is.
    def _turn_on(self, question: Question, words: str) -> Turn:
        # noinspection PyProtectedMember
        newest = question._turns(question.ids)[question.ids[0]].floor  # pyright: ignore[reportPrivateUsage]
        source = [("harness", "=", "launchplane"), ("question_id", "=", question.ids[0]), ("entry", "=", str(newest))]
        turn = records(self.env, Turn).sudo().search([*source, ("author_id", "=", self._director().ids[0])])
        # noinspection PyProtectedMember
        is_his = bool(turn) and turn.text != question._not_quite()  # pyright: ignore[reportPrivateUsage]
        return turn if is_his and _has_whole(str(turn.text), words) else turn.browse()

    def _in_the_chat(self, author: models.BaseModel) -> list[tuple[str, str, object]]:
        chat = [("model", "=", "discuss.channel"), ("res_id", "in", self["chat_id"].ids)]
        return [*chat, ("author_id", "=", author["partner_id"].id)]

    def _keep_line_as_a_turn(self, line: models.BaseModel) -> Turn:
        was_typed = str(line["body"]).startswith('<span class="lp_typed"')
        source = {
            "harness": "claude_code" if was_typed else "launchplane",
            "session": f"chat-{self['chat_id'].id}",
            "entry": str(line.ids[0]),
        }
        # One line may answer two questions.
        if kept := records(self.env, Turn).sudo().search([(name, "=", value) for name, value in source.items()]):
            return kept
        # Notices and receipts stand under the seat's name too. Only a finished answer is what it said.
        before: Any = [
            *self._in_the_chat(self["seat_id"]),
            # In the terminal he saw everything, in the chat only what isn't folded away.
            *([] if was_typed else [("message_type", "=", "comment")]),
            ("id", "<", line.ids[0]),
            ("date", ">", self["create_date"]),
            ("body", "=like", f"{FINISHED}%"),
        ]
        answered = self.env["mail.message"].sudo().search(before, order="id desc", limit=1)
        said = {
            "text": words_typed_in(line["body"]).strip(),
            "said_at": line["date"].replace(tzinfo=UTC).isoformat(),
            "answered_text": words_typed_in(answered["body"]).strip(),
        }
        return self._keep_as_a_turn(source | said | ({"answered_entry": str(answered.ids[0])} if answered else {}))

    def _settle_in_the_seats_words(self, question: Question, reading: str, words: str, *, replaces: bool) -> Decision:
        self._wait_for_a_turn()
        question = question.with_env(self.env(user=self._director().ids[0], su=False))
        # noinspection PyProtectedMember
        question._make_a_withdrawal_retry()  # pyright: ignore[reportPrivateUsage]
        if why := self._why_closed(question.sudo()):
            # noinspection PyProtectedMember
            raise UserError(self.env._("Nothing counted: %s", why))  # pyright: ignore[reportUnknownMemberType]
        line = self._line_with(words, question.sudo())
        if not (turn := self._keep_line_as_a_turn(line) if line else self._turn_on(question.sudo(), words)):
            # noinspection PyProtectedMember
            refusal = self.env._(  # pyright: ignore[reportUnknownMemberType]
                "Nothing counted: the Director wrote no line with these words in your chat or on this question "
                "since it last changed. Copy the words exactly."
            )
            raise UserError(refusal)
        # noinspection PyProtectedMember
        decision = records(question.env, Decision)._decide(  # pyright: ignore[reportPrivateUsage]
            question, reading, replaces=replaces, typed=turn, in_the_seats_words=True
        )
        # noinspection PyProtectedMember
        told = self.env._("Q%(number)s is answered: %(answer)s", number=question.ids[0], answer=reading)  # pyright: ignore[reportUnknownMemberType]
        self._show_body(self._linked(told, question, "Change or retract it"), is_new=False)
        return decision

    def _keep_as_a_turn(self, source: dict[str, str]) -> Turn:
        said = {"text_sha256": sha256(source["text"].encode()).hexdigest(), "said_at": datetime.now(UTC).isoformat()}
        return records(self.env, Turn).sudo().create([said | source | {"author_id": self._director().id}])

    def _not_counted(self, answer: Answer, question: Question, why: str, where: str) -> Markup:
        if not question:
            return Markup("<div>%s</div>") % f"{answer.question} didn't count: {why}"
        if not self["own_session"]:
            # noinspection PyProtectedMember
            question._log(f"Written in {self['seat_id']['name']}'s {where}: {answer.label}. It didn't count: {why}")  # pyright: ignore[reportPrivateUsage]
        return self._linked(f"Q{question.ids[0]} didn't count: {why}", question, "Open the question")

    def _linked(self, told: str, question: Question, name: str) -> Markup:
        address = self._address_of_question(question.ids[0])
        return Markup('<div>%s <a href="%s" target="_blank">%s</a></div>') % (told, address, name)

    def _show(self, text: str, *, before: Markup = NOTHING, after: Markup = NOTHING, is_new: bool = True) -> None:
        self._show_body(before + Markup('<span style="white-space: pre-wrap">%s</span>') % text + after, is_new=is_new)

    def _show_body(self, body: Markup, *, is_new: bool = True, kind: str = "comment") -> None:
        # noinspection PyProtectedMember
        self["chat_id"]._post_from_session(self["seat_id"], body, is_new=is_new, kind=kind)

    # What was lost may be the Director's, so their next plain choice may answer something else.
    def _say_it_was_not_copied(self, event: Event) -> bool:
        if not self._is_from_its_session(event):
            return False
        if not self._has_stored(event) and event.type != "title_changed":
            self["just_asked_id"] = False
            self._show(UNCHECKED)
        return True

    def _next_message(self, connection: str, told: Collection[str] = ()) -> dict[str, object] | None:
        if self.connection != connection or not self.session or not self.takes_messages:
            return None
        if waiting := self._first_waiting():
            command, text = f"{COMMAND}{waiting.id}", waiting.text
        elif news := self._news_of_its_products(told):
            command, text = news
        else:
            return None
        message: dict[str, object] = {
            "type": "command",
            "kind": "reply",
            "command_id": command,
            "session_id": self.session,
            "session_epoch": self.epoch,
            "text": text,
            "issued_by": "Launchplane",
        }
        return message

    def _news_of_its_products(self, told: Collection[str]) -> tuple[str, str] | None:
        # noinspection PyProtectedMember
        person = records(self.env, AssistantWait).with_user(self["seat_id"])._first_untold(told)  # pyright: ignore[reportPrivateUsage]
        # noinspection PyProtectedMember
        return person or records(self.env, SlowWork).with_user(self["seat_id"])._first_slow(told)  # pyright: ignore[reportPrivateUsage]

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
        start = _quoted_start(text)
        note = f"{start} didn't reach the session: {event.reason}"
        if event.delivery_unconfirmed:
            note = f"{start} may not have reached the session. Look there before you send it again."
        self._show(note)

    def _name_of_picture(self, picture: int) -> str:
        return str(picture)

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
    session = fields.Char(help="The session that had the chat when it was written.")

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
        if kwargs.get("message_type") == "notification":
            # Odoo writes this itself, such as that he renamed the chat or pinned a message.
            return parent.message_post(**kwargs)
        pictures = self._pictures_in(kwargs)
        text = words_typed_in(kwargs.get("body"))
        if not (text.strip() or pictures) or len(text) > LONGEST_REPLY:
            # noinspection PyProtectedMember
            raise UserError(env._("Write between 1 and %s characters.", LONGEST_REPLY))  # pyright: ignore[reportUnknownMemberType]
        refuse_secrets(env, text, str(kwargs.get("body")))
        # noinspection PyProtectedMember
        names = [line._name_of_picture(picture) for picture in pictures]  # pyright: ignore[reportPrivateUsage]
        told = "\n\n".join([*([text] if text.strip() else []), *(PICTURE.format(name) for name in names)])
        message = self._hand_to_session(line, told, kwargs | {"body": WRITTEN % (kwargs.get("body") or "")})
        # noinspection PyProtectedMember
        line._settle_what_was_written(text, message)  # pyright: ignore[reportPrivateUsage]
        return message

    # Only what he has just uploaded for this message, so nothing that also stands elsewhere.
    def _pictures_in(self, post: dict[str, object]) -> list[int]:
        env = self.sudo(False).env
        sent = cast(list[int], post.get("attachment_ids") or [])
        found: Any = env["ir.attachment"].sudo().browse(sent).exists()
        are_his = all(
            each.create_uid.id == env.uid and not each.res_id and each.file_size <= LARGEST and is_a_picture(bytes(each.raw))
            for each in found
        )
        if post.get("attachments") or len(found) != len(sent) or not are_his:
            # noinspection PyProtectedMember
            raise UserError(env._(ONLY_PICTURES))  # pyright: ignore[reportUnknownMemberType]
        return found.ids

    def _hand_to_session(self, line: SessionLine, text: str, post: dict[str, object]) -> models.BaseModel:
        parent: Any = super()
        # noinspection PyProtectedMember
        line._wait_for_a_turn()  # pyright: ignore[reportPrivateUsage]
        message = cast(models.BaseModel, parent.message_post(**post))
        line["just_asked_id"] = False
        records(self.env, SessionMessage).sudo().create(
            [{"line_id": line.id, "message_id": message.id, "text": text, "session": line._session_here()}]  # pyright: ignore[reportPrivateUsage]
        )
        # noinspection PyProtectedMember
        line._tell()  # pyright: ignore[reportPrivateUsage]
        return message

    def _store_channel_fields(self, res: Any) -> None:  # noqa: ANN401
        parent: Any = super()
        parent._store_channel_fields(res)
        seat_of: Callable[[Self], int | bool] = lambda chat: chat._line()["seat_id"].id  # noqa: E731
        res.attr("session_seat", seat_of)

    def _check_can_update_message_content(self, message: models.BaseModel) -> None:
        if self._line():
            # noinspection PyProtectedMember
            raise UserError(self.env._("Messages to a session are kept as written. Send a new message instead."))  # pyright: ignore[reportUnknownMemberType]
        parent: Any = super()
        parent._check_can_update_message_content(message)

    # A finished answer never rings. A question the seat files does.
    def _notify_thread_by_web_push(self, message: models.BaseModel, recipients_data: object, **kwargs: object) -> None:
        parent: Any = super()
        if not self._line():
            parent._notify_thread_by_web_push(message, recipients_data, **kwargs)

    # Odoo marks a chat as read for whoever posts, so neither of the two posts these lines.
    def _post_from_session(self, seat: models.BaseModel, body: Markup, *, is_new: bool, kind: str = "comment") -> models.BaseModel:
        parent: Any = super(SessionChat, self.with_user(api.SUPERUSER_ID))
        # noinspection PyProtectedMember
        director = [("channel_id", "=", self.id), ("partner_id", "=", self._line()._director()["partner_id"].id)]  # pyright: ignore[reportPrivateUsage]
        reader: Any = self.env["discuss.channel.member"].sudo().search(cast(Any, director))
        has_read_all = reader["seen_message_id"].id == self.sudo()["message_ids"][:1].id
        message = parent.message_post(body=body, author_id=seat["partner_id"].id, message_type=kind, subtype_xmlid="mail.mt_comment")
        if has_read_all and not is_new:
            reader._mark_as_read(message.id)
        return message

    # He had the terminal in front of him, so he has read what stands above, and his line is with the session already.
    def _post_what_was_typed(self, line: SessionLine, text: str) -> None:
        parent: Any = super(SessionChat, self.with_user(api.SUPERUSER_ID))
        # noinspection PyProtectedMember
        director = line._director()["partner_id"]  # pyright: ignore[reportPrivateUsage]
        message = parent.message_post(
            body=TYPED % text, author_id=director.id, message_type="comment", subtype_xmlid="mail.mt_comment"
        )
        members: Any = self.sudo()["channel_member_ids"]
        members.filtered_domain([("partner_id", "=", director.id)])._mark_as_read(message.id)
        # Odoo's ticks can't skip a message that still waits.
        # noinspection PyProtectedMember
        if not line._first_waiting():  # pyright: ignore[reportPrivateUsage]
            members.filtered_domain([("partner_id", "=", line["seat_id"]["partner_id"].id)])._set_last_seen_message(message)


class QuestionInChat(models.Model):
    _name = "launchplane.question"
    _inherit = "launchplane.question"

    # The answer comes first. Whatever goes wrong here, it counts, and the seat still finds it on the question.
    def _tell_the_session(self, words: str, kind: str = "") -> None:
        # noinspection PyBroadException
        try:
            with self.env.cr.savepoint():
                self._write_it_into_the_chat(words, kind)
        except OperationalError:
            # Two writes met. Odoo repeats the whole press, the answer with it.
            raise
        except Exception:
            _logger.exception("The seat's session could not be told what the Director did on a question")

    def _write_it_into_the_chat(self, words: str, kind: str) -> None:
        # noinspection PyProtectedMember
        line = records(self.env, SessionLine)._of_seat(self.sudo()["create_uid"].id)  # pyright: ignore[reportPrivateUsage]
        if line:
            chat: Any = line["chat_id"].with_env(self.env)
            text = f"Q{self.ids[0]}{kind and f', {kind}'}: {words}"
            if len(text) > LONGEST_REPLY:
                # noinspection PyProtectedMember
                rest = self.env._("… The rest is on the question.")  # pyright: ignore[reportUnknownMemberType]
                text = text[: LONGEST_REPLY - len(rest)] + rest
            # noinspection PyProtectedMember
            chat._hand_to_session(line, text, {"body": text, "message_type": "comment", "subtype_xmlid": "mail.mt_comment"})

    # The first line that names the question, or else what stood there when it was asked.
    def find_in_chat(self) -> dict[str, int] | bool:
        self.ensure_one()
        # noinspection PyProtectedMember
        line = records(self.env, SessionLine)._of_seat(self.sudo()["create_uid"].id)  # pyright: ignore[reportPrivateUsage]
        if not line or self.env.uid != line._director().id or not is_director_session(self.env):  # pyright: ignore[reportPrivateUsage]
            return False
        chat: Any = [("model", "=", "discuss.channel"), ("res_id", "=", line["chat_id"].id)]
        messages: Any = self.env["mail.message"].sudo()
        asked, number = self.sudo()["create_date"], f"Q{self.ids[0]}"
        whole = re.compile(rf"\b{number}\b")
        since = messages.search([*chat, ("body", "like", number), ("date", ">=", asked - NAMED_BEFORE)], order="id")
        named = next((message for message in since if whole.search(words_typed_in(message.body))), None)
        found = named or messages.search([*chat, ("date", "<=", asked)], order="id desc", limit=1)
        return {"chat": line["chat_id"].id, "message": found.id or 0}

    def _refresh_the_chat(self) -> None:
        director: Any = self.env["res.users"].sudo().browse(production_id(self.env, "admin"))
        for seat in self.sudo()["create_uid"].ids:
            # noinspection PyProtectedMember
            director.partner_id._bus_send("launchplane.questions", {"seat": seat})


class SeatsWording(models.Model):
    _inherit = "launchplane.decision"

    # The Director's own line is what decides. The seat only says where it is and puts it in one sentence.
    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        rows = self.browse()
        for values in vals_list:
            rows |= self._settle_with_his_words(values) if "words" in values else super().create([values])  # pyright: ignore[reportUnknownMemberType]
        return rows

    def _settle_with_his_words(self, values: dict[str, Any]) -> models.BaseModel:
        reading, words = values.get("reading"), values["words"]
        if set(values) - WORDED_FIELDS or not isinstance(reading, str) or not reading.strip() or not isinstance(words, str):
            # noinspection PyProtectedMember
            refusal = self.env._("Send the question, the answer as one plain sentence in reading, and the Director's words.")  # pyright: ignore[reportUnknownMemberType]
            raise ValidationError(refusal)
        decisions = records(self.env, Decision)
        # noinspection PyProtectedMember
        question, _older = decisions._question_read(values)  # pyright: ignore[reportPrivateUsage]
        refuse_secrets(self.env, reading)
        # noinspection PyProtectedMember
        line = records(self.env, SessionLine)._of_seat(self.env.uid)  # pyright: ignore[reportPrivateUsage]
        if not line or line["is_an_agents_trial"]:
            # noinspection PyProtectedMember
            raise UserError(self.env._("Nothing counted: this seat has no conversation with the Director here."))  # pyright: ignore[reportUnknownMemberType]
        # noinspection PyProtectedMember
        settled = line._settle_in_the_seats_words(question, reading.strip(), words, replaces=values.get("replaces", True))  # pyright: ignore[reportPrivateUsage]
        return settled.with_env(self.env)
