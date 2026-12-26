from __future__ import annotations

from typing import Any, Literal, Self
from uuid import uuid4

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.public_check import lane_public_host
from launchplane.record import Stands

from .description import Description

PRELAUNCH = "prelaunch"
FIRST_LIVE_RELEASE = "first_live_release"
LIVE = "live"
PRODUCTION_USES = [(PRELAUNCH, "Prelaunch"), (FIRST_LIVE_RELEASE, "First live release"), (LIVE, "Live")]


def release_hold_revision(product: Product) -> str:
    if not product["releases_held"]:
        return ""
    return str(product.sudo()["release_hold_marker"] or product.id)


class LaneAddress(models.Model):
    _name = "launchplane.lane.address"
    _description = "Reserved lane hostname"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="cascade")
    hostname = fields.Char(required=True)

    _one_lane = models.Constraint("unique(hostname)", "Another lane already uses this hostname.")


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
    testing_address = fields.Char(string="Testing address", groups="base.group_system", copy=False)
    check_gap_notified = fields.Boolean(readonly=True, groups=".", copy=False)
    production_use = fields.Selection(PRODUCTION_USES, default=LIVE, required=True, copy=False, groups="base.group_system")  # pyright: ignore[reportArgumentType]
    releases_held = fields.Boolean(string="Hold releases", groups="base.group_system", copy=False)
    release_hold_marker = fields.Char(readonly=True, copy=False, groups=fields.NO_ACCESS)
    backup_binding = fields.Char(string="Host backup binding", groups="base.group_system", copy=False)
    has_production_secrets = fields.Boolean(compute="_compute_production_secrets", groups="base.group_system")
    production_secrets_waiting = fields.Boolean(compute="_compute_production_secrets", groups="base.group_system")
    host_id = fields.Many2one("launchplane.host", ondelete="restrict", groups="base.group_system")
    seat_user_ids = fields.Many2many(
        "res.users",
        "launchplane_seat_product_rel",
        "product_id",
        "user_id",
        groups="base.group_system",
        copy=False,
    )
    _unique_name = models.Constraint("unique(name)", "A product name identifies one product.")
    client_id = fields.Many2one(
        related="team_id.portal_partner_id", string="Client", readonly=False, store=True, required=True, copy=True
    )
    responsible_id = fields.Many2one(
        related="team_id.user_id", string="Report owner", readonly=False, store=True, required=True, copy=True
    )
    _unique_team = models.Constraint("UNIQUE(team_id)", "A Helpdesk team can represent only one product.")

    def assign_lane_host(self, lane: str, host: str) -> None:
        from .operations import OperationsUnavailable, call_operation

        self.ensure_one()
        try:
            reply = call_operation(self.env, "placement", {"product": self.ids[0], "lane": lane, "host": host}, seconds=125)
        except OperationsUnavailable:
            raise UserError("Could not confirm the placement. Read the lane and retry.") from None
        if reply.status != 200:
            problem = reply.body.get("error") if isinstance(reply.body, dict) else None
            raise UserError(problem if isinstance(problem, str) else "Could not assign the lane host.")

    def _lane_hosts(self) -> set[str]:
        production = lane_public_host(self.public_address or None)
        testing = lane_public_host(self.testing_address or None)
        alias = self["description"].get("production_alias") if self["description"] else None
        if (self.testing_address and (not testing or testing == production)) or (
            alias and (not production or alias in (production, testing))
        ):
            raise ValueError
        return {host for host in (production, testing, alias) if isinstance(host, str)}

    @api.constrains("public_address", "testing_address", "description")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _check_public_addresses(self) -> None:
        for product in self:
            product._reserve_lane_hosts()

    def _reserve_lane_hosts(self) -> None:
        try:
            hosts = self.sudo()._lane_hosts()
        except ValueError:
            # noinspection PyProtectedMember
            raise ValidationError(
                self.env._("Use separate DNS names. A production alias requires a public address.")  # pyright: ignore[reportUnknownMemberType]
            ) from None
        if hosts:
            other_products = self.sudo().search([("id", "!=", self.id)])
            if any(hosts & product._lane_hosts() for product in other_products):
                # noinspection PyProtectedMember
                raise ValidationError(self.env._("Another lane already uses this hostname."))  # pyright: ignore[reportUnknownMemberType]
        claims = self.env["launchplane.lane.address"].sudo()
        existing = claims.search([("product_id", "=", self.id)])
        missing = hosts - set(existing.mapped("hostname"))
        existing.filtered(lambda claim: claim["hostname"] not in hosts).unlink()
        claims.create([{"product_id": self.id, "hostname": host} for host in sorted(missing)])

    @api.depends("description")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    @api.depends_context("uid")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_production_secrets(self) -> None:
        from odoo.http import request

        from .production_secrets import declared_names, worker_settings
        from .rollback import signed_in_director

        director = bool(request and signed_in_director())
        for product in self:
            product.has_production_secrets = False
            product.production_secrets_waiting = False
            if director:
                try:
                    product.has_production_secrets = bool(declared_names(product))
                except ProductError:
                    continue
            if product.has_production_secrets:
                reply = worker_settings(self.env, str(product.name), "pending")
                product.production_secrets_waiting = (
                    reply.status == 200 and isinstance(reply.body, dict) and reply.body.get("pending") is True
                )

    def restart_web(self, workers: int | None = None, memory_mib: int | None = None) -> int:
        from .sizing_status import request_restart

        self.ensure_one()
        return request_restart(self, workers, memory_mib)

    def action_production_secrets(self) -> dict[str, object]:
        from .people import is_director

        self.ensure_one()
        if not is_director(self.env):
            raise AccessError(self.env._("Only the Director can enter production secrets."))  # pyright: ignore[reportUnknownMemberType]
        return {"type": "ir.actions.act_url", "url": f"/products/{self.id}/production-secrets", "target": "self"}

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
        if {"releases_held", "production_use", "public_address"} & vals.keys():
            self["team_id"]._lock_release()  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
        if "production_use" in vals:
            self._check_production_use_change(vals["production_use"])
        newly_held = self.browse()
        if vals.get("releases_held"):
            self.invalidate_recordset(["releases_held"])
            newly_held = self.filtered(lambda product: not product.releases_held)
        saved = super().write(vals)
        if newly_held:
            super(Product, newly_held.sudo()).write({"release_hold_marker": uuid4().hex})
        if vals.get("production_use", LIVE) != LIVE:
            self.sudo().filtered("check_gap_notified").check_gap_notified = False
        return saved

    def _check_production_use_change(self, target: object) -> None:
        from .people import is_director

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
        if target == PRELAUNCH and has_client_release(changed):
            # noinspection PyProtectedMember
            message = self.env._(  # pyright: ignore[reportUnknownMemberType]
                "Cancel pending Client releases before choosing Prelaunch. A committed Client release keeps this gate."
            )
            raise ValidationError(message)


def has_client_release(changed: Product) -> bool:
    from .requests import MoveRequest, records

    return bool(
        records(changed.env, MoveRequest)
        .sudo()
        .search_count(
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
        )
    )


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
