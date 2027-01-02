import re
from typing import Any, Final, cast

from markupsafe import Markup
from odoo import fields, models

from .assistant_waits import FROM_LAUNCHPLANE
from .decisions import is_director_session
from .headline import headline_of, opens_in_bold
from .people import production_id
from .requests import records
from .session_line import COMMAND, FINISHED, FROM_ANOTHER_SESSION, Event

DIRECTOR, UNKNOWN, OTHER, TIMER = "director", "unknown", "other", "timer"
# Who counts when several start or join one turn.
RANKS: Final = {DIRECTOR: 2, UNKNOWN: 1, OTHER: 0}
FOLDED = '<div class="lp_formatted lp_update'
QUIET = f"{FOLDED} lp_quiet"
# A program that knows this sign tells its session to begin with it what changes nothing for the Director.
ROUTINE: Final = "routine"
SIGN: Final = re.compile(r"\s*(?:\*\*routine:\*\*\s+|(\*\*)?routine:\s+)(?=\S)", re.IGNORECASE)
SHOWN_AT_ONCE = 50
IS_NEWS: Final = ("body", "not =like", f"{QUIET}%")
IS_QUIET: Final = ("body", "=like", f"{QUIET}%")


# The Director reads in the chat what answers him. What nobody asked for stands in the card above the box.
def folds(started_by: str, *, owes_a_result: bool) -> bool:
    return started_by in (OTHER, TIMER) and not owes_a_result


def without_the_sign(text: str) -> str:
    return SIGN.sub(r"\1", text, count=1) if SIGN.match(text) else text


def who_typed(event: Event) -> str:
    if event.typed_by == "human":
        return DIRECTOR
    message = event.message or ""
    is_known = event.typed_by or message.lstrip().startswith(FROM_ANOTHER_SESSION) or FROM_LAUNCHPLANE in message
    return OTHER if is_known else UNKNOWN


class SeatUpdates(models.Model):
    _name = "launchplane.session.line"
    _inherit = "launchplane.session.line"

    turn_started_by = fields.Selection(
        [(DIRECTOR, "The Director"), (UNKNOWN, "Not known"), (OTHER, "Somebody else")],  # pyright: ignore[reportArgumentType]
        help="Who started or joined the turn that runs. A turn stopped in the terminal isn't reported, so it seems to run on.",
    )
    knows_the_sign = fields.Boolean(help="Its program asks for a sign on what is routine. Everything else stays in the chat.")
    owes_a_result = fields.Boolean(
        help="The first news after an answer to the Director stays in the chat: it's often what the seat promised."
    )
    updates_seen_id = fields.Integer(help="Everything up to this update counts as read.")
    updates_read_ids = fields.Many2many("mail.message", "launchplane_read_update", help="What the Director opened after that.")

    def _begin(self, hello: Event, connection: str) -> bool:
        session, epoch = self["session"], self["epoch"]
        parent: Any = super()
        begins = bool(parent._begin(hello, connection))
        if begins and self.knows_the_sign != (ROUTINE in hello.client_features):
            self.knows_the_sign = ROUTINE in hello.client_features
        if begins and session != self["session"]:
            self.write({"turn_started_by": False, "owes_a_result": False})
        elif begins and epoch != self["epoch"] and self.turn_started_by:
            # A new run of the client can't tell whether that turn still runs.
            self.turn_started_by = UNKNOWN
        return begins

    def _copy(self, event: Event) -> None:
        if event.type == "user_message":
            self._start_a_turn(who_typed(event))
        said = event.assistant_message or ""
        is_routine = bool(event.is_by_nobody and SIGN.match(said)) and folds(self._who_started_it(), owes_a_result=False)
        if is_routine:
            event = event.model_copy(update={"assistant_message": without_the_sign(said)})
        line: Any = self
        parent: Any = super(SeatUpdates, line.with_context(launchplane_is_routine=True) if is_routine else line)
        parent._copy(event)
        if event.type == "turn_complete":
            self.turn_started_by = False
            self._tell_the_card()

    # The session has the message, whichever connection says so.
    def _settle(self, event: Event, connection: str) -> None:
        parent: Any = super()
        parent._settle(event, connection)
        if event.type == "command_ack":
            self._start_a_turn(DIRECTOR if (event.command_id or "").startswith(COMMAND) else OTHER)

    def _say_it_was_not_copied(self, event: Event) -> bool:
        parent: Any = super()
        if event.type == "user_message" and self._is_from_its_session(event):  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
            self._start_a_turn(who_typed(event))
        return bool(parent._say_it_was_not_copied(event))

    # The client announces every turn but one that the seat's own timer starts. While a message of the Director's is on its
    # way, such a turn may as well be the one that answers it.
    def _who_started_it(self) -> str:
        if self.turn_started_by:
            return str(self.turn_started_by)
        return UNKNOWN if self._first_waiting() else TIMER  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]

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

    def _brings_pictures(self) -> bool:
        return False

    def _show_finished(self, answer: str) -> None:
        started_by = self._who_started_it()
        if self.knows_the_sign:
            line: Any = self
            is_routine = bool(line.env.context.get("launchplane_is_routine"))
            if not is_routine:
                self.owes_a_result = started_by == DIRECTOR
            self._show_or_fold(answer, is_routine=is_routine)
            return
        shown = cast(Markup, self._formatted(answer))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        is_quiet = started_by == TIMER and not opens_in_bold(shown) and not self._brings_pictures()
        if folds(started_by, owes_a_result=bool(self.owes_a_result) and not is_quiet):
            folded = Markup(str(shown).replace(FINISHED, QUIET if is_quiet else FOLDED, 1))  # noqa: S704
            # Odoo never counts this kind of message as unread.
            self._show_body(folded, is_new=False, kind="notification")  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
            return
        self.owes_a_result = started_by == DIRECTOR
        self._show_body(shown)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]

    def _show_or_fold(self, said: str, *, is_routine: bool) -> None:
        shown = cast(Markup, self._formatted(said))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if is_routine and not self._brings_pictures():
            shown = Markup(str(shown).replace(FINISHED, FOLDED, 1))  # noqa: S704
            self._show_body(shown, is_new=False, kind="notification")  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        else:
            self._show_body(shown)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]

    # In the terminal the folded question is the last one asked, in the chat it isn't. So a plain choice settles neither.
    def _note_what_it_asks(self, text: str) -> None:
        before = self["just_asked_id"]
        parent: Any = super()
        parent._note_what_it_asks(without_the_sign(text))
        newest = self["chat_id"]["message_ids"][:1]
        if self["just_asked_id"] != before and str(newest["body"]).startswith(FOLDED):
            self["just_asked_id"] = False

    def _tell_the_card(self) -> None:
        # noinspection PyProtectedMember
        self._director()["partner_id"]._bus_send("launchplane.updates", {"seat": self["seat_id"].id})  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]


class ChatWithACard(models.Model):
    _name = "discuss.channel"
    _inherit = "discuss.channel"

    def _seat_for_the_director(self) -> SeatUpdates:
        nobody = records(self.env, SeatUpdates).sudo().browse()
        if self.env.uid != production_id(self.env, "admin") or not is_director_session(self.env):
            return nobody
        # noinspection PyProtectedMember
        return cast(SeatUpdates, self._line())  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]

    def _folded(self, line: SeatUpdates, *also: tuple[str, str, object]) -> list[tuple[str, str, object]]:
        # noinspection PyProtectedMember
        return [*line._in_the_chat(line["seat_id"]), ("body", "=like", f"{FOLDED}%"), *also]  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]

    # What the seat did since the last thing anybody said here. Everything before that folds at its own place in the chat.
    # The page says from which message to which it has loaded the chat. It can't show any other as unread.
    def seat_updates(self, limit: int = SHOWN_AT_ONCE, loaded: tuple[int, int] = (0, 0)) -> dict[str, object]:
        self.ensure_one()
        if not (line := self._seat_for_the_director()):
            return {"works": False, "news": [], "unseen": 0, "more": False, "quiet": 0, "unread": [], "since": 0}
        messages: Any = self.env["mail.message"].sudo()
        in_here = [("model", "=", "discuss.channel"), ("res_id", "=", self.ids[0])]
        said = messages.search([*in_here, ("body", "not =like", f"{FOLDED}%")], order="id desc", limit=1).id or 0
        found = messages.search(self._folded(line, IS_NEWS, ("id", ">", said)), order="id desc", limit=limit + 1)
        shown, first, last = found[:limit], *loaded
        has_more = len(found) > limit
        since = ("id", ">", shown[-1:].id if has_more else said)
        # noinspection PyProtectedMember
        is_here = bool(line._session_here())  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownArgumentType]
        return {
            "works": bool(line.turn_started_by) and is_here,
            "news": self._told(shown, self._unread(line, ("id", "in", shown.ids))),
            "unseen": len(self._unread(line, ("id", ">", said))),
            "more": has_more,
            "since": said,
            "quiet": messages.search_count(self._folded(line, IS_QUIET, since)),
            "unread": self._unread(line, ("id", ">=", first), ("id", "<=", last)).ids,
        }

    def seat_updates_among(self, updates: list[int]) -> list[dict[str, object]]:
        self.ensure_one()
        if not (line := self._seat_for_the_director()):
            return []
        messages: Any = self.env["mail.message"].sudo()
        return self._told(
            messages.search(self._folded(line, IS_NEWS, ("id", "in", updates)), order="id"),
            self._unread(line, ("id", "in", updates)),
        )

    def _unread(self, line: SeatUpdates, *among: tuple[str, str, object]) -> Any:  # noqa: ANN401
        messages: Any = self.env["mail.message"].sudo()
        since = messages.search(self._folded(line, IS_NEWS, ("id", ">", line.updates_seen_id), *among))
        read: Any = line["updates_read_ids"]
        return since - read

    @staticmethod
    def _told(updates: Any, unread: Any) -> list[dict[str, object]]:  # noqa: ANN401
        return [
            {
                "id": update.id,
                "at": f"{update['date'].isoformat()}Z",
                "headline": headline_of(update["body"]),
                "is_new": update in unread,
            }
            for update in updates
        ]

    def read_seat_update(self, message: int) -> str:
        self.ensure_one()
        line = self._seat_for_the_director()
        messages: Any = self.env["mail.message"].sudo()
        found = messages.search(self._folded(line, ("id", "=", message))) if line else messages.browse()
        return str(found["body"]) if found else ""

    def see_seat_updates(self, updates: list[int]) -> bool:
        self.ensure_one()
        line = self._seat_for_the_director()
        if line and (seen := self._unread(line, ("id", "in", updates)).ids):
            line.updates_read_ids = [fields.Command.link(each) for each in seen]
            # His other devices show it as read too.
            # noinspection PyProtectedMember
            line._tell_the_card()  # pyright: ignore[reportPrivateUsage]
        return True
