from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from http import HTTPStatus
from typing import Any, Literal, Self, cast

from odoo import api, fields, http, models
from odoo.exceptions import AccessError, UserError, ValidationError
from pydantic import BaseModel, ConfigDict, Field

from launchplane.record import CarriesASecret
from launchplane.secret_scan import REFUSED_TRANSCRIPT, SecretScanUnavailable, transcript_matches

from .controllers import RoutedRequest, json_response
from .people import has_group
from .requests import records

DIRECTOR = "launchplane.group_director"
CAPTURE = "launchplane.group_turn_capture"
QUESTION_FIELDS = {"subject", "recommendation", "product_id", "step"}
PROPOSAL_FIELDS = {"reading", "alternatives", "ambiguous"}


def is_director_session(env: api.Environment) -> bool:
    if http.request and not env.su:
        incoming = cast(RoutedRequest, cast(object, http.request))
        return incoming.session.uid == env.uid and "Authorization" not in incoming.httprequest.headers and has_group(env, DIRECTOR)
    return False


def _director_session(env: api.Environment) -> None:
    if is_director_session(env):
        return
    # noinspection PyProtectedMember
    raise AccessError(env._("Only the Director can answer or confirm a decision in a signed-in session."))  # pyright: ignore[reportUnknownMemberType]


def _open(record: models.BaseModel, *, target: str = "current") -> dict[str, Any]:
    # noinspection PyProtectedMember
    return {
        "type": "ir.actions.act_window",
        "res_model": record._name,  # pyright: ignore[reportPrivateUsage]
        "res_id": record.id,
        "views": [(False, "form")],
        "target": target,
    }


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


class Question(models.Model):
    _name = "launchplane.question"
    _description = "Question for the Director"
    _rec_name = "subject"

    subject = fields.Char(required=True)
    recommendation = fields.Text(required=True, groups=f"{DIRECTOR},launchplane.group_agent")
    product_id = fields.Many2one("launchplane.product", ondelete="restrict")
    step = fields.Char()
    decision_ids = fields.One2many("launchplane.decision", "question_id")
    current_id = fields.Many2one("launchplane.decision", compute="_compute_current", ondelete="restrict")

    _scope = models.Constraint(
        "CHECK ((product_id IS NOT NULL) <> (step IS NOT NULL AND btrim(step) <> ''))",
        "Link the question to one product or one step.",
    )

    @api.depends("decision_ids.state", "decision_ids.successor_ids.state")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    @api.depends_context("uid")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_current(self) -> None:
        for question in self:
            decisions = records(self.env, Decision).browse(question["decision_ids"].ids)
            question["current_id"] = next((row for row in decisions if row.status == "decided"), False)

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        if any(set(values) - QUESTION_FIELDS for values in vals_list):
            # noinspection PyProtectedMember
            raise AccessError(self.env._("Only the question, recommendation and scope can be submitted."))  # pyright: ignore[reportUnknownMemberType]
        return super(Question, self.with_context({})).create(vals_list)  # pyright: ignore[reportUnknownMemberType]

    def action_open_answer(self) -> dict[str, Any]:
        _director_session(self.env)
        self.ensure_one()
        self.check_access("read")
        wizard = records(self.env, Answer).create({"question_id": self.id, "current_id": self["current_id"].id})
        # noinspection PyProtectedMember
        title = self.env._("Answer question %s", self.id)  # pyright: ignore[reportUnknownMemberType]
        return _open(wizard, target="new") | {"name": title}

    def action_answer(self, answer: object) -> dict[str, Any]:
        _director_session(self.env)
        return _open(self._answer(answer, None))

    def action_change_answer(self, answer: object, current_id: int) -> dict[str, Any]:
        _director_session(self.env)
        if not current_id:
            # noinspection PyProtectedMember
            raise UserError(self.env._("Select the decision being changed."))  # pyright: ignore[reportUnknownMemberType]
        return _open(self._answer(answer, current_id))

    def _check_current(self, current_id: int | None) -> None:
        self.ensure_one()
        self.check_access("read")
        self.env.cr.execute("SELECT id FROM launchplane_question WHERE id = %s FOR NO KEY UPDATE", (self.id,))  # pyright: ignore[reportUnknownMemberType]
        self.invalidate_recordset(["current_id", "decision_ids"])
        if (self["current_id"].id or None) != current_id:
            # noinspection PyProtectedMember
            raise UserError(self.env._("The current decision changed. Reopen the question before answering."))  # pyright: ignore[reportUnknownMemberType]

    def _answer(self, answer: object, current_id: int | None) -> models.BaseModel:
        self._check_current(current_id)
        if not isinstance(answer, str) or not answer.strip() or "\0" in answer:
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("Enter an answer as plain text."))  # pyright: ignore[reportUnknownMemberType]
        try:
            turn = (
                records(self.env, Turn)
                .sudo()
                .create(
                    {
                        "harness": "launchplane",
                        "session": str(self.id),
                        "entry": str(current_id or "first"),
                        "text": answer,
                        "text_sha256": _hash(answer),
                        "said_at": datetime.now(UTC).isoformat(),
                        "author_id": self.env.uid,
                        "answered_entry": str(self.id),
                        "answered_text": f"{self.subject}\n\n{self.recommendation}",
                    }
                )
            )
        except CarriesASecret as error:
            raise UserError(str(error)) from None
        except SecretScanUnavailable:
            # noinspection PyProtectedMember
            message = self.env._("The transcript could not be checked for secrets. Retry when the scanner is available.")  # pyright: ignore[reportUnknownMemberType]
            raise UserError(message) from None
        # noinspection PyProtectedMember
        return records(self.env, Decision)._new_answer(self.ids[0], turn.ids[0], len(answer), current_id)  # pyright: ignore[reportPrivateUsage]


class Decision(models.Model):
    _name = "launchplane.decision"
    _description = "Director decision"
    _rec_name = "question_id"

    question_id = fields.Many2one("launchplane.question", required=True, ondelete="restrict")
    reading = fields.Text()
    alternatives = fields.Text(groups=f"{DIRECTOR},launchplane.group_agent")
    ambiguous = fields.Boolean()
    state = fields.Selection([("proposed", "Proposed"), ("decided", "Decided")], required=True, default="proposed")  # pyright: ignore[reportArgumentType]
    confirmed_by = fields.Many2one("res.users", ondelete="restrict")
    confirmed_at = fields.Datetime()
    predecessor_id = fields.Many2one("launchplane.decision", ondelete="restrict")
    successor_ids = fields.One2many("launchplane.decision", "predecessor_id")
    successor_id = fields.Many2one("launchplane.decision", "Replaced by", compute="_compute_status", ondelete="restrict")
    status = fields.Selection(
        [("proposed", "Proposed"), ("needs_confirming", "Needs confirming"), ("decided", "Decided"), ("replaced", "Replaced")],  # pyright: ignore[reportArgumentType]
        compute="_compute_status",
    )
    turn_id = fields.Many2one("launchplane.turn", groups=DIRECTOR, ondelete="restrict")
    span_start = fields.Integer(groups=DIRECTOR)
    span_end = fields.Integer(groups=DIRECTOR)
    quote = fields.Text(compute="_compute_quote", groups=DIRECTOR)
    proposal_version = fields.Char(compute="_compute_version", groups=DIRECTOR)

    _first = models.UniqueIndex("(question_id) WHERE state = 'decided' AND predecessor_id IS NULL")
    _successor = models.UniqueIndex("(predecessor_id) WHERE state = 'decided' AND predecessor_id IS NOT NULL")

    @api.depends("state", "ambiguous", "successor_ids.state")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    @api.depends_context("uid")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_status(self) -> None:
        for row in self:
            successors = self.browse(row["successor_ids"].ids)
            successor = next((next_row for next_row in successors if next_row.state == "decided"), False)
            row["successor_id"] = successor
            if row.state == "decided":
                row.status = "replaced" if successor else "decided"
            else:
                row.status = "needs_confirming" if row.ambiguous else "proposed"

    @api.depends("turn_id", "span_start", "span_end")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_quote(self) -> None:
        for row in self:
            row.quote = str(row["turn_id"]["text"])[row.span_start : row.span_end] if row["turn_id"] else False

    @api.depends("reading", "alternatives", "ambiguous")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_version(self) -> None:
        for row in self:
            row.proposal_version = _hash(repr((row.reading, row.alternatives, row.ambiguous)))

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        if any(set(values) - (PROPOSAL_FIELDS | {"question_id"}) for values in vals_list):
            # noinspection PyProtectedMember
            raise AccessError(self.env._("Only the question and proposed reading can be submitted."))  # pyright: ignore[reportUnknownMemberType]
        question_ids = [values.get("question_id") for values in vals_list]
        if not all(type(question_id) is int for question_id in question_ids):
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("Select a numbered question for the proposal."))  # pyright: ignore[reportUnknownMemberType]
        questions = records(self.env, Question).browse(cast(list[int], question_ids))
        questions.check_access("read")
        return super(Decision, self.with_context({})).create([values | {"state": "proposed"} for values in vals_list])  # pyright: ignore[reportUnknownMemberType]

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        self.check_access("write")
        if set(vals) - PROPOSAL_FIELDS or any(row.state != "proposed" or row["create_uid"].id != self.env.uid for row in self):
            # noinspection PyProtectedMember
            raise AccessError(self.env._("Only the author can edit their proposed reading."))  # pyright: ignore[reportUnknownMemberType]
        return super().write(vals)

    def _decision_values(self, turn_id: int, start: int, end: int, current_id: int | None) -> dict[str, Any]:
        return {
            "state": "decided",
            "turn_id": turn_id,
            "span_start": start,
            "span_end": end,
            "predecessor_id": current_id or False,
            "confirmed_by": self.env.uid,
            "confirmed_at": fields.Datetime.now(),  # pyright: ignore[reportUnknownMemberType]
        }

    def _new_answer(self, question_id: int, turn_id: int, end: int, current_id: int | None) -> models.BaseModel:
        values = self._decision_values(turn_id, 0, end, current_id)
        return super(Decision, self.sudo().with_context({})).create(values | {"question_id": question_id})  # pyright: ignore[reportUnknownMemberType]

    def action_open_confirm(self) -> dict[str, Any]:
        _director_session(self.env)
        self.ensure_one()
        self.check_access("read")
        wizard = records(self.env, Answer).create(
            {
                "question_id": self["question_id"].id,
                "proposal_id": self.id,
                "current_id": self["question_id"]["current_id"].id,
                "version": self.proposal_version,
            }
        )
        return _open(wizard, target="new")

    def action_confirm(self, turn_id: int, start: int, end: int, version: str, current_id: int | None = None) -> dict[str, Any]:
        _director_session(self.env)
        self.ensure_one()
        self.check_access("read")
        # noinspection PyProtectedMember
        records(self.env, Question).browse(self["question_id"].ids)._check_current(current_id)  # pyright: ignore[reportPrivateUsage]
        if self.state != "proposed" or version != self.proposal_version:
            # noinspection PyProtectedMember
            raise UserError(self.env._("The proposal changed. Reopen it before confirming the reading."))  # pyright: ignore[reportUnknownMemberType]
        turn = self.env["launchplane.turn"].browse(turn_id).exists()
        if not turn or not 0 <= start < end <= len(str(turn["text"])) or not str(turn["text"])[start:end].strip():
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("Select a non-empty span of the captured turn in Unicode code points."))  # pyright: ignore[reportUnknownMemberType]
        super(Decision, self.sudo()).write(self._decision_values(turn_id, start, end, current_id))
        return _open(self)


class Answer(models.TransientModel):
    _name = "launchplane.answer"
    _description = "Answer a question"

    question_id = fields.Many2one("launchplane.question", required=True, ondelete="restrict")
    question_number = fields.Integer(related="question_id.id", compute_sudo=False)
    product_id = fields.Many2one(related="question_id.product_id", compute_sudo=False)
    step = fields.Char(related="question_id.step", compute_sudo=False)
    recommendation = fields.Text(related="question_id.recommendation", compute_sudo=False, groups=DIRECTOR)
    current_id = fields.Many2one("launchplane.decision", ondelete="restrict")
    proposal_id = fields.Many2one("launchplane.decision", ondelete="restrict")
    version = fields.Char()
    answer = fields.Char(trim=False)
    reading = fields.Text(related="proposal_id.reading")
    alternatives = fields.Text(related="proposal_id.alternatives", groups=DIRECTOR)
    turn_id = fields.Many2one("launchplane.turn", groups=DIRECTOR, ondelete="restrict")
    source = fields.Text(related="turn_id.text", groups=DIRECTOR)
    context_text = fields.Text(related="turn_id.answered_text", groups=DIRECTOR)
    span_start = fields.Integer(groups=DIRECTOR)
    span_end = fields.Integer(groups=DIRECTOR)
    preview = fields.Text(compute="_compute_preview", groups=DIRECTOR)

    @api.onchange("turn_id")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _clear_span(self) -> None:
        for row in self:
            row.span_start = 0
            row.span_end = 0

    @api.depends("source", "span_start", "span_end")  # pyright: ignore[reportUntypedFunctionDecorator, reportUnknownMemberType]
    def _compute_preview(self) -> None:
        for row in self:
            row.preview = str(row.source)[row.span_start : row.span_end] if row.source else False

    def action_save(self) -> dict[str, Any]:
        _director_session(self.env)
        self.ensure_one()
        question = records(self.env, Question).browse(self["question_id"].ids)
        current_id: int | None = self["current_id"].id or None
        if self["proposal_id"]:
            proposal = records(self.env, Decision).browse(self["proposal_id"].ids)
            version = self.version
            if not self["turn_id"] or not isinstance(version, str) or not version:
                # noinspection PyProtectedMember
                raise ValidationError(self.env._("Select the captured turn and reopen any stale proposal."))  # pyright: ignore[reportUnknownMemberType]
            return proposal.action_confirm(self["turn_id"].id, self.span_start, self.span_end, version, current_id)
        if current_id:
            return question.action_change_answer(self.answer, current_id)
        return question.action_answer(self.answer)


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
