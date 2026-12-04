from typing import cast

from lxml import etree
from lxml.etree import _Element as Element  # pyright: ignore[reportPrivateUsage]
from odoo import api, fields, models

CONTACT_ID_GROUPS = "launchplane.group_staff,launchplane.group_director,base.group_system"


class Contact(models.Model):
    _name = "res.partner"
    _inherit = ("res.partner", "external.id.mixin")

    external_ids = fields.One2many(groups=CONTACT_ID_GROUPS)
    external_ids_count = fields.Integer(groups=CONTACT_ID_GROUPS)
    launchplane_private_notes = fields.Text(string="Private notes", groups="launchplane.group_director", copy=False)

    @api.model
    def _get_view(self, view_id: int | None = None, view_type: str = "form", **options: object) -> tuple[Element, models.Model]:
        # noinspection PyUnresolvedReferences
        architecture, view = cast(
            tuple[Element, models.Model],
            super()._get_view(view_id, view_type, **options),  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        )
        for page in architecture.iterfind(".//page[@name='external_ids']"):
            page.set("groups", CONTACT_ID_GROUPS)
            ids_list = page.find("field[@name='external_ids']/list")
            if ids_list is not None:
                etree.SubElement(
                    ids_list, "field", name="launchplane_profile_url", widget="url", invisible="not launchplane_profile_url"
                )
        for button in architecture.iterfind(".//button[@name='action_view_external_ids']"):
            button.set("groups", CONTACT_ID_GROUPS)
        return architecture, view


class ExternalId(models.Model):
    _inherit = "external.id"

    launchplane_profile_url = fields.Char(string="GitHub profile", compute="_compute_launchplane_profile_url")

    @api.depends("res_model", "system_id.code", "external_id")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_launchplane_profile_url(self) -> None:
        for row in self:
            github_contact = row["res_model"] == "res.partner" and row["system_id"]["code"] == "github"
            # noinspection PyUnresolvedReferences
            row["launchplane_profile_url"] = row.get_url("profile") if github_contact else False  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
