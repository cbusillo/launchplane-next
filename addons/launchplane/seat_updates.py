from typing import Any, Final, cast

from markupsafe import Markup
from odoo import fields, models

from .decisions import is_director_session
from .headline import headline_of, opens_in_bold
from .requests import records
from .session_line import COMMAND, FINISHED, FROM_ANOTHER_SESSION, Event, SessionMessage, without_secrets
from .session_markdown import formatted

DIRECTOR, UNKNOWN, OTHER, TIMER = "director", "unknown", "other", "timer"
# Who counts when several start or join one turn.
RANKS: Final = {DIRECTOR: 2, UNKNOWN: 1, OTHER: 0}
FOLDED = '<div class="lp_formatted lp_update'
QUIET = f"{FOLDED} lp_quiet"
SHOWN_AT_ONCE = 30


# The Director reads in the chat what answers him. What nobody asked for stands in the card above the box.
def folds(started_by: str, *, owes_a_result: bool) -> bool:
    return started_by in (OTHER, TIMER) and not owes_a_result


def who_typed(event: Event) -> str:
    if event.typed_by == "human":
        return DIRECTOR
    comes_from_another = (event.message or "").lstrip().startswith(FROM_ANOTHER_SESSION)
    return OTHER if event.typed_by or comes_from_another else UNKNOWN


class SeatUpdates(models.Model):
    _name = "launchplane.session.line"
    _inherit = "launchplane.session.line"

    turn_started_by = fields.Selection(
        [(DIRECTOR, "The Director"), (UNKNOWN, "Not known"), (OTHER, "Somebody else")],  # pyright: ignore[reportArgumentType]
        help="Who started or joined the turn that runs. A turn stopped in the terminal isn't reported, so it seems to run on.",
    )
    owes_a_result = fields.Boolean(
        help="The first news after an answer to the Director stays in the chat: it's often what the seat promised."
    )
    updates_seen_id = fields.Integer(help="The newest update the Director had in front of him.")

    def _begin(self, hello: Event, connection: str) -> bool:
        before = self["session"]
        parent: Any = super()
        begins = bool(parent._begin(hello, connection))
        if begins and before != self["session"]:
            self.turn_started_by = False
        return begins

    def _copy(self, event: Event) -> None:
        if event.type == "user_message":
            self._start_a_turn(who_typed(event))
        parent: Any = super()
        parent._copy(event)
        if event.type == "turn_complete":
            self.turn_started_by = False
            self._tell_the_card()

    def _settle(self, event: Event, connection: str) -> None:
        parent: Any = super()
        waiting = cast(SessionMessage, parent._first_waiting())
        parent._settle(event, connection)
        if event.type == "command_ack":
            mine = (event.command_id or "").startswith(COMMAND)
            if not mine or (waiting and not waiting.exists()):
                self._start_a_turn(DIRECTOR if mine else OTHER)

    def _start_a_turn(self, by: str) -> None:
        running = str(self.turn_started_by or "")
        if not running or RANKS[by] > RANKS[running]:
            self.turn_started_by = by
        self._tell_the_card()

    def _show_a_prompt(self, event: Event, text: str) -> None:
        # What a job or another program put in is no part of the conversation.
        if who_typed(event) != OTHER:
            parent: Any = super()
            parent._show_a_prompt(event, text)

    def _show_finished(self, answer: str) -> None:
        # The client announces every turn but one that the seat's own timer starts.
        started_by = str(self.turn_started_by or TIMER)
        shown = formatted(without_secrets(answer))
        is_quiet = started_by == TIMER and not opens_in_bold(shown)
        if folds(started_by, owes_a_result=bool(self.owes_a_result) and not is_quiet):
            folded = Markup(str(shown).replace(FINISHED, QUIET if is_quiet else FOLDED, 1))  # noqa: S704
            # Odoo never counts this kind of message as unread.
            self._show_body(folded, kind="notification")  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
            return
        self.owes_a_result = started_by == DIRECTOR
        self._show_body(shown)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]

    def _tell_the_card(self) -> None:
        # noinspection PyProtectedMember
        self._director()["partner_id"]._bus_send("launchplane.updates", {"seat": self["seat_id"].id})  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]


class ChatWithACard(models.Model):
    _name = "discuss.channel"
    _inherit = "discuss.channel"

    def _seat_for_the_director(self) -> SeatUpdates:
        # noinspection PyProtectedMember
        line = self._line() if is_director_session(self.env) else False  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
        return cast(SeatUpdates, line or records(self.env, SeatUpdates).sudo().browse())

    def seat_updates(self) -> dict[str, object]:
        self.ensure_one()
        if not (line := self._seat_for_the_director()):
            return {"works": False, "updates": []}
        # noinspection PyProtectedMember
        folded: Any = [*line._in_the_chat(line["seat_id"]), ("body", "=like", f"{FOLDED}%")]  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue, reportUnknownMemberType]
        found: Any = self.env["mail.message"].sudo().search(folded, order="id desc", limit=SHOWN_AT_ONCE)
        # noinspection PyProtectedMember
        is_here = bool(line._session_here())  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownArgumentType]
        return {
            "works": bool(line.turn_started_by) and is_here,
            "updates": [
                {
                    "id": message.id,
                    "at": f"{message['date'].isoformat()}Z",
                    "headline": headline_of(message["body"]),
                    "body": str(message["body"]),
                    "is_new": message.id > line.updates_seen_id,
                    "is_quiet": str(message["body"]).startswith(QUIET),
                }
                for message in found
            ],
        }

    def see_seat_updates(self, newest: int) -> bool:
        self.ensure_one()
        line = self._seat_for_the_director()
        if line and newest > line.updates_seen_id:
            line.updates_seen_id = newest
        return True
