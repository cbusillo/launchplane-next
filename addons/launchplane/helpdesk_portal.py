from typing import Any, cast
from uuid import UUID, uuid4

from odoo import api, http, models
from odoo.addons.helpdesk_mgmt.controllers.main import HelpdeskTicketController
from odoo.addons.helpdesk_mgmt.controllers.myaccount import CustomerPortalHelpdesk
from odoo.exceptions import ConcurrencyError
from odoo.http import request
from psycopg2 import errorcodes, errors
from werkzeug.exceptions import BadRequest, Forbidden

from .client import is_client


class Filing(HelpdeskTicketController):
    def _get_create_new_ticket_values(self, **kw: str) -> dict[str, Any]:
        # noinspection PyUnnecessaryCast
        values = cast(dict[str, Any], super()._get_create_new_ticket_values(**kw))  # pyright: ignore[reportUnknownMemberType]
        return dict(values, filing_key=uuid4().hex, selected_team=kw.get("team"))

    def _prepare_submit_ticket_vals(self, **kw: str) -> dict[str, Any]:
        # noinspection PyUnnecessaryCast
        values = cast(dict[str, Any], super()._prepare_submit_ticket_vals(**kw))  # pyright: ignore[reportUnknownMemberType]
        env = cast(api.Environment, request.env)
        team = env["helpdesk.ticket.team"].browse(values.get("team_id") or [])
        product = team.sudo()["launchplane_product_ids"]
        if not product:
            if is_client(env):
                raise Forbidden()
            return values
        product.with_env(env).check_access("read")
        if not kw.get("filing_key"):
            raise BadRequest()
        if not (values.get("name") or "").strip():
            raise BadRequest()
        return dict(values, filing_key=kw["filing_key"], user_id=product["responsible_id"].id)

    @http.route()
    def submit_ticket(self, **kw: str) -> http.Response:  # pyright: ignore[reportIncompatibleMethodOverride]
        if not kw.get("filing_key"):
            return super().submit_ticket(**kw)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        try:
            kw["filing_key"] = UUID(kw["filing_key"]).hex
        except ValueError as error:
            raise BadRequest() from error
        env = cast(api.Environment, request.env)
        tickets = env["helpdesk.ticket"]
        existing = tickets.sudo().search([("create_uid", "=", env.uid), ("filing_key", "=", kw["filing_key"])], limit=1)
        if existing:
            existing.sudo(False).check_access("read")
            return request.redirect(existing["access_url"])  # pyright: ignore[reportUnknownMemberType]
        try:
            # noinspection PyUnnecessaryCast
            return cast(http.Response, super().submit_ticket(**kw))  # pyright: ignore[reportUnknownMemberType]
        except errors.lookup(errorcodes.UNIQUE_VIOLATION) as error:
            if error.diag.constraint_name != "helpdesk_ticket_filing_once":
                raise
            raise ConcurrencyError("Concurrent submission of the same ticket") from error


class Tickets(CustomerPortalHelpdesk):
    def _document_check_access(self, model_name: str, document_id: int, access_token: str | None = None) -> models.BaseModel:
        if model_name == "helpdesk.ticket":
            env = cast(api.Environment, request.env)
            ticket = env[model_name].browse(document_id)
            if ticket.sudo()["launchplane_product_id"]:
                ticket.check_access("read")
        # noinspection PyUnnecessaryCast
        return cast(models.BaseModel, super()._document_check_access(model_name, document_id, access_token or ""))  # pyright: ignore[reportUnknownMemberType]
