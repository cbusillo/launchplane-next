from typing import Any, cast

from odoo import api, fields, http, models
from odoo.addons.mail.controllers.attachment import AttachmentController  # pyright: ignore[reportMissingImports, reportUnknownVariableType]

from .client import is_client

BILLING_PAPERS = ("sale.order", "account.move")
SENT = [("is_internal", "=", False), ("subtype_id", "!=", False), ("subtype_id.internal", "=", False)]


def is_billing_paper(record: models.BaseModel) -> bool:
    return record._name in BILLING_PAPERS  # pyright: ignore[reportPrivateUsage]


# Odoo keeps some files sent in an invoice's messages, such as plain text, on the message alone.
def is_billing_file(attachment: models.BaseModel) -> bool:
    file = attachment.sudo()
    return not {file["res_model"], *file["helpdesk_scope_message_ids"].mapped("model")}.isdisjoint(BILLING_PAPERS)


class PortalPaper(models.AbstractModel):
    _inherit = "portal.mixin"

    # Odoo puts this key in every link to a paper, and whoever held the link could read and sign. Here a person signs in.
    def _portal_ensure_token(self) -> str:
        if is_billing_paper(self):
            return ""
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        return cast(str, super()._portal_ensure_token())  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]

    # Odoo counts a Client as internal and would open its own form, which a Client can't use.
    def _get_access_action(self, access_uid: int | None = None, **options: Any) -> dict[str, Any]:  # noqa: ANN401 Odoo's own options
        if is_billing_paper(self) and is_client(self.env(user=access_uid or self.env.uid, su=False)):
            options["force_website"] = True
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        return cast(dict[str, Any], super()._get_access_action(access_uid, **options))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]


class PaperFile(models.Model):
    _inherit = "ir.attachment"

    # A Client opens what was sent to them, not a file on an internal note or one only filed on the paper.
    def _access_domain(self, operation: str) -> fields.Domain:
        allowed = super()._access_domain(operation)
        if self.env.su or not is_client(self.env):
            return allowed
        files = ("attachment_ids", "in", self.ids) if self else ("attachment_ids", "!=", False)
        sent = self.env["mail.message"].sudo().search([("model", "in", BILLING_PAPERS), *SENT, files])
        return allowed & (
            fields.Domain("res_model", "not in", BILLING_PAPERS) | fields.Domain("id", "in", sent["attachment_ids"].ids)
        )


class FilePreview(AttachmentController):  # pyright: ignore[reportUntypedBaseClass]
    # Odoo's page offers a preview picture for every PDF, and fails for someone who may read the file but not change it.
    @http.route()
    def mail_attachement_update_thumbnail(
        self, attachment_id: int, thumbnail: str | None = None, access_token: str | None = None
    ) -> None:
        env = cast(api.Environment, self.env)  # pyright: ignore[reportUnknownMemberType]
        file = env["ir.attachment"].browse([int(attachment_id)]).exists()
        if file and not access_token and file.has_access("read") and not file.has_access("write"):
            return
        super().mail_attachement_update_thumbnail(attachment_id, thumbnail, access_token)  # pyright: ignore[reportUnknownMemberType]
