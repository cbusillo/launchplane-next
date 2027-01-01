from typing import Any, cast

from odoo import api, models
from odoo.addons.mail.controllers.discuss.messaging_menu import DiscussMessagingMenuController
from odoo.fields import Domain

from .people import production_id, seat_scope
from .requests import records
from .session_line import SessionLine

SEATS = "launchplane_seats"


class SeatReader(models.Model):
    _inherit = "res.users"

    def _store_init_global_fields(self, res: Any) -> None:  # noqa: ANN401
        parent: Any = super()
        parent._store_init_global_fields(res)
        res.attr("reads_seats", self.ids == [production_id(self.env, "admin")])


class SeatsTab(DiscussMessagingMenuController):
    def _get_menu_tab_domain(self, tab_id: str) -> Domain:
        parent: Any = super()
        env = cast(api.Environment, self.env)  # pyright: ignore[reportUnknownMemberType]
        lines = records(env, SessionLine).sudo().search([("scope", "=", seat_scope())])
        seats = Domain("id", "in", lines["chat_id"].ids)
        if tab_id == SEATS:
            return seats
        domain: Domain = parent._get_menu_tab_domain(tab_id)
        return domain & ~seats if tab_id == "chat" else domain
