from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, Self, cast
from uuid import uuid4

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from psycopg2.errors import ForeignKeyViolation

from launchplane.judge import Work
from launchplane.public_check import lane_public_host
from launchplane.record import Stands

from .description import Description

PRELAUNCH = "prelaunch"
FIRST_LIVE_RELEASE = "first_live_release"
LIVE = "live"
PRODUCTION_USES = [(PRELAUNCH, "Prelaunch"), (FIRST_LIVE_RELEASE, "Going live"), (LIVE, "Live")]


def release_hold_revision(product: Product) -> str:
    if not product["releases_held"]:
        return ""
    return str(product.sudo()["release_hold_marker"] or product.id)


ARCHIVED_TOO = ("active", "in", [True, False])


# A server and a running request know a site by its name, archived or not.
def product_named(env: api.Environment, name: str) -> Product:
    domain = fields.Domain([("name", "=", name), ARCHIVED_TOO])
    # noinspection PyTypeChecker
    return env["launchplane.product"].search(domain, limit=1)  # pyright: ignore[reportReturnType]


class LaneAddress(models.Model):
    _name = "launchplane.lane.address"
    _description = "Reserved lane hostname"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="cascade")
    hostname = fields.Char(required=True)

    _one_lane = models.Constraint("unique(hostname)", "Another site already uses this address.")


class Product(models.Model):
    _name = "launchplane.product"
    _description = "Launchplane Product"
    _order = "name, id"

    active = fields.Boolean(default=True, copy=False)
    team_id = fields.Many2one("helpdesk.ticket.team", required=True, ondelete="restrict", copy=False)
    name = fields.Char(compute="_compute_name", inverse="_inverse_name", store=True, required=True, copy=True)
    label = fields.Char(string="Shown as")
    description = Description()
    sizing_lines = fields.Text(compute="_compute_sizing_lines", groups="base.group_system")
    public_address = fields.Char(string="Website", groups="base.group_system", copy=False)
    testing_address = fields.Char(string="Testing", groups="base.group_system", copy=False)
    preview_address = fields.Char(string="Previews", groups="base.group_system", copy=False)
    check_gap_notified = fields.Boolean(readonly=True, groups=".", copy=False)
    testing_refused = fields.Char(readonly=True, groups=".", copy=False)
    production_use = fields.Selection(
        PRODUCTION_USES,  # pyright: ignore[reportArgumentType]
        string="Stage",
        default=LIVE,
        required=True,
        copy=False,
        groups="base.group_system",
    )
    merges_finished = fields.Boolean(
        string="Merge finished changes",
        help="Once its agent says a change is ready, and small Renovate updates. Only where the Director is the Client.",
        groups="base.group_system",
        copy=False,
    )
    releases_held = fields.Boolean(string="Hold releases", groups="base.group_system", copy=False)
    release_hold_marker = fields.Char(readonly=True, copy=False, groups=fields.NO_ACCESS)
    release_hold_since = fields.Datetime(readonly=True, copy=False, groups="base.group_system")
    release_hold_by_id = fields.Many2one("res.users", readonly=True, copy=False, ondelete="set null", groups="base.group_system")
    backup_binding = fields.Char(string="Backup file", groups="base.group_system", copy=False)
    host_id = fields.Many2one("launchplane.host", ondelete="restrict", groups="base.group_system")
    seat_user_ids = fields.Many2many(
        "res.users",
        "launchplane_seat_product_rel",
        "product_id",
        "user_id",
        groups="base.group_system",
        copy=False,
    )
    _unique_name = models.Constraint("unique(name)", "Another site has this name. It may be archived.")
    client_id = fields.Many2one(
        related="team_id.portal_partner_id", string="Client", readonly=False, store=True, required=True, copy=True
    )
    responsible_id = fields.Many2one(
        related="team_id.user_id", string="Reports to", readonly=False, store=True, required=True, copy=True
    )
    _unique_team = models.Constraint("UNIQUE(team_id)", "That team already has a site.")

    def assign_lane_host(self, lane: str, host: str) -> None:
        from .operations import OperationsUnavailable, call_operation

        self.ensure_one()
        try:
            reply = call_operation(self.env, "placement", {"product": self.ids[0], "lane": lane, "host": host}, seconds=125)
        except OperationsUnavailable:
            raise UserError("No answer. Check the lane and try again.") from None
        if reply.status != 200:
            problem = reply.body.get("error") if isinstance(reply.body, dict) else None
            raise UserError(problem if isinstance(problem, str) else "Couldn't assign the host.")

    def _lane_hosts(self) -> set[str]:
        production = lane_public_host(self.public_address or None)
        testing = lane_public_host(self.testing_address or None)
        previews = lane_public_host(self.preview_address or None)
        alias = self["description"].get("production_alias") if self["description"] else None
        hosts = [host for host in (production, testing, previews, alias) if isinstance(host, str)]
        unusable = (self.testing_address and not testing) or (self.preview_address and not previews) or (alias and not production)
        if unusable or len(set(hosts)) < len(hosts):
            raise ValueError("Each address needs its own name. A second address needs a website address.")
        return set(hosts)

    @api.constrains("active", "public_address", "testing_address", "preview_address", "description")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _check_public_addresses(self) -> None:
        for product in self:
            product._reserve_lane_hosts()

    def _reserve_lane_hosts(self) -> None:
        try:
            hosts = self.sudo()._lane_hosts() if self.active else set[str]()
        except ValueError as error:
            raise ValidationError(str(error)) from None
        if hosts:
            other_products = self.sudo().search([("id", "!=", self.id), ("active", "=", True)])
            if any(hosts & product._lane_hosts() for product in other_products):
                # noinspection PyProtectedMember
                raise ValidationError(self.env._("Another site already uses this address."))  # pyright: ignore[reportUnknownMemberType]
        claims = self.env["launchplane.lane.address"].sudo()
        existing = claims.search([("product_id", "=", self.id)])
        missing = hosts - set(existing.mapped("hostname"))
        existing.filtered(lambda claim: claim["hostname"] not in hosts).unlink()
        claims.create([{"product_id": self.id, "hostname": host} for host in sorted(missing)])

    def action_production_secrets(self) -> dict[str, object]:
        from .people import is_director

        self.ensure_one()
        if not is_director(self.env):
            raise AccessError(self.env._("Only the Director can do this."))  # pyright: ignore[reportUnknownMemberType]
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
            raise AccessError(self.env._("Only the Director can do this."))  # pyright: ignore[reportUnknownMemberType]
        for values in vals_list:
            if not values.get("team_id"):
                team = self.env["helpdesk.ticket.team"].create({"name": values.get("name"), "user_id": values.get("responsible_id")})
                values["team_id"] = team.id
        # noinspection PyTypeChecker
        return super().create(vals_list)

    def unlink(self) -> Literal[True]:
        teams = self["team_id"]
        try:
            with self.env.cr.savepoint():
                super().unlink()
        except ForeignKeyViolation:
            # noinspection PyProtectedMember
            raise UserError(self.env._("A site with history can't be deleted. Archive it instead.")) from None  # pyright: ignore[reportUnknownMemberType]
        teams.unlink()
        return True

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if "team_id" in vals and self.filtered_domain([("team_id", "!=", vals["team_id"])]):
            # noinspection PyProtectedMember
            raise ValidationError(self.env._("Change the name or owner here, not on the team."))  # pyright: ignore[reportUnknownMemberType]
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
            super(Product, newly_held.sudo()).write(
                {
                    "release_hold_marker": uuid4().hex,
                    "release_hold_since": fields.Datetime.now(),  # pyright: ignore[reportUnknownMemberType]
                    "release_hold_by_id": self.env.uid,
                }
            )
        if vals.get("production_use", LIVE) != LIVE:
            self.sudo().filtered("check_gap_notified").check_gap_notified = False
        return saved

    @api.readonly
    def archive_notice(self) -> str:
        from .home import production_targets

        self.ensure_one()
        self.check_access("write")
        # noinspection PyProtectedMember
        say = cast(Callable[..., str], self.env._)  # pyright: ignore[reportUnknownMemberType]
        notices: list[str] = []
        if self.production_use == LIVE and self.ids[0] in production_targets(self.sudo().env):
            live = "%s is live. It keeps running, but Launchplane stops checking it and won't tell you if it goes down."
            notices.append(say(live, self.display_name))
        if self._may_be_on_a_server():
            notices.append(say("Anything running on our server keeps running there."))
        return " ".join(notices)

    def _may_be_on_a_server(self) -> bool:
        from .inventory import InventoryUnavailable, LaneInventory, read_snapshot

        try:
            snapshot = read_snapshot(self.env)
            if self.ids[0] in snapshot.lanes.values():
                return True
            unread = bool(LaneInventory.model_validate_json(snapshot.body).host_errors)
        except InventoryUnavailable:
            unread = True
        return unread and bool(self.env["launchplane.lane.registration"].search_count([("product_id", "in", self.ids)], limit=1))

    def _check_production_use_change(self, target: object) -> None:
        from .people import is_director

        self.invalidate_recordset(["production_use"])
        changed = self.filtered(lambda product: product.production_use != target)
        if not changed or self.env.su:
            return
        if not is_director(self.env):
            # noinspection PyProtectedMember
            raise AccessError(self.env._("Only the Director can do this."))  # pyright: ignore[reportUnknownMemberType]
        if target == PRELAUNCH and has_client_release(changed):
            # noinspection PyProtectedMember
            message = self.env._(  # pyright: ignore[reportUnknownMemberType]
                "Not while a Client release is pending or done."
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

    launchplane_product_ids = fields.One2many(
        "launchplane.product", "team_id", bypass_search_access=True, context={"active_test": False}
    )

    def _lock_release(self) -> None:
        self.env.cr.execute("SELECT id FROM helpdesk_ticket_team WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE", [self.ids])  # pyright: ignore[reportUnknownMemberType]

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if {"name", "portal_partner_id", "user_id"} & vals.keys():
            products = self.sudo()["launchplane_product_ids"]
            if products and not self.env.is_admin():
                # noinspection PyProtectedMember
                raise AccessError(self.env._("Only an administrator can do this."))  # pyright: ignore[reportUnknownMemberType]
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
                raise ValidationError("That request is for another site.")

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
