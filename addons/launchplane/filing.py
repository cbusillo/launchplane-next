from typing import Any, Literal

from odoo import fields, models
from odoo.exceptions import AccessError, ConcurrencyError, ValidationError
from psycopg2 import errorcodes, errors


class Filing(models.TransientModel):
    _name = "launchplane.report.filing"
    _description = "File an issue report"

    product_id = fields.Many2one("launchplane.product", required=True)
    name = fields.Char(string="Title")
    details = fields.Text(string="What happened?")
    attachment_ids = fields.Many2many("ir.attachment", string="Screenshots or files")
    lane = fields.Char(string="Reported lane")
    release = fields.Char(string="Reported release")

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if "product_id" in vals and any(draft["product_id"].id != vals["product_id"] for draft in self):
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("Open the other product to start a new filing."))  # pyright: ignore[reportUnknownMemberType]
        return super().write(vals)

    def action_file(self) -> dict[str, Any]:
        self.ensure_one()
        tasks = self.env["project.task"].with_context({"active_test": False}).sudo()  # pyright: ignore[reportUnknownMemberType]
        key = f"filing-{self.id}"
        report = tasks.search([("create_uid", "=", self.env.uid), ("filing_key", "=", key)], limit=1)
        if report:
            report.sudo(False).check_access("read")
        else:
            self.check_access("write")
            product = self["product_id"]
            product.check_access("read")
            report = self._create_report(tasks, product, key)
        return {
            "type": "ir.actions.act_window",
            "id": self.env.ref("launchplane.action_client_reports").id,
            "name": report["name"],
            "res_model": "project.task",
            "res_id": report.id,
            "views": [(self.env.ref("launchplane.client_report_form").id, "form")],
            "target": "main",
        }

    def _create_report(self, tasks: models.BaseModel, product: models.BaseModel, key: str) -> models.BaseModel:
        if not (self["name"] or "").strip():
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("Enter a title for the report."))  # pyright: ignore[reportUnknownMemberType]
        files = self["attachment_ids"].sudo()
        if any(
            file.res_model != "launchplane.report.filing" or file.res_id != self.id or file.create_uid.id != self.env.uid
            for file in files
        ):
            # noinspection PyProtectedMember
            raise AccessError(self.env._("Only files uploaded for this filing can be attached."))  # pyright: ignore[reportUnknownMemberType]
        owner = product.sudo()["responsible_id"]
        try:
            report: Any = tasks.create(
                {
                    "name": self["name"].strip(),
                    "project_id": self.env.ref("launchplane.report_project").id,
                    "launchplane_product_id": product.id,
                    "partner_id": product["client_id"].id,
                    "user_ids": [fields.Command.set(owner.ids)],
                    "filing_key": key,
                    "report_lane": self["lane"],
                    "report_release": self["release"],
                }
            )
        except errors.lookup(errorcodes.UNIQUE_VIOLATION) as error:
            if error.diag.constraint_name != "project_task_filing_once":
                raise
            raise ConcurrencyError("Concurrent submission of the same report") from error
        files.write({"res_model": "project.task", "res_id": report.id, "public": False})
        report.message_subscribe(partner_ids=product["client_id"].ids)
        report.message_post(
            body=self["details"] or "", message_type="comment", subtype_xmlid="mail.mt_comment", attachment_ids=files.ids
        )
        report.activity_schedule("mail.mail_activity_data_todo", user_id=owner.id)
        return report
