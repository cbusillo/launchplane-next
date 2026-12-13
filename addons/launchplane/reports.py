from datetime import UTC, datetime
from typing import Any, Literal, Self

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from launchplane.judge import Work
from launchplane.public_check import public_url
from launchplane.record import Stands

from .description import Description

PRELAUNCH = "prelaunch"
FIRST_LIVE_RELEASE = "first_live_release"
LIVE = "live"
PRODUCTION_USES = [(PRELAUNCH, "Prelaunch"), (FIRST_LIVE_RELEASE, "First live release"), (LIVE, "Live")]


class Product(models.Model):
    _name = "launchplane.product"
    _description = "Launchplane Product"
    _order = "name, id"

    team_id = fields.Many2one("helpdesk.ticket.team", required=True, ondelete="restrict", copy=False)
    name = fields.Char(compute="_compute_name", inverse="_inverse_name", store=True, required=True, copy=True)
    label = fields.Char(string="Display label")
    description = Description()
    sizing_lines = fields.Text(compute="_compute_sizing_lines", groups="base.group_system")
    public_address = fields.Char(string="Public production address", groups="base.group_system", copy=False)
    production_use = fields.Selection(PRODUCTION_USES, default=LIVE, required=True, copy=False, groups="base.group_system")  # pyright: ignore[reportArgumentType]
    director_standing = fields.Boolean(string="Director's standing acceptance", groups="base.group_system", copy=False)
    releases_held = fields.Boolean(string="Hold releases", groups="base.group_system", copy=False)
    backup_binding = fields.Char(string="Host backup binding", groups="base.group_system", copy=False)
    host_id = fields.Many2one("launchplane.host", ondelete="restrict", groups="base.group_system")
    _unique_name = models.Constraint("unique(name)", "A product name identifies one product.")
    client_id = fields.Many2one(
        related="team_id.portal_partner_id", string="Client", readonly=False, store=True, required=True, copy=True
    )
    responsible_id = fields.Many2one(
        related="team_id.user_id", string="Report owner", readonly=False, store=True, required=True, copy=True
    )
    _unique_team = models.Constraint("UNIQUE(team_id)", "A Helpdesk team can represent only one product.")

    def standing_first_live(self) -> bool:
        return self.production_use == FIRST_LIVE_RELEASE and bool(self.director_standing)

    @api.constrains("director_standing")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _check_standing(self) -> None:
        directors = self.env.ref("launchplane.group_director").sudo()["user_ids"]["partner_id"]
        for product in self:
            if product.director_standing and product["client_id"] not in directors:
                # noinspection PyProtectedMember
                raise ValidationError(self.env._("Standing acceptance requires the Director as the recorded Client."))  # pyright: ignore[reportUnknownMemberType]

    @api.constrains("public_address")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _check_public_address(self) -> None:
        for product in self:
            if address := product.public_address:
                try:
                    public_url(address)
                except ValueError:
                    # noinspection PyProtectedMember
                    raise ValidationError(
                        self.env._("Enter a public HTTPS address without sign-in details, a query, or a fragment.")  # pyright: ignore[reportUnknownMemberType]
                    ) from None

    @api.depends("team_id.name")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_name(self) -> None:
        for product in self:
            product["name"] = product["team_id"].with_context(lang="en_US").name

    def _inverse_name(self) -> None:
        for product in self:
            product["team_id"].with_context(lang="en_US").name = product["name"]

    @api.depends("name", "label")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_display_name(self) -> None:
        for product in self:
            product.display_name = product.label or product.name

    @api.depends_context("uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_sizing_lines(self) -> None:
        from .sizing_status import sizing_lines

        for product in self:
            product.sizing_lines = sizing_lines(self.env, product) if product.id else ""

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        from .people import is_director

        vals_list = [self._add_missing_default_values(values) for values in vals_list]
        if any(values.get("production_use", LIVE) != LIVE for values in vals_list) and not (self.env.su or is_director(self.env)):
            # noinspection PyProtectedMember
            raise AccessError(self.env._("Only the Director can choose Prelaunch or request the first live release."))  # pyright: ignore[reportUnknownMemberType]
        for values in vals_list:
            if not values.get("team_id"):
                team = self.env["helpdesk.ticket.team"].create({"name": values.get("name"), "user_id": values.get("responsible_id")})
                values["team_id"] = team.id
        # noinspection PyTypeChecker
        return super().create(vals_list)

    def unlink(self) -> Literal[True]:
        teams = self["team_id"]
        with self.env.cr.savepoint():
            result = super().unlink()
            teams.write({"active": False, "show_in_portal": False, "portal_partner_id": False})
        return result

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if "team_id" in vals and self.filtered_domain([("team_id", "!=", vals["team_id"])]):
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("Edit the name or owner on this product to update its team."))  # pyright: ignore[reportUnknownMemberType]
        if {"director_standing", "releases_held", "production_use"} & vals.keys():
            self["team_id"]._lock_release()  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
        if "production_use" in vals:
            self._check_production_use_change(vals["production_use"])
        result = super().write(vals)
        if vals.get("production_use") == PRELAUNCH:
            self.env["launchplane.merge.receipt"].sudo().search(
                [
                    ("product_id", "in", self.ids),
                    ("review_until", "!=", False),
                    ("finished", "=", False),
                    ("merge_attempt", "=", False),
                ]
            ).write({"finished": True, "review_ended": datetime.now(UTC).replace(tzinfo=None)})
        return result

    def _check_production_use_change(self, target: object) -> None:
        from .people import is_director
        from .requests import MoveRequest, records

        self.invalidate_recordset(["production_use"])
        changed = self.filtered(lambda product: product.production_use != target)
        if not changed or self.env.su:
            return
        if not is_director(self.env) or target == LIVE:
            # noinspection PyProtectedMember
            message = self.env._("The Director requests the first live release. Launchplane marks Live after it succeeds.")  # pyright: ignore[reportUnknownMemberType]
            raise AccessError(message)
        if target == FIRST_LIVE_RELEASE and any(product.production_use == LIVE for product in changed):
            # noinspection PyProtectedMember
            message = self.env._("Choose Prelaunch on an eligible product before requesting its first live release.")  # pyright: ignore[reportUnknownMemberType]
            raise ValidationError(message)
        if target == PRELAUNCH and records(self.env, MoveRequest).sudo().search_count(
            [
                ("product_id", "in", changed.ids),
                ("lane", "=", "production"),
                ("work", "=", Work.MOVE.value),
                ("release_review_id", "!=", False),
                ("release_review_id.production_use", "!=", PRELAUNCH),
                "|",
                ("stands", "in", [Stands.WAITING.value, Stands.WORKING.value]),
                ("release_verdict", "=", "committed"),
            ],
            limit=1,
        ):
            # noinspection PyProtectedMember
            message = self.env._(  # pyright: ignore[reportUnknownMemberType]
                "Cancel pending Client releases before choosing Prelaunch. A committed Client release keeps this gate."
            )
            raise ValidationError(message)


class Team(models.Model):
    _inherit = "helpdesk.ticket.team"

    launchplane_product_ids = fields.One2many("launchplane.product", "team_id", bypass_search_access=True)

    def _lock_release(self) -> None:
        self.env.cr.execute("SELECT id FROM helpdesk_ticket_team WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE", [self.ids])  # pyright: ignore[reportUnknownMemberType]

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if {"name", "portal_partner_id", "user_id"} & vals.keys():
            products = self.sudo()["launchplane_product_ids"]
            if products and not self.env.is_admin():
                # noinspection PyProtectedMember
                raise AccessError(self.env._("Only an administrator can change a product team's name, Client or owner."))  # pyright: ignore[reportUnknownMemberType]
            if products and "portal_partner_id" in vals:
                self._lock_release()
                self.invalidate_recordset(["portal_partner_id"])
                changed = self.filtered_domain([("portal_partner_id", "!=", vals["portal_partner_id"])])
                changed.sudo()["launchplane_product_ids"].write({"director_standing": False})
        return super().write(vals)


class Ticket(models.Model):
    _inherit = "helpdesk.ticket"

    launchplane_product_id = fields.Many2one(
        "launchplane.product", compute="_compute_product", store=True, ondelete="restrict", index=True
    )

    launchplane_request_id = fields.Many2one("launchplane.request", string="Reported request", readonly=True, copy=False, index=True)

    @api.constrains("launchplane_request_id", "team_id")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _check_request_product(self) -> None:
        for ticket in self.sudo():
            row = ticket["launchplane_request_id"]
            if row and (not row.product_id or row.product_id != ticket["launchplane_product_id"]):
                raise ValidationError("Choose a request for the ticket's product.")

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if "team_id" in vals and "launchplane_request_id" not in vals:
            moved = self.filtered_domain([("team_id", "!=", vals["team_id"]), ("launchplane_request_id", "!=", False)])
            if moved:
                super(Ticket, moved).write(dict(vals, launchplane_request_id=False))
                return super(Ticket, self - moved).write(vals)
        return super().write(vals)

    @api.depends("team_id.launchplane_product_ids")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_product(self) -> None:
        for ticket in self:
            ticket["launchplane_product_id"] = ticket["team_id"]["launchplane_product_ids"]
