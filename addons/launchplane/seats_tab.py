from typing import Any, cast

from odoo import api, models
from odoo.addons.mail.controllers.discuss.messaging_menu import DiscussMessagingMenuController
from odoo.fields import Domain

from .decisions import DIRECTOR
from .people import has_group, production_id, seat_scope
from .requests import records
from .session_line import SessionLine

SEATS = "launchplane_seats"


def _lines_read_by(env: api.Environment) -> SessionLine:
    lines = records(env, SessionLine).sudo()
    if env.uid != production_id(env, "admin") or not has_group(env, DIRECTOR):
        return lines.browse()
    return lines.search([("scope", "=", seat_scope())])


class SeatReader(models.Model):
    _inherit = "res.users"

    def _store_init_global_fields(self, res: Any) -> None:  # noqa: ANN401
        parent: Any = super()
        parent._store_init_global_fields(res)
        res.attr("seats_with_a_chat", _lines_read_by(self.env)["seat_id"].ids)


class SeatsTab(DiscussMessagingMenuController):
    def _get_menu_tab_domain(self, tab_id: str) -> Domain:
        parent: Any = super()
        if tab_id not in (SEATS, "chat"):
            return cast(Domain, parent._get_menu_tab_domain(tab_id))
        env = cast(api.Environment, self.env)  # pyright: ignore[reportUnknownMemberType]
        seats = Domain("id", "in", _lines_read_by(env)["chat_id"].ids)
        return seats if tab_id == SEATS else cast(Domain, parent._get_menu_tab_domain(tab_id)) & ~seats
