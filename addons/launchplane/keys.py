from __future__ import annotations

import logging
import os
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, Self, cast
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID

from launchplane.container_host import odoo_bundle_root
from launchplane.instance import is_test_copy
from launchplane.record import Gate, RecordError, Refused, Stands, key_digest
from launchplane.sealed import ROOT_KEY_NAME, CannotOpen, lock, make_root_key, public_half, read_root_key, unlock

from .boundary import process_secrets
from .description import product_description
from .hosts import lane_host
from .reports import Product
from .requests import MoveRequest, records
from .reviews import review_lock
from .rollback import signed_in_director
from .store import RequestStore

_logger = logging.getLogger(__name__)
PUBLIC_HALF: Final = "launchplane.keys.public"
MAX_VALUE: Final = 4096
SHORTEST_HIDDEN: Final = 8
RENEW_BEFORE: Final = timedelta(days=30)
IN_PROGRESS: Final = (Stands.WAITING, Stands.WORKING)
NOT_SET, IN_USE, NOT_APPLIED, ON_SERVER = "missing", "used", "waiting", "server"
STATES: Final = {NOT_SET: "Not set", IN_USE: "In use", NOT_APPLIED: "New one not applied", ON_SERVER: "Kept on the server"}
# Launchplane's own keys that the worker uses: the file each came from, its name in the list and what it's for. An addon
# with a key of its own adds it here.
OWN_KEYS: Final[dict[str, tuple[Path, str, str]]] = {
    "release-mail": (
        Path("/run/secrets/launchplane-mail/resend-key"),
        "Resend, release emails",
        "Asks a Client to approve a release",
    ),
    "alerts": (Path("/run/secrets/launchplane-alerts/discord-webhook"), "Discord, alerts", "Tells you when a site is down"),
}


def parameters_of(env: api.Environment) -> Any:  # noqa: ANN401 Odoo's own model
    return cast(Any, env["ir.config_parameter"].sudo())


def right_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def saved_now(_values: models.BaseModel) -> datetime:
    return right_now()


# Which value is in use follows from the releases and the sets, so Odoo can't tell by itself that it changed.
def forget_use(env: api.Environment) -> None:
    records(env, KeyValue).invalidate_model(["used", "waiting", "standing"])
    records(env, Key).invalidate_model(["replaced", "state"])


def require_director() -> None:
    if not signed_in_director():
        raise AccessError("Only the signed-in Director can change a key.")


def value_bytes(text: str) -> bytes:
    # From here on the value is hidden wherever Launchplane writes text, as the worker does with one it opens. A slip of a
    # few characters is no key, and hiding it would tear holes into ordinary words.
    if len(text) >= SHORTEST_HIDDEN:
        process_secrets.note([text])
    if re.search(r"[\r\n\0]", text):
        raise UserError("The key must be one line.")
    data = text.encode()
    if not 0 < len(data) <= MAX_VALUE:
        raise UserError("That key is too long." if data else "Paste the new key.")
    return data


class Key(models.Model):
    _name = "launchplane.key"
    _description = "Key"
    _order = "site, name"

    name = fields.Char("Key", required=True)
    purpose = fields.Char("What it's for")
    maker = fields.Char("Who can make a new one")
    product_id = fields.Many2one("launchplane.product", "Product", readonly=True, ondelete="cascade", index=True)
    site = fields.Char(compute="_compute_site", store=True)
    # The name the site asks for, or the one Launchplane uses for a key of its own.
    field_name = fields.Char("Name on the site", required=True, readonly=True)
    on_server = fields.Boolean(readonly=True)
    # For a key of Launchplane's own. What needs it stays off until this is taken back.
    stopped = fields.Boolean("Stop using it")
    end_date = fields.Date("Ends")
    value_ids = fields.One2many("launchplane.key.value", "key_id", "Saved keys", readonly=True)
    replaced = fields.Datetime(compute="_compute_state")
    state = fields.Selection(
        list(STATES.items()),  # pyright: ignore[reportArgumentType]
        compute="_compute_state",
    )
    renew = fields.Boolean(compute="_compute_renew", search="_search_renew")
    new_value = fields.Char(compute="_compute_new_value", inverse="_inverse_new_value")
    _one_name = models.UniqueIndex("(COALESCE(product_id, 0), field_name)", "This key is in the list already.")

    @api.depends("product_id.label", "product_id.name")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_site(self) -> None:
        for key in self:
            key.site = key["product_id"]["display_name"] if key["product_id"] else "Launchplane"

    def _compute_new_value(self) -> None:
        self.new_value = False

    # The value never becomes a stored field. It is locked here and only the locked text reaches the database.
    def _inverse_new_value(self) -> None:
        for key in self.filtered("new_value"):
            key._save(value_bytes(str(key.new_value)))

    # Odoo answers a save with the record as it stands, and the pasted value must not go back to the browser.
    def write(self, vals: dict[str, Any]) -> Literal[True]:
        if not self.env.su:
            require_director()
            if fixed := vals.keys() - {"name", "purpose", "maker", "end_date", "new_value", "stopped"}:
                raise AccessError(f"{', '.join(sorted(fixed))} of a key can't be changed.")
        # A date belongs to the value it was entered for.
        if vals.get("new_value"):
            vals = {"end_date": False} | vals
        saved = super().write(vals)
        if "new_value" in vals:
            self.invalidate_recordset(["new_value"])
        return saved

    # Just after a save the list still has the new value at its end.
    def newest(self) -> KeyValue:
        return cast(KeyValue, self["value_ids"]).sorted("saved desc, id desc")[:1]

    def _save(self, value: bytes) -> None:
        self.ensure_one()
        if self.on_server:
            raise UserError("This key is kept on the server.")
        public = parameters_of(self.env).get_str(PUBLIC_HALF)
        if not public:
            raise UserError("Launchplane isn't ready to save keys yet. Try again in a minute.")
        sealed = {"key_id": self.id, "sealed": lock(value, public), "saved_by_id": self.env.uid}
        saved = records(self.env(su=True, context={}), KeyValue).create(sealed)
        if self["product_id"]:
            sets_of(self["product_id"]).stage(saved)
        forget_use(self.env)

    @api.depends("value_ids", "value_ids.used", "value_ids.waiting", "on_server", "stopped")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_state(self) -> None:
        for key in self:
            used = key["value_ids"].filtered("used")
            key["replaced"] = used[:1]["saved"]
            waiting = key["value_ids"].filtered("waiting")
            settled = IN_USE if used and not key.stopped else NOT_SET
            key.state = ON_SERVER if key.on_server else NOT_APPLIED if waiting else settled

    @api.depends("end_date")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_renew(self) -> None:
        soon = fields.Date.context_today(self) + RENEW_BEFORE
        for key in self:
            key.renew = bool(key["end_date"] and cast(date, key["end_date"]) <= soon)

    def _search_renew(self, operator: str, value: object) -> fields.Domain:
        if operator != "in":
            return NotImplemented
        return fields.Domain("end_date", "<=", fields.Date.context_today(self) + RENEW_BEFORE)

    def action_apply(self) -> dict[str, Any]:
        self.ensure_one()
        return sets_of(self["product_id"]).apply(self.env)

    def action_discard(self) -> None:
        self.ensure_one()
        sets_of(self["product_id"]).discard()


class ProductKeys(models.Model):
    _inherit = "launchplane.product"

    key_ids = fields.One2many("launchplane.key", "product_id", "Keys", groups="launchplane.group_director")

    @api.model_create_multi
    def create(self, vals_list: list[dict[str, Any]]) -> Self:
        made = super().create(vals_list)
        made._list_keys()
        return made

    def write(self, vals: dict[str, Any]) -> Literal[True]:
        saved = super().write(vals)
        if "description" in vals:
            self._list_keys()
        return saved

    # Every key the product asks for has a row, so the Director sees what is missing and can add it.
    def _list_keys(self) -> None:
        keys = records(self.env(su=True, context={}), Key)
        for product in self:
            description = product_description(product["description"])
            known = set(keys.search([("product_id", "=", product.id)]).mapped("field_name"))
            keys.create(
                [{"product_id": product.id, "field_name": name, "name": name} for name in sorted(description.private_names - known)]
            )


class KeyValue(models.Model):
    _name = "launchplane.key.value"
    _description = "Saved Key"
    _order = "saved desc, id desc"

    key_id = fields.Many2one("launchplane.key", required=True, readonly=True, ondelete="cascade", index=True)
    sealed = fields.Text(required=True, readonly=True, groups=fields.NO_ACCESS)
    saved = fields.Datetime(required=True, readonly=True, default=saved_now)
    saved_by_id = fields.Many2one("res.users", readonly=True, ondelete="set null")
    set_ids = fields.Many2many("launchplane.key.set", readonly=True)
    used = fields.Boolean(compute="_compute_use")
    waiting = fields.Boolean(compute="_compute_use")
    standing = fields.Char("State", compute="_compute_standing")

    def _compute_use(self) -> None:
        for product in self["key_id"]["product_id"]:
            sets = sets_of(product)
            values = self.filtered_domain([("key_id.product_id", "=", product.id)])
            live, waiting = sets.live()["value_ids"], sets.waiting()["value_ids"]
            for value in values:
                value.used, value.waiting = value in live, value in waiting and value not in live
        # Launchplane reads the newest of its own keys each time, so that one is always in use.
        for value in self.filtered_domain([("key_id.product_id", "=", False)]):
            value.used = value.ids == cast(Key, value["key_id"]).newest().ids
            value.waiting = False

    @api.depends("used", "waiting")  # pyright: ignore[reportUnknownMemberType, reportUntypedFunctionDecorator]
    def _compute_standing(self) -> None:
        for value in self:
            value.standing = "In use" if value.used else "Not applied" if value.waiting else False

    def action_use_again(self) -> None:
        self.ensure_one()
        require_director()
        self["key_id"].sudo()["end_date"] = False
        if self["key_id"]["product_id"]:
            sets_of(self["key_id"]["product_id"]).stage(self)
        else:
            self.sudo().copy({"saved": right_now(), "saved_by_id": self.env.uid})
        forget_use(self.env)


# What a release of a site names: one value for each of its keys. A set never changes once a release has named it, so
# going back to an earlier release finds the keys it ran with.
class KeySet(models.Model):
    _name = "launchplane.key.set"
    _description = "Keys of a Release"
    _order = "id desc"

    name = fields.Char(required=True, readonly=True)
    product_id = fields.Many2one("launchplane.product", required=True, readonly=True, ondelete="cascade", index=True)
    value_ids = fields.Many2many("launchplane.key.value", readonly=True)
    # Saved and not applied. A set is never deleted, because a request that failed or was cancelled names it too.
    pending = fields.Boolean(readonly=True)
    # The set the site used when this one was saved.
    based_on_id = fields.Many2one("launchplane.key.set", readonly=True, ondelete="set null")
    _one_name = models.Constraint("unique(product_id, name)", "This set of keys is saved already.")


class SetsOf:
    def __init__(self, product: Product) -> None:
        self.product = product.sudo()
        self.sets = records(self.product.env, KeySet)

    def named(self, name: str | None) -> KeySet:
        return self.sets.search([("product_id", "=", self.product.id), ("name", "=", name)], limit=1) if name else self.sets

    def releases(self) -> MoveRequest:
        return records(self.product.env, MoveRequest).search(
            [
                ("product_id", "=", self.product.id),
                ("lane", "=", "production"),
                ("release_verdict", "=", "committed"),
                "|",
                ("stands", "=", Stands.DONE),
                "&",
                "&",
                ("stands", "=", Stands.FAILED),
                ("release_switch_sent", "=", True),
                ("release_rollback_verified", "=", False),
            ],
            order="id desc",
        )

    def source(self) -> MoveRequest:
        return self.releases()[:1]

    # A release from before the first saved change ran with the files the host operator had placed.
    @staticmethod
    def set_name(release: MoveRequest) -> str | None:
        if not release:
            return None
        description = release["accepted_description"]
        return (product_description(description).odoo_bundle if description else None) or f"original-{release.ids[0]}"

    def live(self) -> KeySet:
        return self.named(self.set_name(self.source()))

    # Only the newest set can wait. An applied one keeps its mark, and later sets stand before it.
    def waiting(self) -> KeySet:
        newest = self.sets.search([("product_id", "=", self.product.id)], limit=1)
        return newest if newest.pending and newest != self.live() else self.sets

    def changing(self) -> bool:
        return bool(
            records(self.product.env, MoveRequest).search_count(
                [("product_id", "=", self.product.id), ("settings_source_id", "!=", False), ("stands", "in", IN_PROGRESS)], limit=1
            )
        )

    # The lock keeps a second window from changing the keys between the look and the save.
    def require_change(self) -> None:
        require_director()
        review_lock(self.product)
        if self.changing():
            raise UserError("Another key change is running. Try again after it.")

    def require_current(self, waiting: KeySet) -> None:
        if waiting and waiting["based_on_id"] != self.live():
            raise UserError("The site went back to other keys after you saved this. Discard it and enter the key again.")

    def stage(self, value: KeyValue) -> None:
        self.require_change()
        value, waiting, live = value.sudo(), self.waiting(), self.live()
        self.require_current(waiting)
        values = (waiting or live)["value_ids"].filtered_domain([("key_id", "!=", value["key_id"].id)]) | value
        waiting["pending"] = False
        if values != live["value_ids"]:
            self.sets.create(
                {
                    "product_id": self.product.id,
                    "name": uuid4().hex[:30],
                    "value_ids": [fields.Command.set(values.ids)],
                    "based_on_id": live.id,
                    "pending": True,
                }
            )

    def discard(self) -> None:
        self.require_change()
        self.waiting()["pending"] = False
        forget_use(self.product.env)

    def apply(self, env: api.Environment) -> dict[str, Any]:
        require_director()
        waiting, source = self.waiting(), self.source()
        if not waiting or not source:
            raise UserError("There is no saved change to apply." if source else "Available after the first release.")
        self.require_current(waiting)
        names = product_description(self.product["description"]).private_names
        if missing := sorted(names - set(waiting["value_ids"]["key_id"].mapped("field_name"))):
            raise UserError(f"Add the missing keys first: {', '.join(missing)}.")
        host = lane_host(env, str(self.product.name), "production")
        if host is None:
            raise UserError("This site has no server yet.")
        store = RequestStore(env.registry, Gate(process_secrets), host_id=host.id, default=host.is_default)
        number, name = source.ids[0], str(waiting.name)
        try:
            request = store.admit_private_settings(
                str(self.product.name), number, name, key_digest(uuid4().hex) or "", env.uid, key="odoo_bundle"
            )
        except (Refused, RecordError) as error:
            raise UserError(str(error)) from error
        form = [[False, "form"]]
        return {"type": "ir.actions.act_window", "res_model": "launchplane.request", "res_id": request.id, "views": form}


def sets_of(product: Product) -> SetsOf:
    return SetsOf(product)


# Only the worker's container has the folder with the root key. Without a saved public half this Launchplane never had a
# root key, so the worker makes one. With one, a missing root key is lost or not mounted, and a new one would leave every
# saved key unreadable.
def ready_root_key(env: api.Environment) -> X25519PrivateKey:
    folder, parameters = odoo_bundle_root(), parameters_of(env)
    public = parameters.get_str(PUBLIC_HALF) or records(env, KeyValue).search_count([], limit=1)
    root = read_root_key(folder) if public or (folder / ROOT_KEY_NAME).exists() else make_root_key(folder)
    if not public:
        parameters.set_str(PUBLIC_HALF, public_half(root))
    elif parameters.get_str(PUBLIC_HALF) != public_half(root):
        reason = "The root key isn't the one the saved keys were locked for."
        raise CannotOpen(reason)
    return root


# A test copy and a new version on trial hold the live site's saved keys, and must never open them.
def may_open() -> bool:
    return not is_test_copy() and os.getenv("LAUNCHPLANE_PRIVATE_WORKER_CHECK") != "1"


def require_live() -> None:
    if not may_open():
        reason = "Only the live Launchplane opens saved keys."
        raise CannotOpen(reason)


def open_values(values: KeyValue) -> dict[str, bytes]:
    require_live()
    root = read_root_key(odoo_bundle_root())
    opened = {str(value["key_id"].field_name): unlock(str(value.sudo()["sealed"]), root) for value in values}
    process_secrets.note([value.decode() for value in opened.values()])
    return opened


# The keys a release names, or None for a set that is still only in its folder.
def open_set(database: str, product: str, name: str) -> dict[str, bytes] | None:
    require_live()
    # noinspection PyUnnecessaryCast
    registry = cast(Registry, Registry(database))
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, {})
        found = records(env, KeySet).search([("product_id.name", "=", product), ("name", "=", name)], limit=1)
        return open_values(found["value_ids"]) if found else None


# Until a key is in the list, its file still counts.
def open_own(registry: Registry, field_name: str) -> str:
    if not may_open():
        return ""
    try:
        with registry.cursor() as cr:
            keys = records(api.Environment(cr, SUPERUSER_ID, {}), Key)
            key = keys.search([("product_id", "=", False), ("field_name", "=", field_name)], limit=1)
            if key.stopped:
                return ""
            if key["value_ids"]:
                return open_values(key.newest())[field_name].decode()
        file = OWN_KEYS[field_name][0]
        value = file.read_text().strip() if file.is_file() else ""
        process_secrets.note([value] if value else [])
        return value
    except (CannotOpen, OSError, UnicodeError) as error:
        _logger.warning("Could not open a key of Launchplane's own. %s", type(error).__name__)
        return ""
