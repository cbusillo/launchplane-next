import json
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from http import HTTPStatus
from typing import Any, NamedTuple, Self, cast

from markupsafe import Markup
from odoo import api, fields, http, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.orm.query import TableSQL
from odoo.tools import SQL, format_date, html2plaintext, plaintext2html
from odoo.tools.misc import format_datetime
from pydantic import BaseModel, ConfigDict, Field

from launchplane.record import CarriesASecret
from launchplane.secret_scan import REFUSED_TRANSCRIPT, SecretScanUnavailable, transcript_matches

from .brief import at_most, brief_html, brief_problems, choices_of, tidy, to_do_html, words_of
from .controllers import RoutedRequest, bearer_get, json_response
from .people import can_work_on, has_group, is_seat, production_id
from .question_pictures import ONLY_A_PICTURE, WITH_A_PICTURE, as_images, names_of, take_back
from .reports import product_named
from .requests import records
from .seat_files import just_uploaded
from .session_markdown import inline

DIRECTOR = "launchplane.group_director"
AGENT = "launchplane.group_agent"
CAPTURE = "launchplane.group_turn_capture"
QUESTION_FIELDS = {
    "subject",
    "why",
    "choices",
    "senior",
    "you_do",
    "due",
    "checked",
    "product_id",
    "step",
    "replaces_id",
    "replaces_why",
}
PROPOSAL_FIELDS = {"question_id", "reading", "turn_id", "replaces"}
TURNS = [("you", "Needs you"), ("seat", "With a seat"), ("answered", "Answered"), ("withdrawn", "Withdrawn")]
REFUSED_MESSAGE = "This looks like it has a secret in it. Remove it and send again."
POST_FIELDS = {"body", "message_type", "subtype_xmlid"}
ONE_RING_WITHIN = timedelta(minutes=1)
LAST_WORDS = 400


def is_director_session(env: api.Environment) -> bool:
    if http.request and not env.su:
        incoming = cast(RoutedRequest, cast(object, http.request))
        return incoming.session.uid == env.uid and "Authorization" not in incoming.httprequest.headers and has_group(env, DIRECTOR)
    return False


def _director_session(env: api.Environment) -> None:
    if is_director_session(env):
        return
    # noinspection PyProtectedMember
    raise AccessError(env._("Only the Director can answer."))  # pyright: ignore[reportUnknownMemberType]


def _hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


class TurnInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    harness: str = Field(pattern="^claude_code$")
    session: str = Field(min_length=1)
    entry: str = Field(min_length=1)
    text: str = Field(min_length=1)
    said_at: str
    path: str = Field(min_length=1)
    line: int = Field(gt=0)
    line_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    answered_entry: str = Field(min_length=1)
    answered_text: str = Field(min_length=1)


class ChangedTurn(UserError):
    pass


class Turn(models.Model):
    _name = "launchplane.turn"
    _description = "Private conversation turn"
    _rec_name = "entry"

    harness = fields.Selection([("claude_code", "Claude Code"), ("launchplane", "Launchplane")], required=True)  # pyright: ignore[reportArgumentType]
    session = fields.Char(required=True)
    entry = fields.Char(required=True)
    text = fields.Text(required=True)
    text_sha256 = fields.Char(required=True)
    said_at = fields.Char(required=True)
    path = fields.Char()
    line = fields.Integer()
    line_sha256 = fields.Char()
    answered_entry = fields.Char()
    answered_text = fields.Text()
    author_id = fields.Many2one("res.users", ondelete="restrict")
    question_id = fields.Many2one("launchplane.question", ondelete="restrict", index="btree_not_null")

    _source = models.Constraint("unique(harness, session, entry)", "This source entry is already recorded.")

    def init(self) -> None:
        self.env.cr.execute(  # pyright: ignore[reportUnknownMemberType]
            """
            CREATE OR REPLACE FUNCTION launchplane_keep_turn() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'A captured conversation turn cannot be changed or deleted';
            END;
            $$;
            CREATE OR REPLACE TRIGGER launchplane_keep_turn BEFORE UPDATE OR DELETE ON launchplane_turn
            FOR EACH ROW EXECUTE FUNCTION launchplane_keep_turn();
            """
        )

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        for values in vals_list:
            if transcript_matches(str(values.get("text") or ""), str(values.get("answered_text") or "")):
                raise CarriesASecret(REFUSED_TRANSCRIPT)
        return super(Turn, self.with_context({})).create(vals_list)  # pyright: ignore[reportUnknownMemberType]

    def _capture(self, values: dict[str, object]) -> tuple[Self, bool]:
        data = TurnInput.model_validate(values)
        if datetime.fromisoformat(data.said_at).tzinfo is None:
            raise ValueError("The source timestamp must include its timezone.")
        if any("\0" in value for value in data.model_dump().values() if isinstance(value, str)):
            raise ValueError("The source entry contains a NUL character.")
        identity = fields.Domain([("harness", "=", data.harness), ("session", "=", data.session), ("entry", "=", data.entry)])
        digest = _hash(data.text)
        if turn := self.search(identity, limit=1):
            if (turn.text_sha256, turn.answered_entry, turn.answered_text) != (digest, data.answered_entry, data.answered_text):
                # noinspection PyProtectedMember
                raise ChangedTurn(self.env._("The captured reply or the message it answered has changed."))  # pyright: ignore[reportUnknownMemberType]
            return turn, True
        turn = self.create(data.model_dump() | {"text_sha256": digest})
        turn.flush_recordset(["text"])
        turn.invalidate_recordset(["text"], flush=False)
        if _hash(str(turn.text)) != digest:
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("The stored turn differs from the captured text."))  # pyright: ignore[reportUnknownMemberType]
        return turn, False


class Turns(NamedTuple):
    waiting_on: str
    clock: int
    floor: int


def whose_turn(
    director: int | None,
    reply: int | None,
    reading: int | None,
    answered: int | None,
    withdrawn: int | None,
    replaced: bool = False,
    retracted: int | None = None,
) -> Turns:
    director, reply, reading, retracted = director or 0, reply or 0, reading or 0, retracted or 0
    if replaced:
        # He can't confirm a reading here any more, but the seat did respond.
        reply, reading = max(reply, reading), 0
    settled = answered or withdrawn
    if settled:
        latest = max(settled, retracted)
        if director > max(latest, reply, reading):
            return Turns("seat", director, director)
        if reading > max(latest, director):
            return Turns("you", reading, max(latest, director))
        return Turns("answered" if answered else "withdrawn", settled, max(latest, director))
    # A retracted answer asks him again with the choices, not with a reading from before.
    if director > max(reply, reading, retracted):
        return Turns("seat", director, director)
    return Turns("you", max(reply, reading, retracted), max(director, retracted))


# Message ids order the conversation: a decision and a seat's reading each log a line. The last columns say
# whether the answer to another question replaces this one, and when he last retracted an answer.
LATEST_MESSAGES = """
SELECT q.id,
       (SELECT max(m.id) FROM mail_message m
         WHERE m.model = 'launchplane.question' AND m.res_id = q.id AND m.message_type = 'comment'
           AND m.author_id IS DISTINCT FROM u.partner_id),
       (SELECT max(m.id) FROM mail_message m
         WHERE m.model = 'launchplane.question' AND m.res_id = q.id AND m.message_type = 'comment'
           AND m.author_id = u.partner_id),
       (SELECT max(d.message_id) FROM launchplane_decision d WHERE d.question_id = q.id AND d.state = 'proposed'),
       (SELECT max(d.message_id) FROM launchplane_decision d WHERE d.question_id = q.id AND d.state = 'decided'),
       q.withdrawn_message_id,
       EXISTS (
           SELECT FROM launchplane_decision older
             JOIN launchplane_decision newer ON newer.overturned_id = older.id AND newer.state = 'decided'
            WHERE older.question_id = q.id AND older.state = 'decided' AND NOT EXISTS (
                SELECT FROM launchplane_decision later WHERE later.predecessor_id = newer.id AND later.state = 'decided')),
       (SELECT max(d.retracted_message_id) FROM launchplane_decision d WHERE d.question_id = q.id)
  FROM launchplane_question q
  JOIN res_users u ON u.id = q.create_uid
 WHERE %s IS NULL OR q.id = ANY(%s)
"""


def _line(text: str | Markup, meta: str, kind: str, *, mine: bool) -> Markup:
    if kind != "comment":
        style = "white-space: pre-wrap; overflow-wrap: anywhere"
        return Markup('<div class="text-center text-muted small my-3" style="%s">%s\n%s</div>') % (style, text, meta)
    side, tone = ("align-items-end", "text-bg-primary") if mine else ("align-items-start", "bg-body border")
    return Markup(
        '<div class="d-flex flex-column %s mb-2">'
        '<div class="%s rounded-3 px-3 py-2" style="max-width: 85%%; white-space: pre-wrap; overflow-wrap: anywhere">%s</div>'
        '<div class="text-muted small mt-1">%s</div></div>'
    ) % (side, tone, text, meta)


def _as_data(
    message: models.BaseModel, words: str | None, note: dict[str, object] | None, seat: models.BaseModel
) -> dict[str, object]:
    is_note = message["message_type"] != "comment"
    said_at: datetime = message["date"]
    return {
        "id": message.ids[0],
        "from": "launchplane" if is_note else "seat" if message["author_id"] == seat else "director",
        "text": "\n\n".join(filter(None, [words or plain_text(message["body"]), names_of(message)])),
        "at": said_at.replace(tzinfo=UTC).isoformat(),
        **((note or {"kind": "note"}) if is_note else {"kind": "message"}),
    }


def _quoted(env: api.Environment, words: str) -> str:
    # noinspection PyProtectedMember
    return env._("From: %s", words) + "\n"  # pyright: ignore[reportUnknownMemberType]


# A "yes" means nothing later without what it was a yes to. What a seat asks stands at the end.
def _replied_to(env: api.Environment, said: str) -> str:
    end = said if len(said) <= LAST_WORDS else f"…{said[-LAST_WORDS:]}"
    # noinspection PyProtectedMember
    return env._("The seat had said: %s", end) + "\n" if said else ""  # pyright: ignore[reportUnknownMemberType]


def plain_text(body: object) -> str:
    if isinstance(body, Markup):
        return html2plaintext(body, include_references=False)
    return body if isinstance(body, str) else ""


def refuse_secrets(env: api.Environment, *texts: str) -> None:
    try:
        found = transcript_matches("\n".join(texts), "")
    except SecretScanUnavailable:
        # noinspection PyProtectedMember
        unchecked = env._("Couldn't check for secrets. Try again shortly.")  # pyright: ignore[reportUnknownMemberType]
        raise UserError(unchecked) from None
    if found:
        raise UserError(REFUSED_MESSAGE)


class Question(models.Model):
    _name = "launchplane.question"
    _inherit = ("mail.thread", "mail.activity.mixin")
    _description = "Question"
    _rec_name = "subject"
    _mail_post_access = "read"
    _order = "id desc"

    number = fields.Char(compute="_compute_number", compute_sql="_number_sql", compute_sudo=False, help="How people name it.")
    subject = fields.Char(
        "Question",
        required=True,
        help=f"The decision in one plain sentence. No commit, issue or question numbers. {at_most('subject')}",
    )
    why = fields.Text("Why it matters", required=True, help=f"Two or three sentences on why this needs deciding. {at_most('why')}")
    choices = fields.Json(
        required=True,
        help='Two to four choices, each {"label": short button name, "outcome": what happens if he picks it, '
        'including any lasting cost, "recommended": true on exactly one, "reason": why, on the recommended one}. '
        'With replaces_id, add "keeps": true to each choice that leaves the older decision as it is. '
        f"label: {at_most('label')} outcome: {at_most('outcome')} reason: {at_most('reason')}",
    )
    senior = fields.Text(
        "A senior developer would say",
        required=True,
        help=f"The catch, the risk or what they would do differently. It must add something. {at_most('senior')}",
    )
    you_do = fields.Text(
        "You do",
        help="Only when there is more for him to do than answer. He sees it again under his answer, whichever he picks, "
        f"so say which choice it goes with. {at_most('you_do')}",
    )
    due = fields.Date("By when", help="Only when there is a real date.")
    checked = fields.Char("What I checked", help=f"One line on what the seat checked. Links are allowed. {at_most('checked')}")
    product_id = fields.Many2one("launchplane.product", ondelete="restrict", help="A seat can send the product's name.")
    step = fields.Char(
        help="Only when no product fits: a short name for the piece of work this belongs to. Send a product or a step, never both."
    )
    replaces_id = fields.Many2one(
        "launchplane.decision",
        ondelete="restrict",
        help="Only when an answer here would replace a decision made under another question: its id from GET /decisions.",
    )
    replaces_why = fields.Text(
        "What changed",
        help=f"With replaces_id: what changed since the older decision, and what replacing it costs. {at_most('replaces_why')}",
    )
    older_id = fields.Many2one("launchplane.decision", compute="_compute_older", ondelete="restrict")
    replaced_by_id = fields.Many2one("launchplane.decision", compute="_compute_older", ondelete="restrict")
    older_note = fields.Html(compute="_compute_older_note", sanitize=False, groups=DIRECTOR)
    decision_ids = fields.One2many("launchplane.decision", "question_id")
    current_id = fields.Many2one("launchplane.decision", compute="_compute_current", ondelete="restrict")
    answer = fields.Text(related="current_id.reading")
    withdrawn = fields.Text("Why the seat withdrew it", readonly=True)
    withdrawn_message_id = fields.Many2one("mail.message", readonly=True, ondelete="restrict")
    rang_at = fields.Datetime("Alert sent", readonly=True, help="When this question rang on the Director's devices.")
    waiting_on = fields.Selection(TURNS, "Status", compute="_compute_turn", compute_sql="_waiting_on_sql", compute_sudo=False)  # pyright: ignore[reportArgumentType]
    since = fields.Datetime(compute="_compute_turn", compute_sql="_since_sql", compute_sudo=False)
    reading_id = fields.Many2one("launchplane.decision", compute="_compute_turn", ondelete="restrict")
    conversation = fields.Html(compute="_compute_conversation", sanitize=False, groups=f"{DIRECTOR},{AGENT}")
    lines = fields.Json(
        compute="_compute_lines",
        groups=f"{DIRECTOR},{AGENT}",
        help="The conversation as data, oldest first: id, from (seat, director or launchplane), kind, text and at.",
    )
    brief = fields.Html(compute="_compute_brief", sanitize=False)
    reason = fields.Html("Why, with its links", compute="_compute_brief", sanitize=False)
    to_do = fields.Html("What is left to do", compute="_compute_brief", sanitize=False)
    source = fields.Char(compute="_compute_source")
    mine = fields.Boolean(compute="_compute_mine", search="_search_mine", help="Whether the seat that reads this asked it.")

    def init(self) -> None:
        # Decisions recorded on GitHub use the numbers below, and each number means one question.
        self.env.cr.execute(  # pyright: ignore[reportUnknownMemberType]
            "SELECT setval('launchplane_question_id_seq', 2000) FROM launchplane_question_id_seq WHERE last_value < 2000"
        )  # pyright: ignore[reportUnknownMemberType]

    _scope = models.Constraint(
        "CHECK ((product_id IS NOT NULL) <> (step IS NOT NULL AND btrim(step) <> ''))",
        "Link the question to one product or one step.",
    )

    def _turns(self, ids: list[int] | None) -> dict[int, Turns]:
        if ids == []:
            return {}
        for model in ("mail.message", "launchplane.decision", "launchplane.question"):
            self.env[model].flush_model()
        query = SQL(LATEST_MESSAGES, ids, ids)
        # noinspection PyUnnecessaryCast
        rows = cast(
            list[tuple[int, int | None, int | None, int | None, int | None, int | None, bool, int | None]],
            self.env.execute_query(query),  # pyright: ignore[reportUnknownMemberType]
        )
        return {row[0]: whose_turn(*row[1:]) for row in rows}

    def _decisions(self, state: str) -> list[Decision]:
        rows = records(self.env, Decision).sudo().browse(self["decision_ids"].ids)
        return sorted((row for row in rows if row.state == state), key=lambda row: row["message_id"].id)

    @api.depends("message_ids", "decision_ids.state", "decision_ids.message_id", "withdrawn_message_id")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_turn(self) -> None:
        turns = self._turns([row_id for row_id in self.ids if row_id])
        clocks = [turn.clock for turn in turns.values() if turn.clock]
        dates = {message.id: message["date"] for message in self.env["mail.message"].sudo().browse(clocks)}
        for question in self:
            turn = turns.get(question.ids[0] if question.ids else 0) or whose_turn(None, None, None, None, None)
            waiting = [] if question["replaced_by_id"] else question._decisions("proposed")
            readings = [row for row in waiting if row["message_id"].id > turn.floor]
            question.waiting_on = turn.waiting_on
            question.since = dates[turn.clock] if turn.clock else question["create_date"]
            question["reading_id"] = readings[-1] if readings else False

    def _turn_sql(self, table: TableSQL, name: str) -> SQL:
        values = {question: getattr(turn, name) for question, turn in self._turns(None).items()}
        return SQL("(%s::jsonb ->> %s::text)", json.dumps(values), table.id)

    def _compute_number(self) -> None:
        for question in self:
            question.number = f"Q{question.ids[0]}" if question.ids else False

    def _number_sql(self, table: TableSQL) -> SQL:
        return SQL("'Q' || %s", table.id)

    # As text, Q10000 would come before Q2005.
    def _order_field_to_sql(self, table: TableSQL, field_expr: str, direction: SQL, nulls: SQL) -> SQL:
        parent: Any = super()
        # noinspection PyProtectedMember
        return parent._order_field_to_sql(table, "id" if field_expr == "number" else field_expr, direction, nulls)

    def _waiting_on_sql(self, table: TableSQL) -> SQL:
        return self._turn_sql(table, "waiting_on")

    def _since_sql(self, table: TableSQL) -> SQL:
        clock = self._turn_sql(table, "clock")
        return SQL("COALESCE((SELECT date FROM mail_message WHERE id = %s::int), %s)", clock, table.create_date)

    @api.depends("decision_ids.state")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_current(self) -> None:
        for question in self:
            decided = question._decisions("decided")
            question["current_id"] = decided[-1].sudo(False) if decided else False

    @api.depends("replaces_id", "decision_ids.state")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_older(self) -> None:
        for question in self:
            older = records(self.env, Decision).sudo().browse(question.sudo()["replaces_id"].ids)
            if older:
                older = older._standing(question)  # pyright: ignore[reportPrivateUsage]
            answer = records(self.env, Decision).sudo().browse(question["current_id"].ids)
            question["older_id"] = older.sudo(False)
            question["replaced_by_id"] = answer._replacement().sudo(False)  # pyright: ignore[reportPrivateUsage]

    @api.depends("older_id", "replaced_by_id", "current_id", "reading_id")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    @api.depends_context("tz")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_older_note(self) -> None:
        for question in self:
            question.older_note = older_note(question)

    @api.depends("create_uid")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    @api.depends_context("uid")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_mine(self) -> None:
        for question in self:
            question.mine = question.sudo()["create_uid"].id == self.env.uid

    def _search_mine(self, operator: str, _value: object) -> object:
        # Odoo turns every yes-or-no search into this one, or its opposite.
        return [("create_uid", "=", self.env.uid)] if operator == "in" else NotImplemented

    @api.depends("create_uid", "create_date")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_source(self) -> None:
        for question in self:
            created = question["create_date"]
            asked = format_date(self.env, created, date_format="MMM d") if created else ""
            number = str(question.number or "")
            question.source = ", ".join(filter(None, [question.sudo()["create_uid"]["name"], number, asked]))

    @api.depends("why", "choices", "senior", "you_do", "due", "checked")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_brief(self) -> None:
        for question in self:
            parts = [str(question[name] or "") for name in ("why", "senior", "you_do")]
            choices = choices_of(question["choices"])
            question.reason = inline(parts[0])
            question.to_do = to_do_html(parts[2]) if parts[2] else False
            question.brief = brief_html(
                parts[0], choices, parts[1], parts[2], question["due"] or None, str(question["checked"] or "")
            )

    @api.depends("message_ids")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    @api.depends_context("tz", "uid")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_conversation(self) -> None:
        for question in self:
            question.conversation = Markup("").join(question._lines())

    def _compute_lines(self) -> None:
        thread: Any = [("model", "=", "launchplane.question"), ("res_id", "in", self.ids)]
        said: Any = [*thread, ("message_type", "in", ["comment", "notification"])]
        messages: dict[int, models.BaseModel] = cast(Any, self.env["mail.message"].sudo().search(said, order="id").grouped("res_id"))
        turns = records(self.env, Turn).sudo().search([("question_id", "in", self.ids)])
        words = {str(turn.entry): str(turn.text) for turn in turns}
        standing = set(records(self.env, Decision).sudo()._last_word().ids)  # pyright: ignore[reportPrivateUsage]
        for question in self:
            noted = question._notes_of_decisions(standing)
            seat = question.sudo()["create_uid"]["partner_id"]
            question.lines = [
                _as_data(message, words.get(str(message.ids[0])), noted.get(message.ids[0]), seat)
                for message in messages.get(question.ids[0] if question.ids else 0, [])
            ]

    def _notes_of_decisions(self, standing: set[int]) -> dict[int, dict[str, object]]:
        mine = self.sudo()
        noted: dict[int, dict[str, object]] = {mine["withdrawn_message_id"].id: {"kind": "withdrawal"}}
        for row in mine["decision_ids"]:
            noted[row["retracted_message_id"].id] = {"kind": "retraction"}
        for row in mine["decision_ids"]:
            answer: dict[str, object] = {"kind": "answer", "decision_id": row.id, "stands": row.id in standing}
            reading: dict[str, object] = {"kind": "reading"}
            if row["answer_message_id"]:
                noted[row["message_id"].id] = reading
                noted[row["answer_message_id"].id] = answer
            else:
                noted[row["message_id"].id] = reading if row["state"] == "proposed" else answer
        return noted

    def _lines(self) -> list[Markup]:
        if not self.ids:
            return []
        seat = self.sudo()["create_uid"]["partner_id"]
        turns = records(self.env, Turn).sudo().search([("question_id", "=", self.ids[0])])
        words = {str(turn.entry): str(turn.text) for turn in turns}
        thread = [("model", "=", "launchplane.question"), ("res_id", "=", self.ids[0])]
        domain = fields.Domain([*thread, ("message_type", "in", ["comment", "notification"])])
        readings = {row["message_id"].id: row for row in self.sudo()["decision_ids"] if row["turn_id"]}
        lines: list[Markup] = []
        above = ""
        for message in self.env["mail.message"].sudo().search(domain, order="id"):
            text = words.get(str(message.id)) or plain_text(message["body"])
            reading = readings.get(message.id)
            # A reading quotes the words it read, unless they are the message right above it.
            # A seat may name any chat turn, so it never gets back the words of one that no question holds.
            told = not is_seat(self.env) or bool(reading and reading["turn_id"]["question_id"])
            if told and reading and reading["turn_id"]["entry"] != above:
                text = _quoted(self.env, str(reading["turn_id"]["text"])) + text
                text = _replied_to(self.env, str(reading["turn_id"]["answered_text"] or "")) + text
            above = str(message.id) if message["message_type"] == "comment" else ""
            mine = message["author_id"] != seat
            who = str(message["author_id"]["name"]) if is_seat(self.env) or not mine else self.env._("You")  # pyright: ignore[reportUnknownMemberType]
            # noinspection PyStringConversionWithoutDunderMethod
            when = format_datetime(self.env, message["date"], tz=str(self.env.tz), dt_format="MMM d, h:mm a")
            is_from_seat = not mine and message["message_type"] == "comment"
            images = as_images(message)
            only_images = images and not plain_text(message["body"]).strip()
            shown = inline(text) if is_from_seat else Markup("%s%s") % ("" if only_images else text, images)
            lines.append(_line(shown, f"{who} · {when}", message["message_type"], mine=mine))
        return lines

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        if any(set(values) - QUESTION_FIELDS for values in vals_list):
            # noinspection PyProtectedMember
            raise AccessError(self.env._("A question carries only its brief and its product or step."))  # pyright: ignore[reportUnknownMemberType]
        for values in vals_list:
            product = values.get("product_id")
            if is_seat(self.env) and product and (type(product) not in (int, str) or not can_work_on(self.env, product)):
                # noinspection PyProtectedMember
                raise AccessError(self.env._("This account cannot access the requested Launchplane record."))  # pyright: ignore[reportUnknownMemberType]
            if problems := brief_problems(values):
                # noinspection PyProtectedMember
                raise ValidationError(self.env._("Fix this question before asking:\n- %s", "\n- ".join(problems)))  # pyright: ignore[reportUnknownMemberType]
            refuse_secrets(self.env, *words_of(values), str(values.get("step") or ""))
            if replaces := values.get("replaces_id"):
                self._check_replaces(replaces)
        vals_list = [self._with_product(tidy(values)) for values in vals_list]
        # The source line says who asked and when; Odoo's creation log would read the company as the seat.
        quiet = self.with_context({"mail_create_nolog": True, "mail_create_nosubscribe": True})  # pyright: ignore[reportUnknownMemberType]
        questions = super(Question, quiet).create(vals_list)  # pyright: ignore[reportUnknownMemberType]
        questions._match_activities()  # pyright: ignore[reportPrivateUsage]
        questions._refresh_the_chat()  # pyright: ignore[reportPrivateUsage]
        # noinspection PyProtectedMember
        questions._ring(self.env._("%s asks"))  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
        return questions

    def _ring_when_it_comes_back(self, waited_on: str) -> None:
        if waited_on != "you" and self["waiting_on"] == "you":
            # noinspection PyProtectedMember
            self._ring(self.env._("%s wrote back"))  # pyright: ignore[reportUnknownMemberType]

    def _ring(self, title: str) -> None:
        now = fields.Datetime.now()  # pyright: ignore[reportUnknownMemberType]
        asked: Any = self.sudo()
        if not self or asked.search_count([("rang_at", ">", now - ONE_RING_WITHIN)], limit=1):
            return
        devices: Any = self.env["mail.push.device"]
        devices = devices.the_directors()
        if not devices:
            return
        # Of questions filed at the same moment, one writes this row. The others start again and see that it rings.
        self.env.cr.execute("UPDATE mail_push_device SET write_date = write_date WHERE id = %s", (devices.ids[0],))  # pyright: ignore[reportUnknownMemberType]
        first = asked[0]
        first.rang_at = now
        asker = "Launchplane" if first.create_uid.id == api.SUPERUSER_ID else first.create_uid.name
        devices.ring(title % asker, first.subject, first)

    # Every question that waits for the Director is an activity of his, so Odoo's clock counts it on every page.
    @api.model
    def _match_activities(self) -> None:
        # Of two changes to one question at the same moment, the second starts again and sees the first one's activity.
        self.env.cr.execute("UPDATE launchplane_question SET write_date = write_date WHERE id = ANY(%s)", (self.ids,))  # pyright: ignore[reportUnknownMemberType]
        director: Any = self.env["res.users"].sudo().browse(production_id(self.env, "admin")).exists()
        waiting: Any = self.sudo().search([("waiting_on", "=", "you")]) if director else self.sudo().browse()
        kept: Any = self.env["mail.activity"].sudo().search([("res_model", "=", "launchplane.question"), ("automated", "=", True)])
        right = [("user_id", "=", director.id), ("res_id", "in", waiting.ids)]
        current = kept.filtered_domain(right)
        (kept - current).unlink()
        missing = waiting.browse(set(waiting.ids) - set(current.mapped("res_id")))
        # His own day: late in the evening it's already tomorrow for a seat, and the clock leaves out tomorrow.
        today = fields.Date.context_today(director.with_context(tz=director.tz)) if director else None  # pyright: ignore[reportUnknownMemberType]
        missing.with_context(mail_activity_quick_update=True).activity_schedule(
            "mail.mail_activity_data_todo", today, user_id=director.id
        )

    def _check_replaces(self, number: object) -> None:
        decisions = records(self.env, Decision).sudo()
        older = decisions.browse(number if type(number) is int else []).exists()
        product = older["question_id"]["product_id"]
        if older["state"] not in ("decided", "retracted") or (product and not can_work_on(self.env, product.id)):
            # noinspection PyProtectedMember
            raise AccessError(self.env._("This account cannot access the requested Launchplane record."))  # pyright: ignore[reportUnknownMemberType]
        if older not in decisions._in_force():  # pyright: ignore[reportPrivateUsage]
            # noinspection PyProtectedMember
            raise UserError(self.env._("That decision is not in force. Read the decisions in force again."))  # pyright: ignore[reportUnknownMemberType]

    def _with_product(self, values: dict[str, Any]) -> dict[str, Any]:
        product = values.get("product_id")
        return values | {"product_id": product_named(self.env, product).id} if isinstance(product, str) else values

    # noinspection PyMethodOverriding
    def message_post(self, **kwargs: object) -> models.BaseModel:
        if kwargs.keys() & {"author_id", "email_from"}:
            # noinspection PyProtectedMember
            raise AccessError(self.env._("A message on a question is always from the person who sends it."))  # pyright: ignore[reportUnknownMemberType]
        if kwargs.get("message_type") != "comment" and not self.env.su:
            # noinspection PyProtectedMember
            raise AccessError(self.env._("Write on a question with a comment."))  # pyright: ignore[reportUnknownMemberType]
        post = super().message_post  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
        if kwargs.get("message_type") != "comment":
            # noinspection PyUnnecessaryCast
            return cast(models.BaseModel, post(**kwargs))
        self.ensure_one()
        self.sudo(False).check_access("read")
        body = kwargs.get("body")
        text = plain_text(body)
        pictures = kwargs.get("attachment_ids")
        if not (text.strip() or pictures):
            # noinspection PyProtectedMember
            raise UserError(self.env._("Write something first."))  # pyright: ignore[reportUnknownMemberType]
        if isinstance(body, str) and not isinstance(body, Markup):
            kwargs["body"] = plaintext2html(body)
        seat = self.env.uid == self.sudo()["create_uid"].id
        if not seat:
            _director_session(self.sudo(False).env)
        refuse_secrets(self.env, text, body if isinstance(body, str) else "")
        if seat:
            waited_on = self["waiting_on"]
            message = self._post(kwargs)
            self._ring_when_it_comes_back(waited_on)
            return message
        if pictures:
            just_uploaded(self.sudo(False).env, pictures)
            kwargs["body"] = WITH_A_PICTURE % (kwargs["body"] or "")
        text = text if text.strip() else self._only_a_picture()
        with self.env.cr.savepoint():
            message = self._post(kwargs, {*POST_FIELDS, "attachment_ids"})
            self._keep_words(message, text)
        # A seat must not take "yes, but where?" for a yes.
        # noinspection PyProtectedMember
        kind = self.env._("not a new answer") if self["current_id"] else self.env._("not an answer yet")  # pyright: ignore[reportUnknownMemberType]
        self._tell_the_session(text, kind, names_of(message))
        return message

    def _post(self, kwargs: dict[str, object], accepted: set[str] = POST_FIELDS) -> models.BaseModel:
        if extra := set(kwargs) - accepted:
            # noinspection PyProtectedMember
            refusal = self.env._("A message on a question carries only its words: %s is not accepted.", ", ".join(sorted(extra)))  # pyright: ignore[reportUnknownMemberType]
            raise AccessError(refusal)
        # Messages on a question change only here, as the sender, once the checks above pass.
        post = super(Question, self.sudo()).message_post  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
        # noinspection PyUnnecessaryCast
        message = cast(models.BaseModel, post(**kwargs))
        self._match_activities()
        self._refresh_the_chat()
        return message

    def _keep_words(self, message: models.BaseModel, text: str) -> None:
        said: datetime = message["date"]
        try:
            self._create_turn(message, text, said)
        except CarriesASecret:
            raise UserError(REFUSED_MESSAGE) from None
        except SecretScanUnavailable:
            refuse_secrets(self.env, text)

    def _create_turn(self, message: models.BaseModel, text: str, said: datetime) -> None:
        records(self.env, Turn).sudo().create(
            {
                "harness": "launchplane",
                "question_id": self.ids[0],
                "session": str(self.ids[0]),
                "entry": str(message.ids[0]),
                "text": text,
                "text_sha256": _hash(text),
                "said_at": said.replace(tzinfo=UTC).isoformat(),
                "author_id": self.env.uid,
            }
        )

    def _log(self, line: str) -> int:
        thread: Any = self.sudo()
        logged = thread._message_log(body=plaintext2html(line), author_id=self.env.user["partner_id"].id).id
        self._refresh_the_chat()
        return logged

    def _tell_the_session(self, words: str, kind: str = "", pictures: str = "") -> None:
        """A seat with a live conversation hears there what the Director did. Without one it reads the question."""

    def _refresh_the_chat(self) -> None:
        """An open chat shows this question's buttons and has to know that it changed."""

    def withdraw(self, reason: object) -> bool:
        self.ensure_one()
        self.check_access("read")
        if self.env.uid != self.sudo()["create_uid"].id:
            # noinspection PyProtectedMember
            raise AccessError(self.env._("Only the seat that asked can withdraw a question."))  # pyright: ignore[reportUnknownMemberType]
        if self["withdrawn"]:
            return True
        if self["current_id"]:
            # noinspection PyProtectedMember
            raise UserError(self.env._("This question already has an answer, so it cannot be withdrawn."))  # pyright: ignore[reportUnknownMemberType]
        if self["waiting_on"] == "seat":
            # noinspection PyProtectedMember
            raise UserError(self.env._("The Director wrote on this question. Reply to that before you withdraw it."))  # pyright: ignore[reportUnknownMemberType]
        text = reason.strip() if isinstance(reason, str) else ""
        if not text:
            # noinspection PyProtectedMember
            raise UserError(self.env._("Say in plain words why the question no longer needs an answer."))  # pyright: ignore[reportUnknownMemberType]
        refuse_secrets(self.env, text)
        # noinspection PyProtectedMember
        message = self._log(self.env._("Withdrawn: %s", text))  # pyright: ignore[reportUnknownMemberType]
        self.sudo().write({"withdrawn": text, "withdrawn_message_id": message})
        self._match_activities()
        return True

    def _notify_thread(self, message: models.BaseModel, **kwargs: object) -> list[dict[str, object]]:
        # A question is answered in Launchplane; no message on it sends an email or an inbox notice.
        return []

    def _check_can_update_message_content(self, messages: models.BaseModel) -> None:
        # noinspection PyProtectedMember
        raise UserError(self.env._("Messages on a question are kept as written. Send a new message instead."))  # pyright: ignore[reportUnknownMemberType]

    def _from_page(self, key: str) -> int | bool:
        value: object = self.env.context.get(key)  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownVariableType]
        return value if isinstance(value, int) else False

    def _make_a_withdrawal_retry(self) -> None:
        # Writing the row, not only locking it, makes a withdrawal that started earlier retry and see the answer.
        # The older decision's question is written too, so nobody changes or replaces that decision meanwhile.
        rows = [self.ids[0], *self["older_id"].sudo()["question_id"].ids]
        self.env.cr.execute("UPDATE launchplane_question SET write_date = write_date WHERE id = ANY(%s)", (rows,))  # pyright: ignore[reportUnknownMemberType]
        self.invalidate_recordset()

    def _lock_for_answer(self) -> None:
        _director_session(self.env)
        self.ensure_one()
        self.check_access("read")
        self._make_a_withdrawal_retry()
        self._refuse_replaced()
        if (self["older_id"].id or False) != self._from_page("older_id"):
            # noinspection PyProtectedMember
            raise UserError(self.env._("This changed. Reopen the question."))  # pyright: ignore[reportUnknownMemberType]
        if (self["current_id"].id or False) != self._from_page("current_id"):
            # noinspection PyProtectedMember
            raise UserError(self.env._("This changed. Reopen the question."))  # pyright: ignore[reportUnknownMemberType]
        if (self["reading_id"].id or False) != self._from_page("reading_id"):
            # noinspection PyProtectedMember
            raise UserError(self.env._("This changed. Reopen the question."))  # pyright: ignore[reportUnknownMemberType]

    def _refuse_replaced(self) -> None:
        if newer := self["replaced_by_id"].sudo():
            # noinspection PyProtectedMember
            refusal = self.env._("The answer to “%s” replaced this one. Change it there.", newer["question_id"]["subject"])  # pyright: ignore[reportUnknownMemberType]
            raise UserError(refusal)

    def _check_choice_open(self) -> None:
        # An answer stays until he chooses Change answer, or a new reading asks him again.
        if self["current_id"] and not self._from_page("changing"):
            # noinspection PyProtectedMember
            raise UserError(self.env._("This question already has an answer. Choose Change answer to replace it."))  # pyright: ignore[reportUnknownMemberType]
        if self["withdrawn"] and not self["current_id"]:
            # noinspection PyProtectedMember
            raise UserError(self.env._("Withdrawn. Write back if it still needs an answer."))  # pyright: ignore[reportUnknownMemberType]

    def action_choose(self, choice: object) -> bool:
        self._lock_for_answer()
        self._check_choice_open()
        picked = [row for row in choices_of(self["choices"]) if row.position == choice and type(choice) is int]
        if not picked:
            # noinspection PyProtectedMember
            raise UserError(self.env._("This changed. Reopen the question."))  # pyright: ignore[reportUnknownMemberType]
        records(self.env, Decision)._decide(self, picked[0].label, replaces=not picked[0].keeps)  # pyright: ignore[reportPrivateUsage]
        self._tell_the_session(picked[0].label)
        return True

    def action_confirm_reading(self) -> bool:
        self._lock_for_answer()
        reading = records(self.env, Decision).browse(self["reading_id"].ids)
        if not reading:
            # noinspection PyProtectedMember
            raise UserError(self.env._("This changed. Reopen the question."))  # pyright: ignore[reportUnknownMemberType]
        # A reading about no older decision stands by itself.
        replaces = bool(reading["replaces"]) or not reading.sudo()["overturned_id"]
        records(self.env, Decision)._decide(self, str(reading.reading), reading, replaces=replaces)  # pyright: ignore[reportPrivateUsage]
        self._tell_the_session(str(reading.reading))
        return True

    def action_write_back(self, text: object, pictures: object = None) -> bool:
        attached = {"attachment_ids": pictures} if pictures else {}
        self.message_post(body=text, message_type="comment", subtype_xmlid="mail.mt_comment", **attached)  # pyright: ignore[reportUnknownMemberType]
        return True

    def action_retract(self) -> bool:
        self._lock_for_answer()
        if not (answer := self["current_id"]):
            # noinspection PyProtectedMember
            raise UserError(self.env._("This changed. Reopen the question."))  # pyright: ignore[reportUnknownMemberType]
        reading = str(answer["reading"])
        records(self.env, Decision)._retract(self)  # pyright: ignore[reportPrivateUsage]
        # noinspection PyProtectedMember
        told = self.env._("I take back “%s”. Don't act on it. If you already have, tell me what you did.", reading)  # pyright: ignore[reportUnknownMemberType]
        self._tell_the_session(told)
        return True

    # A button writes this under his name, so it's Launchplane's wording and not his.
    def _not_quite(self) -> str:
        # noinspection PyProtectedMember
        return str(self.env._("Not quite."))  # pyright: ignore[reportUnknownMemberType]

    # A seat may say how it reads a picture, and he confirms it. Like the words above, these are not his.
    def _only_a_picture(self) -> str:
        # noinspection PyProtectedMember
        return str(self.env._(ONLY_A_PICTURE))  # pyright: ignore[reportUnknownMemberType]

    def action_not_quite(self) -> bool:
        self._lock_for_answer()
        self.message_post(body=self._not_quite(), message_type="comment", subtype_xmlid="mail.mt_comment")  # pyright: ignore[reportUnknownMemberType]
        return True


class Decision(models.Model):
    _name = "launchplane.decision"
    _description = "Director decision"
    _rec_name = "reading"

    question_id = fields.Many2one("launchplane.question", required=True, ondelete="restrict")
    reading = fields.Text("Answer", required=True)
    turn_id = fields.Many2one("launchplane.turn", "His words", groups=f"{DIRECTOR},{AGENT}", ondelete="restrict")
    state = fields.Selection(
        [("proposed", "Proposed"), ("decided", "Decided"), ("retracted", "Retracted")],  # pyright: ignore[reportArgumentType]
        required=True,
        default="proposed",
    )
    retracted_message_id = fields.Many2one("mail.message", ondelete="restrict", help="The line that says he took it back, and when.")
    confirmed_by = fields.Many2one("res.users", ondelete="restrict")
    confirmed_at = fields.Datetime()
    predecessor_id = fields.Many2one("launchplane.decision", "Replaces", ondelete="restrict")
    replaces = fields.Boolean(help="On a question that names an older decision: whether his words replace it.")
    overturned_id = fields.Many2one(
        "launchplane.decision",
        "Replaces under another question",
        ondelete="restrict",
        index="btree_not_null",
        help="Until it is confirmed: the older decision that a reading is about.",
    )
    message_id = fields.Many2one("mail.message", ondelete="restrict")
    answer_message_id = fields.Many2one(
        "mail.message", ondelete="restrict", help="On a confirmed reading: the line that says he confirmed it."
    )

    _first = models.UniqueIndex("(question_id) WHERE state = 'decided' AND predecessor_id IS NULL")
    _successor = models.UniqueIndex("(predecessor_id) WHERE state = 'decided' AND predecessor_id IS NOT NULL")

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        if any(set(values) - PROPOSAL_FIELDS for values in vals_list):
            # noinspection PyProtectedMember
            raise AccessError(self.env._("A seat submits only the question, its reading, the turn it read and whether it replaces."))  # pyright: ignore[reportUnknownMemberType]
        rows = self.browse()
        for values in vals_list:
            question, older = self._question_read(values)
            turn_id = values.get("turn_id")
            turn = self.env["launchplane.turn"].sudo().browse(turn_id if type(turn_id) is int else []).exists()
            if not turn or turn["question_id"] not in (question, question.browse()):
                # noinspection PyProtectedMember
                raise ValidationError(self.env._("Name the turn that holds the Director's words for this question."))  # pyright: ignore[reportUnknownMemberType]
            reading = str(values.get("reading") or "")
            refuse_secrets(self.env, reading)
            # noinspection PyProtectedMember
            line = self.env._("I took that as: %s", reading) + self._effect(older, replaces=values.get("replaces") is True)  # pyright: ignore[reportUnknownMemberType]
            waited_on = question["waiting_on"]
            message = question._log(line)  # pyright: ignore[reportPrivateUsage]
            proposed = values | {"state": "proposed", "message_id": message, "overturned_id": older.id}
            rows |= super(Decision, self.with_context({})).create([proposed])  # pyright: ignore[reportUnknownMemberType]
            question._match_activities()  # pyright: ignore[reportPrivateUsage]
            question._ring_when_it_comes_back(waited_on)  # pyright: ignore[reportPrivateUsage]
        return rows

    def _question_read(self, values: dict[str, Any]) -> tuple[Question, models.BaseModel]:
        question_id = values.get("question_id")
        if type(question_id) is not int:
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("Select a numbered question for the reading."))  # pyright: ignore[reportUnknownMemberType]
        question = records(self.env, Question).browse(question_id)
        question.check_access("read")
        if question.sudo()["create_uid"].id != self.env.uid:
            # noinspection PyProtectedMember
            raise AccessError(self.env._("Only the seat that asked can send a reading."))  # pyright: ignore[reportUnknownMemberType]
        question._refuse_replaced()  # pyright: ignore[reportPrivateUsage]
        older = question["older_id"].sudo()
        if ("replaces" in values) != bool(older) or type(values.get("replaces", False)) is not bool:
            # noinspection PyProtectedMember
            refusal = self.env._("Send replaces, true or false, only when the question names an older decision.")  # pyright: ignore[reportUnknownMemberType]
            raise ValidationError(refusal)
        return question, older

    # A changed answer goes back whole. Otherwise the one before it would count again without a word from him.
    def _retract(self, question: Question) -> None:
        # noinspection PyProtectedMember
        line = question._log(self.env._("Retracted: %s", question["current_id"]["reading"]))  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
        answers = self.sudo().search([("question_id", "=", question.ids[0]), ("state", "=", "decided")])
        super(Decision, answers).write({"state": "retracted", "retracted_message_id": line})
        take_back(question, answers["turn_id"])
        question._match_activities()  # pyright: ignore[reportPrivateUsage]

    def _effect(self, older: models.BaseModel, *, replaces: bool) -> str:
        if not older:
            return ""
        # noinspection PyProtectedMember
        told = self.env._("It replaces “%s”.") if replaces else self.env._("“%s” stays.")  # pyright: ignore[reportUnknownMemberType]
        return "\n" + told % older["reading"]

    def _decide(
        self,
        question: Question,
        reading: str,
        proposal: Self | None = None,
        *,
        replaces: bool = False,
        typed: Turn | None = None,
        in_the_seats_words: bool = False,
    ) -> Self:
        older = question["older_id"].sudo()
        # He may have retracted the older answer meanwhile. Then this one stands by itself.
        overturned = older or question.sudo()["replaces_id"]
        values: dict[str, object] = {
            "state": "decided",
            "reading": reading,
            "predecessor_id": question["current_id"].id or False,
            "overturned_id": overturned.id if replaces else False,
            "confirmed_by": self.env.uid,
            "confirmed_at": fields.Datetime.now(),  # pyright: ignore[reportUnknownMemberType]
        }
        # noinspection PyProtectedMember
        answered_in = {
            "claude_code": self.env._("Answered in the terminal: %s", reading),  # pyright: ignore[reportUnknownMemberType]
            "launchplane": self.env._("Answered in the chat: %s", reading),  # pyright: ignore[reportUnknownMemberType]
        }
        # noinspection PyProtectedMember
        put = self.env._("Answered. In the seat's words: %s", reading)  # pyright: ignore[reportUnknownMemberType]
        # noinspection PyProtectedMember
        told = answered_in[str(typed.harness)] if typed else self.env._("Answered: %s", reading)  # pyright: ignore[reportUnknownMemberType]
        told = put if in_the_seats_words else told
        line = told + self._effect(older, replaces=replaces)  # pyright: ignore[reportUnknownMemberType]
        answered = question._log(line)  # pyright: ignore[reportPrivateUsage]
        if proposal:
            # A confirmed reading keeps its own line, which the page needs to quote the words it read.
            super(Decision, proposal.sudo()).write(values | {"answer_message_id": answered})
            decision = proposal
        else:
            values |= {"message_id": answered, "turn_id": typed and typed.id, "question_id": question.ids[0]}
            decision = super(Decision, self.sudo().with_context({})).create(values)  # pyright: ignore[reportUnknownMemberType]
        question._match_activities()  # pyright: ignore[reportPrivateUsage]
        return decision

    # The latest answer to another question that replaced this decision. Changing that answer to one that keeps this
    # decision puts it back in force.
    def _replacement(self) -> Self:
        newer = self.search([("state", "=", "decided"), ("overturned_id", "in", self.ids)])
        return newer.filtered(lambda row: row["question_id"]["current_id"].id == row.id)[:1]

    # An answer that keeps the older decision decides nothing of its own.
    def _keeps_older(self) -> bool:
        return bool(self["question_id"]["replaces_id"]) and not self["overturned_id"]

    # What is in force now where this decision was, leaving out what the asking question's own answer replaced.
    def _standing(self, asking: Question) -> Self:
        latest = self.browse(self["question_id"]["current_id"].ids)
        if not latest and self["question_id"]["replaces_id"]:
            # He retracted it, so what it had been asked about stands in its place again.
            return self.browse(self["question_id"]["replaces_id"].ids)._standing(asking)
        newer = latest._replacement()
        if newer and newer["question_id"] != asking:
            return newer._standing(asking)
        if latest._keeps_older():
            return self.browse(latest["question_id"]["replaces_id"].ids)._standing(asking)
        return latest

    @api.model
    def _in_force(self) -> Self:
        return self.browse([row.ids[0] for row in self._last_word() if not row._keeps_older()])

    # Every answer that nothing replaced, neither on its own question nor on another.
    def _last_word(self) -> Self:
        decided = self.search([("state", "=", "decided")], order="confirmed_at desc, id desc")
        latest = decided - decided["predecessor_id"]
        standing: Self = latest - latest["overturned_id"]
        return standing

    def _answer(self) -> dict[str, object]:
        decided_at: datetime = self["confirmed_at"]
        return {
            "question": self["question_id"]["subject"],
            "answer": str(self.reading),
            "decided_at": decided_at.replace(tzinfo=UTC).isoformat(),
        }

    def _describe(self) -> dict[str, object]:
        question = self["question_id"]
        overturned = self["overturned_id"].filtered_domain([("state", "=", "decided")])
        replaced = overturned or self["predecessor_id"]
        why = question["replaces_why"] if overturned else None
        return {
            "id": self.ids[0],
            **self._answer(),
            "product": question["product_id"]["name"] or None,
            "step": question["step"] or None,
            "replaced": replaced._answer() | {"why": why} if replaced else None,
        }


def _day(decision: models.BaseModel) -> str:
    # noinspection PyStringConversionWithoutDunderMethod
    return format_datetime(decision.env, decision["confirmed_at"], tz=str(decision.env.tz), dt_format="MMM d, yyyy")


def _retracted_note(older: models.BaseModel) -> Markup | bool:
    if older["state"] != "retracted":
        return False
    asked = Markup("“%s”, your answer of %s to “%s”") % (older["reading"], _day(older), older["question_id"]["subject"])
    return _note(Markup("<strong>You retracted</strong> %s. So there is nothing left to replace or keep.") % asked)


def older_note(question: Question) -> Markup | bool:
    newer, older, answer = (question[name].sudo() for name in ("replaced_by_id", "older_id", "current_id"))
    if newer:
        link = Markup('<a href="/odoo/launchplane-needs-you/%s">%s</a>') % (newer["question_id"].id, newer["question_id"]["subject"])
        return _note(Markup("<strong>Replaced</strong> on %s by “%s”, your answer to %s") % (_day(newer), newer["reading"], link))
    if question["withdrawn"] and not answer:
        return False
    if not older:
        return _retracted_note(question["replaces_id"].sudo())
    asked = Markup("“%s”, your answer of %s to “%s”") % (older["reading"], _day(older), older["question_id"]["subject"])
    changed = Markup("<strong>What changed:</strong> %s") % inline(str(question["replaces_why"] or ""))
    if answer and not question["reading_id"]:
        if answer["overturned_id"] == older:
            back = Markup("<strong>Retract answer</strong> brings that one back.")
            return _note(Markup("<strong>This replaced</strong> %s") % asked, changed, back)
        return _note(Markup("<strong>In force:</strong> %s") % asked)
    lines = [Markup("<strong>This would replace</strong> %s") % asked]
    if words := older["turn_id"]["text"]:
        lines.append(Markup("<strong>Your words then:</strong> %s") % words)
    lines.append(Markup("<strong>Why it was asked:</strong> %s") % inline(str(older["question_id"]["why"])))
    lines.append(changed)
    if reading := question["reading_id"]:
        lines.append(
            Markup("<strong>That's right</strong> replaces it.")
            if reading["replaces"]
            else Markup("<strong>That's right</strong> keeps it.")
        )
    else:
        keeping = Markup(" or ").join(
            Markup("<strong>%s</strong>") % row.label for row in choices_of(question["choices"]) if row.keeps
        )
        lines.append(Markup("%s keeps it.") % keeping)
    return _note(*lines)


def _note(*lines: Markup) -> Markup:
    return Markup('<div class="border-start border-3 border-warning ps-3 my-3">%s</div>') % Markup("").join(
        Markup('<p class="mb-1">%s</p>') % line for line in lines
    )


class DecisionsController(http.Controller):
    # The Seat role is only for the Director's own agents, so it reads every product's decisions. A Client's agents
    # get a role of their own, and it is refused here until it is given its own products' decisions.
    @bearer_get("/decisions")
    def decisions_in_force(self) -> http.Response:
        env = cast(RoutedRequest, cast(object, http.request)).env
        if not is_seat(env):
            return json_response({"error": "Only the Director's own seats can read decisions."}, HTTPStatus.FORBIDDEN)
        # noinspection PyProtectedMember
        decisions = records(env, Decision).sudo()._in_force()  # pyright: ignore[reportPrivateUsage]
        # noinspection PyProtectedMember
        return json_response({"decisions": [decision._describe() for decision in decisions]})  # pyright: ignore[reportPrivateUsage]


capture_route = partial(http.route, auth="bearer", bearer_scope="launchplane.capture")  # pyright: ignore[reportArgumentType]


class CaptureController(http.Controller):
    @capture_route("/launchplane/turns", type="json2", methods=["POST"], save_session=False)
    def capture(self, **values: object) -> http.Response:
        incoming = cast(RoutedRequest, cast(object, http.request))
        env = incoming.env
        if "Authorization" not in incoming.httprequest.headers or not has_group(env, CAPTURE):
            return json_response({"error": "Use the scoped turn capture key."}, HTTPStatus.FORBIDDEN)
        turns = records(env, Turn).sudo()
        try:
            # noinspection PyProtectedMember
            turn, replayed = turns._capture(values)  # pyright: ignore[reportPrivateUsage]
        except ChangedTurn:
            return json_response({"error": "The captured reply or the message it answered has changed."}, HTTPStatus.CONFLICT)
        except CarriesASecret as error:
            return json_response({"error": str(error), "code": "transcript_secret"}, HTTPStatus.UNPROCESSABLE_CONTENT)
        except SecretScanUnavailable:
            return json_response(
                {"error": "The transcript could not be checked for secrets. Retry capture when the scanner is available."},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
        except ValueError:
            return json_response({"error": "The transcript entry or its source details are invalid."}, HTTPStatus.BAD_REQUEST)
        return json_response({"id": turn.id, "text_sha256": turn.text_sha256, "replayed": replayed})
