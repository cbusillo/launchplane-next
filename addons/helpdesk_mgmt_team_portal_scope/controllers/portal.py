# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
from typing import Any, cast
from uuid import UUID, uuid4

from odoo import api, http, models
from odoo.addons.helpdesk_mgmt.controllers.main import HelpdeskTicketController
from odoo.addons.helpdesk_mgmt.controllers.myaccount import CustomerPortalHelpdesk
from odoo.exceptions import ConcurrencyError
from odoo.http import request
from psycopg2 import errorcodes, errors
from werkzeug.exceptions import BadRequest, Forbidden


class Filing(HelpdeskTicketController):
    def _get_create_new_ticket_values(self, **kw: str) -> dict[str, Any]:
        # noinspection PyUnnecessaryCast
        values = cast(dict[str, Any], super()._get_create_new_ticket_values(**kw))  # pyright: ignore[reportUnknownMemberType]
        return dict(values, filing_key=uuid4().hex)

    def _prepare_submit_ticket_vals(self, **kw: str) -> dict[str, Any]:
        # noinspection PyUnnecessaryCast
        values = cast(dict[str, Any], super()._prepare_submit_ticket_vals(**kw))  # pyright: ignore[reportUnknownMemberType]
        env = cast(api.Environment, request.env)
        team = env["helpdesk.ticket.team"].browse(values.get("team_id") or [])
        customer = team.sudo()["portal_partner_id"]
        if not customer:
            # noinspection PyUnresolvedReferences
            if env.user.has_groups(  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
                "helpdesk_mgmt_team_portal_scope.group_team_customer,!helpdesk_mgmt.group_helpdesk_user_own,!base.group_system"
            ):
                raise Forbidden()
            return values
        team.check_access("read")
        if not kw.get("filing_key"):
            raise BadRequest()
        if not (values.get("name") or "").strip():
            raise BadRequest()
        return dict(values, portal_filing_key=kw["filing_key"], user_id=team.sudo()["user_id"].id)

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
        existing = tickets.sudo().search([("create_uid", "=", env.uid), ("portal_filing_key", "=", kw["filing_key"])], limit=1)
        if existing:
            existing.sudo(False).check_access("read")
            return request.redirect(existing["access_url"])  # pyright: ignore[reportUnknownMemberType]
        try:
            # noinspection PyUnnecessaryCast
            return cast(http.Response, super().submit_ticket(**kw))  # pyright: ignore[reportUnknownMemberType]
        except errors.lookup(errorcodes.UNIQUE_VIOLATION) as error:
            if error.diag.constraint_name != "helpdesk_ticket_portal_filing_once":
                raise
            raise ConcurrencyError("Concurrent submission of the same ticket") from error


class Tickets(CustomerPortalHelpdesk):
    def _document_check_access(self, model_name: str, document_id: int, access_token: str | None = None) -> models.BaseModel:
        if model_name == "helpdesk.ticket":
            env = cast(api.Environment, request.env)
            ticket = env[model_name].browse(document_id)
            if ticket.sudo()["team_id"]["portal_partner_id"]:
                ticket.check_access("read")
        # noinspection PyUnnecessaryCast
        return cast(models.BaseModel, super()._document_check_access(model_name, document_id, access_token or ""))  # pyright: ignore[reportUnknownMemberType]
