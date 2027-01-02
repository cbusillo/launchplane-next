from collections.abc import Callable
from typing import Any, cast

from odoo import api, models
from odoo.addons.mail.controllers.discuss.messaging_menu import DiscussMessagingMenuController
from odoo.fields import Domain

from .decisions import DIRECTOR
from .people import OWN_SESSIONS, has_group, production_id, seat_scope
from .requests import records
from .session_line import SessionLine

SEATS = "launchplane_seats"


def _reads_the_chats(env: api.Environment) -> bool:
    return env.uid == production_id(env, "admin") and has_group(env, DIRECTOR)


def _lines_read_by(env: api.Environment) -> SessionLine:
    lines = records(env, SessionLine).sudo()
    return lines.search([("scope", "=", seat_scope())]) if _reads_the_chats(env) else lines.browse()


# A page learns this once, so it also names the account whose first session may start while the page is open.
def accounts_with_a_chat(env: api.Environment) -> list[int]:
    if not _reads_the_chats(env):
        return []
    own = env.ref(OWN_SESSIONS).sudo()["user_ids"].filtered("active")
    return (_lines_read_by(env)["seat_id"] | own).ids


class SeatReader(models.Model):
    _inherit = "res.users"

    def _store_init_global_fields(self, res: Any) -> None:  # noqa: ANN401
        parent: Any = super()
        parent._store_init_global_fields(res)
        res.attr("seats_with_a_chat", accounts_with_a_chat(self.env))


class SeatsTab(DiscussMessagingMenuController):
    def _get_menu_tab_domain(self, tab_id: str) -> Domain:
        parent: Any = super()
        if tab_id not in (SEATS, "chat"):
            return cast(Domain, parent._get_menu_tab_domain(tab_id))
        env = cast(api.Environment, self.env)  # pyright: ignore[reportUnknownMemberType]
        lines = _lines_read_by(env)
        if tab_id == SEATS:
            own = lines.filtered("own_session")["chat_id"]
            # A seat always stays in the list. One of the Director's own sessions moves to the ended ones when it ends.
            listed: list[int] = self._get_self_pinned_channel_ids()  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            has_ended: Callable[[Any], bool] = lambda line: line._has_ended()  # noqa: E731
            ended: Any = lines.filtered(has_ended)
            running = {*(own - ended["chat_id"]).ids} & {*listed}
            return Domain("id", "in", sorted({*(lines["chat_id"] - own).ids, *running, *ended._last_ended()["chat_id"].ids}))
        return cast(Domain, parent._get_menu_tab_domain(tab_id)) & ~Domain("id", "in", lines["chat_id"].ids)
