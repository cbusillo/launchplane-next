from typing import Any, cast

from odoo import http, models
from odoo.addons.mail.controllers.attachment import AttachmentController  # pyright: ignore[reportMissingImports, reportUnknownVariableType]

from .client import is_client
from .controllers import current

# Odoo gives links to these a key, and whoever held the link could read and sign. Here a person signs in instead.
BILLING_PAPERS = ("sale.order", "account.move")


class PortalPaper(models.AbstractModel):
    _inherit = "portal.mixin"

    def _portal_ensure_token(self) -> str:
        if self._name in BILLING_PAPERS:  # pyright: ignore[reportPrivateUsage]
            return ""
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        return cast(str, super()._portal_ensure_token())  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]

    # Odoo counts a Client as internal and would open its own form, which a Client can't use.
    def _get_access_action(self, access_uid: int | None = None, force_website: bool = False) -> dict[str, Any]:
        reader = self.env(user=access_uid or self.env.uid, su=False)
        opens_page = force_website or (self._name in BILLING_PAPERS and is_client(reader))  # pyright: ignore[reportPrivateUsage]
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        return cast(dict[str, Any], super()._get_access_action(access_uid=access_uid, force_website=opens_page))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]


class PaperFile(models.Model):
    _inherit = "ir.attachment"

    # Odoo keeps some files sent in an invoice's messages, such as plain text, on the message alone.
    def _is_on_billing_paper(self) -> bool:
        file = self.sudo()
        return not {file["res_model"], *file["helpdesk_scope_message_ids"].mapped("model")}.isdisjoint(BILLING_PAPERS)

    def _get_raw_access_token(self) -> str:
        if self._is_on_billing_paper():
            return ""
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        return cast(str, super()._get_raw_access_token())  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]

    def _get_thumbnail_token(self) -> str:
        if self._is_on_billing_paper():
            return ""
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        return cast(str, super()._get_thumbnail_token())  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]


class FilePreview(AttachmentController):  # pyright: ignore[reportUntypedBaseClass]
    # Odoo's page offers a preview picture for every PDF, and fails for someone who may read the file but not change it.
    @http.route()
    def mail_attachement_update_thumbnail(
        self, attachment_id: int, thumbnail: str | None = None, access_token: str | None = None
    ) -> None:
        file = current.env["ir.attachment"].browse([int(attachment_id)]).exists()
        if file and not access_token and file.has_access("read") and not file.has_access("write"):
            return
        super().mail_attachement_update_thumbnail(attachment_id, thumbnail, access_token)  # pyright: ignore[reportUnknownMemberType]
