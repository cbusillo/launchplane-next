import json
from datetime import timedelta
from hashlib import sha256
from string import ascii_letters
from typing import Any, Final
from unicodedata import normalize

from markupsafe import Markup
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from pydantic import BaseModel, ValidationError

from launchplane.instance import is_test_copy

from .decisions import is_director_session
from .people import production_id
from .requests import records
from .session_line import LEFT_OUT, UNCHECKED, Event, now, was_started_by_an_agent, without_secrets

# What the Director answers in the terminal within this time never rings.
RINGS_AFTER: Final = timedelta(seconds=20)
LONGEST: Final = 4_000
# A press goes out at once or not at all.
GOES_OUT_WITHIN: Final = timedelta(seconds=30)
PLAIN_TOO: Final = "\n\t“”—…•→✓°€£§"
# Allowing one of these would change how the session goes on working, and not only run one thing.
CHANGES_THE_SESSION: Final = {"ExitPlanMode", "EnterPlanMode"}
PROMPTS: Final = {"approval_request", "request_user_input"}
ANSWERS_TO_A_PRESS: Final = {"approval_decision_ack", "approval_decision_reject"}
CLOSED_ELSEWHERE: Final = {"approval_resolved", "request_user_input_resolved"}
CARD = Markup(
    '<div class="lp_prompt"><div><strong>%s</strong></div><div class="small text-muted">%s</div>%s'
    '<div class="small text-muted">%s</div></div>'
)
KEPT_BACK: Final = "It may have a secret in it, so it isn't shown here."
WORDS = Markup('<pre class="lp_prompt_words mb-1">%s</pre>')

ALLOWED, DENIED, TERMINAL, GONE, UNSURE = "allowed", "denied", "terminal", "gone", "unsure"
UNPRESSED: Final = {"answer": False, "is_sent": False, "pressed_by_id": False, "pressed_at": False}


# A client offers a prompt only to a server that says it can show one.
def prompts_shown_to(hello: Event) -> list[str]:
    answers = "approval_decision" in hello.capabilities
    return ["command_text", "tool_content"] if answers and not is_test_copy() and not was_started_by_an_agent(hello) else []


# What is read must be what runs. So only characters that look like nothing else, and accented letters.
def could_mislead(words: str) -> bool:
    return not all(" " <= each <= "~" or each in PLAIN_TOO or normalize("NFD", each)[0] in ascii_letters for each in words)


class ToolCall(BaseModel):
    tool: str


def _tool_in(event: Event) -> str:
    if event.command_text is not None:
        return "Bash"
    try:
        return ToolCall.model_validate_json(event.content_text or "").tool if event.approval_kind == "tool" else ""
    except ValidationError:
        return ""


def _words_of(event: Event) -> str:
    return (event.content_text if event.command_text is None else event.command_text) or ""


def _why_not_here(event: Event, words: str) -> str:
    if event.type == "request_user_input":
        return "It asks in its own question window."
    if without_secrets(f"{words}\n{event.cwd}\n{event.reason or ''}") in (LEFT_OUT, UNCHECKED):
        return KEPT_BACK
    if len(words) > LONGEST:
        return "It's too long to show whole."
    # Outside a command, line breaks arrive as signs in one long line. Nobody should allow what they can't read.
    if event.command_text is None and "\\n" in words:
        return "It has several lines in it, which are hard to read here."
    if could_mislead(words) or could_mislead(event.cwd):
        return "It has characters in it that could mislead."
    # A page drops a line break at the very start, so it would show something else.
    if not words or words[0] == "\n" or not (tool := _tool_in(event)) or tool in CHANGES_THE_SESSION:
        return "It can't be answered here."
    return ""


class SessionPrompt(models.Model):
    _name = "launchplane.session.prompt"
    _description = "What a session asks the Director to allow"

    line_id = fields.Many2one("launchplane.session.line", required=True, ondelete="cascade", index=True)
    message_id = fields.Many2one("mail.message", ondelete="cascade", index=True)
    number = fields.Char(required=True, help="The client's own number for it.")
    fingerprint = fields.Char(required=True, help="Of what was offered, also when it isn't kept.")
    words = fields.Text(help="Exactly what the session wants to run. Empty when it can't be answered here.")
    why_not_here = fields.Char(help="Why the terminal has to answer it.")
    offered_on = fields.Char(help="The connection that offered it last. It can be answered on no other.")
    offer = fields.Integer(default=1, help="Counts how often it was offered. A press counts for one offer only.")
    answer = fields.Selection([(ALLOWED, "Allow"), (DENIED, "Don't allow")])  # pyright: ignore[reportArgumentType]
    is_sent = fields.Boolean()
    pressed_by_id = fields.Many2one("res.users", ondelete="restrict")
    pressed_at = fields.Datetime()
    outcome = fields.Selection(
        [  # pyright: ignore[reportArgumentType]
            (ALLOWED, "Allowed"),
            (DENIED, "Not allowed"),
            (TERMINAL, "Answered in the terminal"),
            (GONE, "The session moved on"),
            (UNSURE, "Answered here, but never confirmed"),
        ],
        index=True,
    )
    note = fields.Char()
    has_rung = fields.Boolean()

    _one_for_each_number = models.UniqueIndex("(line_id, number)")

    def _is_offered(self) -> bool:
        line: Any = self["line_id"]
        return bool(line._session_here() and self.offered_on == line.connection)

    def _can_be_answered(self) -> bool:
        is_offered = self._is_offered()
        return bool(is_offered and not (self.outcome or self.answer or self.why_not_here or is_test_copy()))

    def _state(self) -> str:
        if self.outcome:
            return str(self.outcome)
        if self.why_not_here:
            return "elsewhere"
        if not self.answer:
            return "waiting" if self._can_be_answered() else "away"
        # Once it has gone out, only the session knows what it did with it.
        return "sending" if self._is_offered() else UNSURE if self.is_sent else "away"

    def _shown(self) -> dict[str, object]:
        return {
            "id": self.ids[0],
            "offer": self.offer,
            "state": self._state(),
            "is_over": bool(self.outcome),
            "answer": self.answer or "",
            "note": self.why_not_here or self.note or "",
            "by": self["pressed_by_id"]["name"] or "",
            "at": f"{self.pressed_at.isoformat()}Z" if self.pressed_at else "",
        }

    # The page asks again while something is open, so it never goes on showing buttons for what no longer waits.
    @api.model
    @api.readonly
    def how_it_stands(self, message: int) -> dict[str, object] | bool:
        if self.env.uid != production_id(self.env, "admin") or not is_director_session(self.env):
            return False
        prompt: Any = self.sudo().search([("message_id", "=", message)]) if type(message) is int else self.browse()
        return prompt._shown() if prompt else False

    # A press is the Director's, in a signed-in page on the live site. It answers the words that stood on that page.
    @api.model
    def answer_it(self, prompt: int, offer: int, allow: bool, words: str) -> dict[str, object]:
        env = self.env
        if env.uid != production_id(env, "admin") or not is_director_session(env) or is_test_copy():
            # noinspection PyProtectedMember
            raise AccessError(env._("Only the Director, signed in on the live site, can answer this."))  # pyright: ignore[reportUnknownMemberType]
        asked: Any = self.sudo().browse(prompt).exists() if type(prompt) is int else self.sudo().browse()
        if not asked or type(allow) is not bool:
            # noinspection PyProtectedMember
            raise UserError(env._("Nothing was answered: there is no such prompt."))  # pyright: ignore[reportUnknownMemberType]
        line = asked.line_id
        line._wait_for_a_turn()
        asked.invalidate_recordset()
        line.invalidate_recordset()
        if asked.offer != offer or not asked._can_be_answered():
            # noinspection PyProtectedMember
            raise UserError(env._("Nothing was answered: this prompt doesn't wait here any more."))  # pyright: ignore[reportUnknownMemberType]
        if words != asked.words:
            # noinspection PyProtectedMember
            raise UserError(env._("Nothing was answered: the page doesn't show what the session asks. Reload it."))  # pyright: ignore[reportUnknownMemberType]
        pressed = {"pressed_by_id": env.uid, "pressed_at": now(), "note": False}
        asked.write(pressed | {"answer": ALLOWED if allow else DENIED, "is_sent": False})
        line._tell()
        asked._tell_the_page()
        return asked._shown()

    def _close(self, outcome: str, note: str = "") -> None:
        for prompt in self:
            if prompt.outcome:
                continue
            # Once it has gone out, only the session knows what it did with it.
            became = UNSURE if outcome == GONE and prompt.is_sent else outcome
            prompt.write(({} if became in {ALLOWED, DENIED, UNSURE} else UNPRESSED) | {"outcome": became, "note": note})
            prompt._tell_the_page()

    def _void(self, note: str) -> None:
        self.write(UNPRESSED | {"note": note})
        self._tell_the_page()

    def _tell_the_page(self) -> None:
        here: Any = self
        told: dict[str, object] = {"message": here.message_id.id or 0, "prompt": self._shown()}
        here.line_id._director().partner_id._bus_send("launchplane.prompt", told)


class SessionPrompts(models.Model):
    _name = "launchplane.session.line"
    _inherit = "launchplane.session.line"

    runs_in = fields.Char(help="The folder in which the session began.")

    def _open_prompts(self, *also: tuple[str, str, object]) -> Any:  # noqa: ANN401
        still_open: Any = [("line_id", "=", self.ids[0]), ("outcome", "=", False), *also]
        return records(self.env, SessionPrompt).sudo().search(still_open, order="id")

    def _begin(self, hello: Event, connection: str) -> bool:
        run = (self["session"], self["stream"], self["epoch"])
        parent: Any = super()
        begins = bool(parent._begin(hello, connection))
        if begins:
            self["runs_in"] = hello.cwd
            if run != (self["session"], self["stream"], self["epoch"]):
                self._open_prompts()._close(GONE)
            self._tell_the_pages()
        return begins

    def _tell_the_pages(self) -> None:
        for prompt in self._open_prompts():
            prompt._tell_the_page()

    # Nothing can be answered on a connection that is over, and the page shows it at once.
    def _hung_up(self, connection: str) -> None:
        self._wait_for_a_turn()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if self["connection"] == connection:
            self["connection"] = False
            self._tell_the_pages()

    def _copy(self, event: Event) -> None:
        parent: Any = super()
        parent._copy(event)
        if event.type in PROMPTS:
            self._take_prompt(event)

    # After a broken connection the client offers what still waits once more. What was pressed before that never arrived.
    def _take_prompt(self, event: Event) -> None:
        number, words = event.approval_id or event.call_id, _words_of(event)
        if not number:
            return
        offered = [event.type, event.approval_kind, event.command_text, event.content_text, event.cwd, event.reason]
        fingerprint = sha256(json.dumps(offered).encode()).hexdigest()
        prompts: Any = records(self.env, SessionPrompt).sudo()
        if known := prompts.search([("line_id", "=", self.ids[0]), ("number", "=", number)]):
            if known.fingerprint != fingerprint:
                known._close(GONE, "The session asks for something else under the same number. Look at it in the terminal.")
            elif not known.outcome and known.offered_on != self["connection"]:
                known.write({"offered_on": self["connection"], "offer": known.offer + 1})
                known._void("Your answer didn't reach the session. Nothing was allowed." if known.answer else known.note)
            return
        why_not = _why_not_here(event, words)
        new = {"line_id": self.ids[0], "number": number, "fingerprint": fingerprint, "offered_on": self["connection"]}
        prompt = prompts.create([new | {"why_not_here": why_not, "words": False if why_not else words}])
        self["just_asked_id"] = False
        card = self._card(event, "" if why_not else words, why_not)
        # noinspection PyProtectedMember
        prompt.message_id = self["chat_id"]._post_from_session(self["seat_id"], card, is_new=True)
        prompt._tell_the_page()

    def _card(self, event: Event, words: str, why_not: str) -> Markup:
        who = self["chat_id"]["name"] if self["own_session"] else self["seat_id"]["name"]
        asks = f"{who} asks something" if event.type == "request_user_input" else f"{who} asks for your permission"
        # Only for a shell command does the client say where it runs now.
        where = event.cwd or self.runs_in or ""
        if not where or why_not == KEPT_BACK or could_mislead(where):
            place = "Look in the terminal for its folder."
        else:
            place = f"In {where}" if event.cwd else f"The session began in {where}"
        said = f"The session says: {event.reason}" if event.reason and not why_not and not could_mislead(event.reason) else ""
        return CARD % (asks, place, WORDS % words if words else Markup(""), said)

    def _hear(self, event: Event, connection: str) -> bool:
        # An earlier connection may still add its last lines, but what it offered is offered again on this one.
        if event.type in PROMPTS and self["connection"] != connection:
            return bool(self._is_from_its_session(event))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownArgumentType]
        parent: Any = super()
        heard = bool(parent._hear(event, connection))
        if heard and event.type in ANSWERS_TO_A_PRESS:
            self._settle_a_press(event, connection)
        elif heard and event.type in CLOSED_ELSEWHERE:
            self._open_prompts(("number", "=", event.approval_id or event.call_id))._close(TERMINAL)
        elif event.type == "session_end" and not self["session"]:
            self._open_prompts()._close(GONE)
        return heard

    # Only the connection that carried the press can say what became of it, also after a newer one has begun.
    def _settle_a_press(self, event: Event, connection: str) -> None:
        pressed = [("is_sent", "=", True), ("number", "=", event.approval_id), ("offered_on", "=", connection)]
        for prompt in self._open_prompts(*pressed):
            if event.type == "approval_decision_ack":
                prompt._close(str(prompt.answer))
            else:
                prompt.is_sent = False
                prompt._close(GONE, f"Nothing was answered from here: {event.reason or 'the session refused it.'}")

    # It is marked as sent before it goes out, so it can go out only once.
    def _next_decision(self, connection: str) -> dict[str, object] | None:
        self._wait_for_a_turn()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if self["connection"] != connection or not self["session"]:
            return None
        for pressed in self._open_prompts(("answer", "!=", False), ("is_sent", "=", False), ("offered_on", "=", connection)):
            if pressed.pressed_at < now() - GOES_OUT_WITHIN:
                pressed._void("Your answer didn't go out in time. Nothing was allowed.")
                continue
            pressed.is_sent = True
            return {
                "type": "approval_decision",
                "approval_id": pressed.number,
                "session_id": self["session"],
                "session_epoch": self["epoch"],
                "decision": "approved" if pressed.answer == ALLOWED else "denied",
            }
        return None

    def _ring_for_prompt(self, number: str, connection: str) -> None:
        self._wait_for_a_turn()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        offered = [("number", "=", number), ("offered_on", "=", connection)]
        prompt = self._open_prompts(*offered, ("has_rung", "=", False), ("answer", "=", False))
        if prompt and prompt._is_offered():
            prompt.has_rung = True
            who = self["chat_id"]["name"] if self["own_session"] else self["seat_id"]["name"]
            devices: Any = self.env["mail.push.device"]
            devices.the_directors().ring(f"{who} asks", "It waits for your permission.", self["chat_id"])


class MessageWithPrompt(models.Model):
    _inherit = "mail.message"

    def _store_message_fields(self, res: Any, **kwargs: object) -> None:  # noqa: ANN401
        parent: Any = super()
        parent._store_message_fields(res, **kwargs)
        found: Any = records(self.env, SessionPrompt).sudo().search([("message_id", "in", self.ids)])
        shown: dict[int, dict[str, object]] = {prompt.message_id.id: prompt._shown() for prompt in found}

        def has_one(message: Any) -> bool:  # noqa: ANN401
            return message.id in shown

        def prompt_of(message: Any) -> dict[str, object]:  # noqa: ANN401
            return shown[message.id]

        res.attr("session_prompt", prompt_of, predicate=has_one)
