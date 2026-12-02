# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
from collections.abc import Iterable
from typing import cast

from odoo import api, fields, http, models
from odoo.orm.query import TableSQL
from odoo.tools import SQL


def document_link(name: str, model_field: str, target: str) -> fields.Many2one:
    @api.depends(model_field, "res_id")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def compute(records: models.BaseModel) -> None:
        for record in records:
            record[name] = record["res_id"] if record[model_field] == target else False

    def compute_sql(_records: models.BaseModel, table: TableSQL) -> SQL:
        return SQL("CASE WHEN %s = %s THEN %s END", table[model_field], target, table["res_id"])

    return fields.Many2one(target, compute=compute, compute_sql=compute_sql, compute_sudo=True, bypass_search_access=True)


class Message(models.Model):
    _inherit = "mail.message"

    subtype_id = fields.Many2one(bypass_search_access=True)
    helpdesk_scope_ticket_id = document_link("helpdesk_scope_ticket_id", "model", "helpdesk.ticket")

    def _get_with_access(self, mode: str = "read", **kwargs: object) -> models.BaseModel:
        if (
            self
            and self.sudo()["helpdesk_scope_ticket_id"]["team_id"]["portal_partner_id"]
            and not self.sudo(False).has_access("read")
        ):
            return self.browse()
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._get_with_access(mode, **kwargs)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]


def is_report_file(file: models.BaseModel) -> bool:
    attachment = file.sudo()
    ticket = attachment["helpdesk_scope_ticket_id"] or attachment["helpdesk_scope_message_id"]["helpdesk_scope_ticket_id"]
    return bool(
        ticket["team_id"]["portal_partner_id"]
        or attachment["helpdesk_scope_message_ids"]["helpdesk_scope_ticket_id"]["team_id"]["portal_partner_id"]
    )


def files_on_unread_messages(attachments: models.BaseModel, scope: fields.Domain) -> set[int]:
    messages = attachments.env["mail.message"]
    linked = fields.Domain("attachment_ids", "in", attachments.ids) if attachments else fields.Domain("attachment_ids", "!=", False)
    hidden: set[int] = set()
    after = 0
    while batch := messages.sudo().search(
        fields.Domain.AND((scope, linked, fields.Domain("id", ">", after))),  # pyright: ignore[reportUnknownMemberType]
        limit=512,
        order="id",
    ):
        # noinspection PyProtectedMember
        unread = batch - batch.sudo(False)._filtered_access("read")  # pyright: ignore[reportPrivateUsage]
        hidden.update(unread["attachment_ids"].ids)
        after = batch[-1].id
    return hidden


class Attachment(models.Model):
    _inherit = "ir.attachment"

    helpdesk_scope_ticket_id = document_link("helpdesk_scope_ticket_id", "res_model", "helpdesk.ticket")
    helpdesk_scope_message_id = document_link("helpdesk_scope_message_id", "res_model", "mail.message")
    helpdesk_scope_message_ids = fields.Many2many(
        "mail.message",
        "message_attachment_rel",
        "attachment_id",
        "message_id",
        string="Messages containing the file",
        readonly=True,
        bypass_search_access=True,
        groups=fields.NO_ACCESS,
    )

    def _access_domain(self, operation: str) -> fields.Domain:
        allowed = super()._access_domain(operation)
        if self.env.su or allowed.is_false():
            return allowed
        reports = fields.Domain("model", "=", "helpdesk.ticket") & fields.Domain(
            "helpdesk_scope_ticket_id.team_id.portal_partner_id", "!=", False
        )
        return allowed & ~fields.Domain("id", "in", files_on_unread_messages(self, reports))

    def _has_attachments_ownership(self, attachment_tokens: Iterable[str]) -> bool:
        if any(is_report_file(file) and not file.sudo(False).has_access("write") for file in self):
            return False
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._has_attachments_ownership(attachment_tokens)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]


class Binary(models.AbstractModel):
    _inherit = "ir.binary"

    def _find_record(
        self,
        xmlid: str | None = None,
        res_model: str = "ir.attachment",
        res_id: int | None = None,
        access_token: str | None = None,
        field: str | None = None,
    ) -> models.BaseModel:
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        record = cast(models.BaseModel, super()._find_record(xmlid, res_model, res_id, access_token, field))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        if isinstance(record, Attachment) and is_report_file(record):
            record = record.sudo(False)
            record.check_access("read")
            if http.request:
                http.request.future_response.headers["Cache-Control"] = "private, no-store"
        return record
