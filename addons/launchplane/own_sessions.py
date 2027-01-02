from collections.abc import Callable, Collection
from datetime import datetime, timedelta
from itertools import islice
from pathlib import PurePath
from typing import Any, Final, Self

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools.misc import hmac  # pyright: ignore[reportUnknownVariableType]

from .decisions import is_director_session
from .people import seat_scope
from .session_line import FINISHED, LEFT_OUT, UNCHECKED, Event, now, without_secrets

GONE_AFTER: Final = timedelta(days=1)
LONGEST_TITLE: Final = 80
ENDED_SHOWN: Final = 10


class OwnSessions(models.Model):
    _name = "launchplane.session.line"
    _inherit = "launchplane.session.line"

    folder = fields.Char()

    @api.model
    def _of_own_session(self, account: int, session: str) -> Self:
        return self.sudo().search([("seat_id", "=", account), ("scope", "=", seat_scope()), ("own_session", "=", session)])

    # Odoo keeps only one chat between two people, so each of these is a group of two.
    @api.model
    def _open_for_own_session(self, account: models.BaseModel, hello: Event) -> Self:
        if line := self._of_own_session(account.ids[0], hello.session_id):
            return line
        here: Any = self
        director = here._director()
        groups: Any = self.env["discuss.channel"].with_user(director).sudo()
        # noinspection PyProtectedMember
        folder = PurePath(hello.cwd).name or self.env._("unknown folder")  # pyright: ignore[reportUnknownMemberType]
        # noinspection PyProtectedMember
        chat = groups._create_group(director | account, name=folder)
        known = {"own_session": hello.session_id, "folder": folder}
        new = known | {"seat_id": account.id, "chat_id": chat.id, "scope": seat_scope()}
        line = self.sudo().create([new])
        # For Odoo it's a group, and a group rings at every message.
        line._membership()["mute_until_dt"] = datetime.max  # noqa: DTZ901
        branch = f", on the branch {hello.branch}" if hello.branch else ""
        line._show(f"A Claude Code session that you started in {hello.cwd or 'an unknown folder'}{branch}.", is_new=False)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        return line

    def _begin(self, hello: Event, connection: str) -> bool:
        parent: Any = super()
        begins = bool(parent._begin(hello, connection))
        if begins and self["own_session"]:
            self._membership()["unpin_dt"] = False
            self._tell_whether_it_ended()
        return begins

    def _copy(self, event: Event) -> None:
        if event.type == "title_changed" and self["own_session"] and event.title:
            title = without_secrets(event.title)
            if title not in (LEFT_OUT, UNCHECKED):
                self["chat_id"]["name"] = f"{title[:LONGEST_TITLE]} ({self.folder})"
        parent: Any = super()
        parent._copy(event)

    def _hear(self, event: Event, connection: str) -> bool:
        parent: Any = super()
        heard = bool(parent._hear(event, connection))
        if self["own_session"] and event.type == "session_end" and not self["session"]:
            self._leave_the_list()
        return heard

    # These sessions hold no products.
    def _news_of_its_products(self, told: Collection[str]) -> tuple[str, str] | None:
        parent: Any = super()
        return None if self["own_session"] else parent._news_of_its_products(told)

    # All these sessions share one key, so a picture's name also proves that its own session was told of it.
    def _name_of_picture(self, picture: int) -> str:
        parent: Any = super()
        name = str(parent._name_of_picture(picture))
        if not self["own_session"]:
            return name
        return f"{name}-{int(hmac(self.env(su=True), 'launchplane-picture', picture)[:16], 16)}"

    def _membership(self) -> models.BaseModel:
        mine: Any = [("channel_id", "in", self["chat_id"].ids), ("partner_id", "=", self._director()["partner_id"].id)]  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        return self.env["discuss.channel.member"].sudo().search(mine)

    def _leave_the_list(self) -> None:
        # Odoo keeps a chat whose last message came in the same second.
        self._membership().write({"unpin_dt": now() + timedelta(seconds=1)})
        self._tell_whether_it_ended()

    # A session that says goodbye has ended. One that vanished has after a day without a sign of it or a word to it.
    def _has_ended(self) -> bool:
        if not self["own_session"] or not self["heard_at"]:
            return False
        return not self["session"] or self._last_sign() < now() - GONE_AFTER

    def _last_sign(self) -> datetime:
        return max(self["heard_at"], self["chat_id"]["last_interest_dt"] or self["heard_at"])

    def _last_ended(self) -> Self:
        ended = self.filtered(lambda line: line._has_ended()).sorted(lambda line: (line._last_sign(), line.id), reverse=True)
        return self.browse([line.ids[0] for line in islice((line for line in ended if line._has_words()), ENDED_SHOWN)])

    # Claude Code opens a conversation for a moment before it resumes another. Nobody looks for that one.
    def _has_words(self) -> bool:
        here: Any = self
        his: Any = ["&", ("message_type", "=", "comment"), ("author_id", "=", here._director().partner_id.id)]
        chat = [("model", "=", "discuss.channel"), ("res_id", "=", self["chat_id"].id)]
        said: Any = [*chat, "|", *his, ("body", "=like", f"{FINISHED}%")]
        return bool(self.env["mail.message"].sudo().search(said, limit=1))

    # Without a word in it, it has no time and so no place among the ended ones.
    def _end(self) -> dict[str, object]:
        has_ended = self._has_ended()
        at = fields.Datetime.to_string(self._last_sign()) if has_ended and self._has_words() else False
        return {"is_ended_session": has_ended, "session_ended_at": at}

    def _tell_whether_it_ended(self) -> None:
        here: Any = self
        told = {"id": self["chat_id"].id} | self._end()
        here._director().partner_id._bus_send("mail.record/insert", {"discuss.channel": [told]})

    @api.autovacuum
    def _hide_sessions_that_vanished(self) -> None:
        long_ago = now() - GONE_AFTER
        silent: Any = [("own_session", "!=", False), ("heard_at", "<", long_ago), ("chat_id.last_interest_dt", "<", long_ago)]
        for line in self.sudo().search(silent):
            if line._membership()["is_pinned"]:
                line._leave_the_list()


class OwnSessionChat(models.Model):
    _name = "discuss.channel"
    _inherit = "discuss.channel"

    def _store_channel_fields(self, res: Any) -> None:  # noqa: ANN401
        parent: Any = super()
        parent._store_channel_fields(res)
        is_own: Callable[[Any], bool] = lambda chat: bool(chat._line()["own_session"])  # noqa: E731
        res.attr("is_own_session", is_own)
        ends: Callable[[Any], Any] = lambda chat: chat._line()._end()["is_ended_session"]  # noqa: E731
        ended_at: Callable[[Any], Any] = lambda chat: chat._line()._end()["session_ended_at"]  # noqa: E731
        res.attr("is_ended_session", ends)
        res.attr("session_ended_at", ended_at)

    # Nobody would hear it. What Odoo writes itself, such as a new name, still counts.
    def message_post(self, **kwargs: object) -> models.BaseModel:
        here: Any = self
        line = here._line()
        is_his = is_director_session(self.sudo(False).env)
        if line and is_his and line._has_ended() and kwargs.get("message_type") != "notification":
            # noinspection PyProtectedMember
            raise UserError(self.env._("This session has ended. Resume it in the terminal to write to it."))  # pyright: ignore[reportUnknownMemberType]
        parent: Any = super()
        return parent.message_post(**kwargs)
