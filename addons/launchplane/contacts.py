from typing import cast

from lxml import etree

# noinspection PyProtectedMember
from lxml.etree import _Element as Element  # pyright: ignore[reportPrivateUsage]
from odoo import api, fields, models
from odoo.exceptions import UserError

CONTACT_STAFF_GROUPS = "launchplane.group_staff,launchplane.group_director,base.group_system"


class Contact(models.Model):
    _name = "res.partner"
    _inherit = ("res.partner", "external.id.mixin")

    external_ids = fields.One2many(groups=CONTACT_STAFF_GROUPS)
    external_ids_count = fields.Integer(groups=CONTACT_STAFF_GROUPS)
    comment = fields.Html(groups=CONTACT_STAFF_GROUPS)
    launchplane_private_notes = fields.Text(string="Private notes", groups="launchplane.group_director", copy=False)
    launchplane_release_calendar_id = fields.Many2one(
        "resource.calendar", string="Business hours", groups="base.group_system", ondelete="restrict", copy=False
    )
    launchplane_release_any_time = fields.Boolean(string="Any time", groups="base.group_system", copy=False)
    _release_hours = models.Constraint(
        "CHECK (NOT launchplane_release_any_time OR launchplane_release_calendar_id IS NULL)",
        "Choose business hours or Any time, not both.",
    )

    @api.model
    def _get_view(self, view_id: int | None = None, view_type: str = "form", **options: object) -> tuple[Element, models.Model]:
        # noinspection PyUnresolvedReferences
        architecture, view = cast(
            tuple[Element, models.Model],
            super()._get_view(view_id, view_type, **options),  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        )
        for page in architecture.iterfind(".//page[@name='external_ids']"):
            page.set("groups", CONTACT_STAFF_GROUPS)
            ids_list = page.find("field[@name='external_ids']/list")
            if ids_list is not None:
                etree.SubElement(
                    ids_list, "field", name="launchplane_profile_url", widget="url", invisible="not launchplane_profile_url"
                )
        for page in architecture.iterfind(".//page[@name='internal_notes']"):
            page.set("groups", CONTACT_STAFF_GROUPS)
        for button in architecture.iterfind(".//button[@name='action_view_external_ids']"):
            button.set("groups", CONTACT_STAFF_GROUPS)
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


class ContactMerge(models.TransientModel):
    _inherit = "base.partner.merge.automatic.wizard"

    def _update_values(self, src_partners: models.BaseModel, dst_partner: models.BaseModel) -> None:
        src_partners.check_access("read")
        # noinspection PyUnresolvedReferences
        super()._update_values(src_partners, dst_partner)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        self._move_external_ids(src_partners, dst_partner)
        destination = dst_partner.sudo()
        current = destination["launchplane_private_notes"]
        notes = "\n\n".join(
            note for contact in (destination | src_partners.sudo()) if (note := contact["launchplane_private_notes"])
        )
        if notes and notes != current:
            destination.write({"launchplane_private_notes": notes})

    def _move_external_ids(self, sources: models.BaseModel, destination: models.BaseModel) -> None:
        external_ids = self.env["external.id"].sudo().with_context(active_test=False)  # pyright: ignore[reportUnknownMemberType]
        entries = external_ids.search([("res_model", "=", "res.partner"), ("res_id", "in", (sources | destination).ids)])
        moving = entries.filtered_domain([("res_id", "in", sources.ids)])
        if not moving:
            return
        if len({(entry["system_id"], entry["resource"]) for entry in entries}) != len(entries):
            raise UserError(
                self.env._(  # pyright: ignore[reportUnknownMemberType]
                    "These contacts have multiple IDs for the same external system and resource. "
                    "Give the IDs different resources in External IDs, then merge again."
                )
            )
        moving.write({"res_id": destination.id})
        destination.invalidate_recordset(["external_ids", "external_ids_count"])
