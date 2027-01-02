from datetime import UTC, datetime, timedelta
from typing import Any, Final, cast

from markupsafe import Markup
from odoo import api, fields, models

from .requests import records
from .seat_updates import FOLDED, QUIET, SeatUpdates
from .session_line import Event, now, without_secrets

IN_BETWEEN: Final = "in_between"
KEPT_FOR: Final = timedelta(days=30)


# What a seat writes on its way to the end of a turn. It's no message of the chat, so it can't count as unread or ring.
class InBetween(models.Model):
    _name = "launchplane.in.between"
    _description = "What a session wrote on the way"

    line_id = fields.Many2one("launchplane.session.line", required=True, ondelete="cascade", index=True)
    after_id = fields.Integer(required=True, index=True, help="The chat's newest message when it was written.")
    began_at = fields.Datetime(required=True)
    ended_at = fields.Datetime(required=True)
    texts = fields.Json(required=True, help="Each with its time, in order.")

    _one_after_each_message = models.UniqueIndex("(line_id, after_id)")

    @api.autovacuum
    def _forget_what_is_old(self) -> None:
        self.search([("ended_at", "<", now() - KEPT_FOR)]).unlink()


class LineInBetween(models.Model):
    _name = "launchplane.session.line"
    _inherit = "launchplane.session.line"

    is_working = fields.Boolean(
        help="As its program says. A turn stopped in the terminal ends once Claude Code waits at its prompt."
    )
    idle_since = fields.Datetime()

    def _begin(self, hello: Event, connection: str) -> bool:
        before = self["session"], self["epoch"]
        parent: Any = super()
        begins = bool(parent._begin(hello, connection))
        if begins and before != (self["session"], self["epoch"]):
            self.write({"is_working": False, "idle_since": False})
        if begins:
            cast(SeatUpdates, self)._tell_of_the_seat()  # pyright: ignore[reportPrivateUsage]
        return begins

    def _hear(self, event: Event, connection: str) -> bool:
        parent: Any = super()
        heard = bool(parent._hear(event, connection))
        if heard and event.type == "status_changed" and event.works is not None:
            self._say_it_works(is_working=event.works)
        elif heard and event.type == "session_end":
            self._say_it_works(is_working=False)
        return heard

    def _copy(self, event: Event) -> None:
        if event.type == IN_BETWEEN:
            self._keep_what_it_wrote(event)
            return
        parent: Any = super()
        parent._copy(event)
        if event.type in {"turn_complete", "error"}:
            self._say_it_works(is_working=False)

    def _say_it_works(self, *, is_working: bool) -> None:
        if self.is_working != is_working or not (is_working or self.idle_since):
            self.write({"is_working": is_working, "idle_since": False if is_working else now()})
        if not is_working:
            cast(SeatUpdates, self).turn_started_by = False
        cast(SeatUpdates, self)._tell_of_the_seat()  # pyright: ignore[reportPrivateUsage]

    def _keep_what_it_wrote(self, event: Event) -> None:
        text = without_secrets(event.message or "")
        if not text.strip():
            return
        at = _time_of(event)
        after = self._newest_message_at(at)
        notes: Any = records(self.env, InBetween).sudo()
        row = [at.isoformat(), text]
        if kept := notes.search([("line_id", "=", self.ids[0]), ("after_id", "=", after)]):
            kept.write({"texts": [*kept.texts, row], "ended_at": max(kept.ended_at, at)})
        else:
            notes.create([{"line_id": self.ids[0], "after_id": after, "began_at": at, "ended_at": at, "texts": [row]}])
        # One that comes late says nothing about now.
        if not self.idle_since or at >= self.idle_since:
            self._say_it_works(is_working=True)

    # By its time, because a text is read a moment after it was written, and something may have been said since.
    def _newest_message_at(self, at: datetime) -> int:
        chat: Any = [("model", "=", "discuss.channel"), ("res_id", "=", self["chat_id"].id), ("date", "<=", at)]
        return max(self.env["mail.message"].sudo().search(chat, order="id desc", limit=1).ids, default=0)


# Its time is the client's, and never later than now.
def _time_of(event: Event) -> datetime:
    return min(datetime.fromtimestamp(event.at, UTC).replace(tzinfo=None, microsecond=0), now()) if event.at else now()


class ChatInBetween(models.Model):
    _name = "discuss.channel"
    _inherit = "discuss.channel"

    # The bottom line of the chat, and between which of the messages it has loaded the page can offer a line.
    def seat_state(self, first: int, last: int) -> dict[str, object]:
        self.ensure_one()
        chat: Any = self
        line: Any = chat._seat_for_the_director()
        if not line:
            return {"state": "", "since": False, "notes": [], "prompts": []}
        is_here = bool(line._session_here())
        works = is_here and (line.is_working or bool(line.turn_started_by))
        since = line.idle_since if is_here else line.heard_at
        found = self._notes(line, ("after_id", ">=", first), ("after_id", "<=", last))
        return {
            "state": "works" if works else "idle" if is_here else "away",
            "since": since and not works and f"{since.isoformat()}Z",
            # Where each permission prompt that nobody has answered stands in the chat.
            "prompts": line._open_prompts(("answer", "=", False)).message_id.ids,
            "notes": [
                {
                    "after": note.after_id,
                    "count": len(note.texts),
                    "from": f"{note.began_at.isoformat()}Z",
                    "to": f"{note.ended_at.isoformat()}Z",
                }
                for note in found
            ],
        }

    # Only when a line is opened: what stands after these messages, and those of them that are routine ends, in order of time.
    def read_in_between(self, after: list[int]) -> list[dict[str, str]]:
        self.ensure_one()
        chat: Any = self
        if not (line := chat._seat_for_the_director()):
            return []
        notes, messages = self._notes(line, ("after_id", "in", after)), cast(Any, self.env["mail.message"]).sudo()
        texts = [{"at": str(at), "text": str(text)} for note in notes for at, text in note.texts]
        is_end: Any = [("body", "=like", f"{FOLDED}%"), ("body", "not =like", f"{QUIET}%")]
        folded = messages.search([*line._in_the_chat(line.seat_id), ("id", "in", after), *is_end], order="id")
        ends = [{"at": message.date.isoformat(), "end": str(self._read_an_end(message))} for message in folded]
        return [row | {"at": f"{row['at']}Z"} for row in sorted([*texts, *ends], key=lambda row: (row["at"], "end" in row))]

    def _read_an_end(self, message: Any) -> Markup:  # noqa: ANN401
        return Markup(str(message["body"]))  # noqa: S704

    def _notes(self, line: Any, *which: tuple[str, str, object]) -> Any:  # noqa: ANN401
        return records(self.env, InBetween).sudo().search([("line_id", "=", line.id), *which], order="after_id")
