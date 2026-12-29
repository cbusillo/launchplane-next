from typing import cast

from lxml.etree import ElementBase
from odoo import api, fields, models

LOOKS = [("attention", "Needs a look"), ("calm", "Calm")]
LANES = ("preview", "testing", "production")
TROUBLE = ("Down", "Release failed", "Stuck", "Backup overdue")


class HomeTrial(models.Model):
    _name = "launchplane.home.trial"
    _description = "Sample site on the trial Home"
    _order = "production_in_trouble desc, sequence"

    day = fields.Selection([("good", "Good day"), ("bad", "Bad day")], required=True)  # pyright: ignore[reportArgumentType]
    sequence = fields.Integer()
    name = fields.Char(required=True)
    kind = fields.Char()
    client = fields.Char()
    changed = fields.Boolean()
    preview_state = fields.Char()
    preview_what = fields.Char()
    preview_age = fields.Char()
    testing_state = fields.Char()
    testing_what = fields.Char()
    testing_age = fields.Char()
    production_state = fields.Char()
    production_what = fields.Char()
    production_age = fields.Char()
    week_uptime = fields.Float()
    week_line = fields.Char()
    week_summary = fields.Char()
    backup = fields.Char()
    last_check = fields.Char()
    tickets = fields.Integer()
    problems = fields.Json()
    releases = fields.Json()
    starts_open = fields.Boolean()
    ask_count = fields.Integer(compute="_compute_attention", store=True)
    look = fields.Selection(LOOKS, compute="_compute_attention", store=True)  # pyright: ignore[reportArgumentType]
    production_in_trouble = fields.Boolean(compute="_compute_attention", store=True)

    @api.depends("preview_state", "testing_state", "production_state")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_attention(self) -> None:
        for site in self:
            site.ask_count = sum(site[f"{lane}_state"] in (*TROUBLE, "Awaiting approval") for lane in LANES)
            site.look = "attention" if site.ask_count else "calm"
            site.production_in_trouble = site.production_state in TROUBLE

    @api.model
    def _get_view(self, view_id: int | None = None, view_type: str = "form", **options: object) -> tuple[ElementBase, models.Model]:
        arch, view = cast(
            tuple[ElementBase, models.Model],
            super()._get_view(view_id, view_type, **options),  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        )
        if view_type == "kanban" and options.get("mobile"):
            arch.set("default_group_by", "look")
        return arch, view

    @api.model
    def retrieve_dashboard(self, day: str) -> dict[str, int | float]:
        sites = self.search([("day", "=", day)])
        live = sites.filtered(lambda site: site.production_state != "Not live")
        changed = sites.filtered("changed")
        failed = changed.filtered(lambda site: site.production_state == "Release failed")
        return {
            "needs_you": len(sites.filtered("ask_count")),
            "down": len(live.filtered(lambda site: site.production_state == "Down")),
            "week": round(sum(site.week_uptime for site in live) / len(live), 2) if live else 0,
            "live": len(live),
            "healthy": len(live.filtered(lambda site: site.production_state not in ("Down", "Stuck"))),
            "not_live": len(sites - live),
            "releases": len(changed - failed),
            "failed": len(failed),
        }

    def action_sample(self) -> dict[str, object]:
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"message": self.env._("Sample data. Nothing ran."), "type": "info"},  # pyright: ignore[reportUnknownMemberType]
        }
