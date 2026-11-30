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

    return fields.Many2one(target, compute=compute, compute_sql=compute_sql, compute_sudo=True)


class Message(models.Model):
    _inherit = "mail.message"

    launchplane_task_id = document_link("launchplane_task_id", "model", "project.task")

    def _get_with_access(self, mode: str = "read", **kwargs: object) -> models.BaseModel:
        if self and self.sudo()["launchplane_task_id"]["launchplane_product_id"] and not self.sudo(False).has_access("read"):
            return self.browse()
        # noinspection PyProtectedMember,PyUnresolvedReferences
        return super()._get_with_access(mode, **kwargs)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]


class Activity(models.Model):
    _inherit = "mail.activity"

    launchplane_task_id = document_link("launchplane_task_id", "res_model", "project.task")


class ActivityType(models.Model):
    _inherit = "mail.activity.type"

    launchplane_activity_ids = fields.One2many("mail.activity", "activity_type_id")


class Follower(models.Model):
    _inherit = "mail.followers"

    launchplane_task_id = document_link("launchplane_task_id", "res_model", "project.task")


class ScheduledMessage(models.Model):
    _inherit = "mail.scheduled.message"

    launchplane_task_id = document_link("launchplane_task_id", "model", "project.task")


def is_report_file(file: models.BaseModel) -> bool:
    attachment = file.sudo()
    if attachment["res_model"] == "launchplane.report.filing":
        return True
    task = attachment["launchplane_task_id"] or attachment["launchplane_message_id"]["launchplane_task_id"]
    return bool(
        task["launchplane_product_id"] or attachment["launchplane_message_ids"]["launchplane_task_id"]["launchplane_product_id"]
    )


class Attachment(models.Model):
    _inherit = "ir.attachment"

    launchplane_task_id = document_link("launchplane_task_id", "res_model", "project.task")
    launchplane_message_id = document_link("launchplane_message_id", "res_model", "mail.message")
    launchplane_message_ids = fields.Many2many(
        "mail.message",
        "message_attachment_rel",
        "attachment_id",
        "message_id",
        readonly=True,
        bypass_search_access=True,
        groups=fields.NO_ACCESS,
    )

    def _access_domain(self, operation: str) -> fields.Domain:
        allowed = super()._access_domain(operation)
        if self.env.su or allowed.is_false():
            return allowed
        hidden = fields.Domain(
            [
                ("model", "=", "project.task"),
                ("launchplane_task_id.launchplane_product_id", "!=", False),
                "!",
                ("id", "access", "read"),
            ]
        )
        files = self.sudo()._search(fields.Domain("launchplane_message_ids", "any", hidden), bypass_access=True)
        return allowed & ~fields.Domain("id", "in", files)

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
