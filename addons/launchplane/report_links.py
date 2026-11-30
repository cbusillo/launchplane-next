from typing import Any, cast

from odoo import api, fields, models
from odoo.addons.helpdesk_mgmt_team_portal_scope.controllers.portal import Filing, Tickets
from odoo.http import request
from werkzeug.exceptions import BadRequest, NotFound


def reported_request(identifier: str) -> models.BaseModel:
    env = cast(api.Environment, request.env)
    # noinspection PyProtectedMember
    request_id = Filing._parse_submitted_id(identifier)  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    row = env["launchplane.request"].search([("id", "=", request_id)], limit=1)
    if not row or not row["product_id"]:
        raise NotFound()
    row["product_id"].check_access("read")
    return row


class RequestFiling(Filing):
    def _get_create_new_ticket_values(self, **kw: str) -> dict[str, Any]:
        values = super()._get_create_new_ticket_values(**kw)
        if identifier := kw.get("move_request"):
            row = reported_request(identifier)
            values.update(move_request=row, teams=values["teams"] & row["product_id"].team_id)
        return values

    def _prepare_submit_ticket_vals(self, **kw: str) -> dict[str, Any]:
        values = super()._prepare_submit_ticket_vals(**kw)
        if identifier := kw.get("move_request"):
            row = reported_request(identifier)
            if values.get("team_id") != row["product_id"].team_id.id:
                raise BadRequest()
            values["launchplane_request_id"] = row.id
        return values


class RequestTickets(Tickets):
    def _ticket_get_searchbar_inputs(self) -> dict[str, Any]:
        values: dict[str, Any] = super()._ticket_get_searchbar_inputs()
        return dict(values, request={"input": "request", "label": "Request number", "order": 4})

    def _ticket_get_search_domain(self, search_in: str, search: str) -> fields.Domain:
        if search_in == "request":
            row = reported_request(search)
            return fields.Domain("launchplane_request_id", "=", row.id) & fields.Domain(
                "launchplane_product_id", "=", row["product_id"].id
            )
        return super()._ticket_get_search_domain(search_in, search)  # pyright: ignore[reportUnknownMemberType]
