from datetime import timedelta
from typing import Any, Final
from unicodedata import category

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
# Allowing one of these would change how the session goes on working, and not only run one thing.
CHANGES_THE_SESSION: Final = {"ExitPlanMode", "EnterPlanMode"}
ANSWERS_TO_A_PRESS: Final = {"approval_decision_ack", "approval_decision_reject"}
CLOSED_ELSEWHERE: Final = {"approval_resolved", "request_user_input_resolved"}
CARD = Markup(
    '<div class="lp_prompt"><div><strong>%s</strong></div><div class="small text-muted">%s</div>%s'
    '<div class="small text-muted">%s</div></div>'
)
WORDS = Markup('<pre class="lp_prompt_words mb-1">%s</pre>')

ALLOWED, DENIED, TERMINAL, GONE = "allowed", "denied", "terminal", "gone"


# A client offers a prompt only to a server that says it can show one.
def prompts_shown_to(hello: Event) -> list[str]:
    answers = "approval_decision" in hello.capabilities
    return ["command_text", "tool_content"] if answers and not is_test_copy() and not was_started_by_an_agent(hello) else []


# What is read must be what runs, so nothing that is invisible or changes the order of the others.
def has_hidden_characters(words: str) -> bool:
    return any(category(each)[0] == "C" or category(each) in {"Zl", "Zp", "Zs"} for each in words if each not in "\n\t ")


class ToolCall(BaseModel):
    tool: str


def _tool_in(event: Event) -> str:
    if event.command_text is not None:
        return "Bash"
    try:
        return ToolCall.model_validate_json(event.content_text or "").tool if event.approval_kind == "tool" else ""
    except ValidationError:
        return ""


def _why_not_here(event: Event, words: str) -> str:
    if event.type == "request_user_input":
        return "It asks in its own question window."
    if without_secrets(f"{words}\n{event.reason or ''}") in (LEFT_OUT, UNCHECKED):
        return "It may have a secret in it, so it isn't shown here."
    if len(words) > LONGEST:
        return "It's too long to show whole."
    if has_hidden_characters(words):
        return "It has characters in it that can't be seen."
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
    words = fields.Text(help="Exactly what the session wants to run. Empty when it can't be answered here.")
    why_not_here = fields.Char(help="Why the terminal has to answer it.")
    offered_on = fields.Char(help="The connection that offered it last. It can be answered on no other.")
    answer = fields.Selection([(ALLOWED, "Allow"), (DENIED, "Don't allow")])  # pyright: ignore[reportArgumentType]
    is_sent = fields.Boolean()
    pressed_by_id = fields.Many2one("res.users", ondelete="restrict")
    pressed_at = fields.Datetime()
    outcome = fields.Selection(
        [(ALLOWED, "Allowed"), (DENIED, "Not allowed"), (TERMINAL, "Answered in the terminal"), (GONE, "The session moved on")],  # pyright: ignore[reportArgumentType]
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

    def _shown(self) -> dict[str, object]:
        is_offered = self._is_offered()
        state = self.outcome or (self.why_not_here and "elsewhere") or ("sending" if self.answer and is_offered else "")
        return {
            "id": self.ids[0],
            "state": state or ("waiting" if self._can_be_answered() else "away"),
            "note": self.why_not_here or self.note or "",
            "by": self["pressed_by_id"]["name"] or "",
            "at": f"{self.pressed_at.isoformat()}Z" if self.pressed_at else "",
        }

    # A press is the Director's, in a signed-in page on the live site. It answers the words that stood on that page.
    @api.model
    def answer_it(self, prompt: int, allow: bool, words: str) -> dict[str, object]:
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
        if not asked._can_be_answered():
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
            if not prompt.outcome:
                prompt.write({"outcome": outcome, "note": note})
                prompt._tell_the_page()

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
        here: Any = self
        was_here, run = bool(here._session_here()), (here.session, here.stream, here.epoch)
        parent: Any = super()
        begins = bool(parent._begin(hello, connection))
        if begins:
            self["runs_in"] = hello.cwd
            is_the_same_run = run[:2] == (self["session"], self["stream"])
            if run[0] and not is_the_same_run:
                self._say_who_goes_on(was_here=was_here)
            if not is_the_same_run or run[2] != self["epoch"]:
                self._open_prompts()._close(GONE)
            for prompt in self._open_prompts():
                prompt._tell_the_page()
        return begins

    # A prompt must never change its sender unseen.
    def _say_who_goes_on(self, *, was_here: bool) -> None:
        here: Any = self
        said = "Another run took over this conversation." if was_here else "A new run goes on with this conversation."
        here._show(said, is_new=False)

    def _copy(self, event: Event) -> None:
        parent: Any = super()
        parent._copy(event)
        if event.type in {"approval_request", "request_user_input"}:
            self._take_prompt(event)

    # After a broken connection the client offers what still waits once more. What was pressed before that never arrived.
    def _take_prompt(self, event: Event) -> None:
        number = event.approval_id or event.call_id
        if not number:
            return
        prompts: Any = records(self.env, SessionPrompt).sudo()
        if known := prompts.search([("line_id", "=", self.ids[0]), ("number", "=", number)]):
            if not known.outcome:
                note = "Your answer didn't reach the session. Nothing was allowed." if known.answer else known.note
                again = {"answer": False, "is_sent": False, "pressed_by_id": False, "pressed_at": False, "note": note}
                known.write(again | {"offered_on": self["connection"]})
                known._tell_the_page()
            return
        words = event.command_text or event.content_text or ""
        why_not = _why_not_here(event, words)
        new = {"line_id": self.ids[0], "number": number, "why_not_here": why_not, "offered_on": self["connection"]}
        prompt = prompts.create([new | {"words": False if why_not else words}])
        self["just_asked_id"] = False
        card = self._card(event, "" if why_not else words, is_plain=bool(why_not))
        # noinspection PyProtectedMember
        prompt.message_id = self["chat_id"]._post_from_session(self["seat_id"], card, is_new=True)
        prompt._tell_the_page()

    def _card(self, event: Event, words: str, *, is_plain: bool) -> Markup:
        who = self["chat_id"]["name"] if self["own_session"] else self["seat_id"]["name"]
        asks = f"{who} asks something" if event.type == "request_user_input" else f"{who} asks for your permission"
        place = f"In {event.cwd or self.runs_in or 'an unknown folder'}"
        said = f"It says: {event.reason}" if event.reason and not is_plain else ""
        return CARD % (asks, place, WORDS % words if words else Markup(""), said)

    def _hear(self, event: Event, connection: str) -> bool:
        parent: Any = super()
        heard = bool(parent._hear(event, connection))
        if heard and event.type in ANSWERS_TO_A_PRESS and self["connection"] == connection:
            self._settle_a_press(event)
        elif heard and event.type in CLOSED_ELSEWHERE:
            number = event.approval_id or event.call_id
            self._open_prompts(("number", "=", number))._close(TERMINAL)
        elif event.type == "session_end" and not self["session"]:
            self._open_prompts()._close(GONE)
        return heard

    def _settle_a_press(self, event: Event) -> None:
        for prompt in self._open_prompts(("is_sent", "=", True), ("number", "=", event.approval_id)):
            if event.type == "approval_decision_ack":
                prompt._close(str(prompt.answer))
            else:
                prompt.write({"pressed_by_id": False, "pressed_at": False})
                prompt._close(GONE, f"Nothing was answered from here: {event.reason or 'the session refused it.'}")

    # It is marked as sent before it goes out, so it can go out only once.
    def _next_decision(self, connection: str) -> dict[str, object] | None:
        if self["connection"] != connection or not self["session"]:
            return None
        self._wait_for_a_turn()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        pressed = self._open_prompts(("answer", "!=", False), ("is_sent", "=", False), ("offered_on", "=", connection))[:1]
        if not pressed:
            return None
        pressed.is_sent = True
        return {
            "type": "approval_decision",
            "approval_id": pressed.number,
            "session_id": self["session"],
            "session_epoch": self["epoch"],
            "decision": "approved" if pressed.answer == ALLOWED else "denied",
        }

    def _ring_for_prompt(self, number: str) -> None:
        if prompt := self._open_prompts(("number", "=", number), ("has_rung", "=", False), ("answer", "=", False)):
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
