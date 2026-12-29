from typing import Any

from odoo import fields, http, models
from odoo.addons.helpdesk_mgmt_team_portal_scope.controllers.portal import Filing, Tickets
from werkzeug.exceptions import BadRequest, NotFound

from .client import is_client
from .controllers import current


def reported_record(model: str, identifier: str) -> models.BaseModel:
    try:
        number = int(identifier)
    except (TypeError, ValueError) as error:
        raise BadRequest from error
    records = current.env[model].with_context(active_test=False)  # pyright: ignore[reportUnknownMemberType]
    row = records.search([("id", "=", number)], limit=1)
    if not row:
        raise NotFound
    return row


def reported_request(identifier: str) -> models.BaseModel:
    row = reported_record("launchplane.request", identifier)
    if not row["product_id"]:
        raise NotFound
    row["product_id"].check_access("read")
    return row


def product_report_link(product: models.BaseModel) -> str:
    return f"/new/ticket?product={product.id}"


class RequestFiling(Filing):
    def _get_create_new_ticket_values(self, **kw: str) -> dict[str, Any]:
        values = super()._get_create_new_ticket_values(**kw)
        if identifier := kw.get("move_request"):
            row = reported_request(identifier)
            values.update(move_request=row, teams=values["teams"] & row["product_id"].team_id)
        elif identifier := kw.get("product"):
            product = reported_record("launchplane.product", identifier)
            teams = values["teams"] & product["team_id"]
            if not teams:
                raise NotFound
            values.update(report_product=product.id, teams=teams, ticket_team_id_required=True)
        return values

    def _prepare_submit_ticket_vals(self, **kw: str) -> dict[str, Any]:
        values = super()._prepare_submit_ticket_vals(**kw)
        if identifier := kw.get("move_request"):
            row = reported_request(identifier)
            if values.get("team_id") != row["product_id"].team_id.id:
                raise BadRequest
            values["launchplane_request_id"] = row.id
        elif identifier := kw.get("product"):
            product = reported_record("launchplane.product", identifier)
            if values.get("team_id") != product["team_id"].id:
                raise BadRequest
        return values


class RequestTickets(Tickets):
    @http.route()
    def portal_my_ticket(self, ticket_id: int, access_token: str | None = None, **kw: str) -> http.Response:  # pyright: ignore[reportIncompatibleMethodOverride]
        tickets = current.env["helpdesk.ticket"].with_context({"active_test": False})  # pyright: ignore[reportUnknownMemberType]
        if is_client(current.env) and tickets.search_count([("id", "=", ticket_id)]):
            return http.request.redirect(f"/odoo/helpdesk.ticket/{ticket_id}")  # pyright: ignore[reportUnknownMemberType]
        return super().portal_my_ticket(ticket_id, access_token, **kw)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]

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
