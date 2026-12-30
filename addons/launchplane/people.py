from typing import Literal, Protocol, cast
from urllib.parse import urlsplit

from odoo import api, fields, models

from launchplane.instance import TEST_KEY, is_test_copy

from .reports import ARCHIVED_TOO
from .reports import Product as ProductRecord
from .requests import records

SEAT = "launchplane.group_agent"
SEAT_SCOPE = "launchplane"


def seat_scope() -> str:
    return TEST_KEY if is_test_copy() else SEAT_SCOPE


# These act by themselves, so nobody is needed.
AUTOMATIC = {"Lane worker", "Preview worker", "Launchplane", "Git host", "Release window"}


class Configuration(Protocol):
    def get_int(self, key: str) -> int: ...
    def get_str(self, key: str) -> str: ...


def production_id(env: api.Environment, name: Literal["admin", "provider"]) -> int:
    parameters = cast(Configuration, cast(object, env["ir.config_parameter"].sudo()))
    return parameters.get_int(f"launchplane.production_{name}")


class Groups(models.Model):
    _inherit = "res.groups"

    @api.model
    def _get_user_type_groups(self) -> models.BaseModel:
        # noinspection PyProtectedMember,PyUnresolvedReferences,PyUnnecessaryCast
        groups = cast(models.BaseModel, super()._get_user_type_groups())  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        seat = self.env.ref(SEAT, raise_if_not_found=False)
        return groups | seat if seat else groups


def has_group(env: api.Environment, name: str) -> bool:
    # noinspection PyUnresolvedReferences
    return env.user.has_group(name)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]


def is_watch_viewer(env: api.Environment) -> bool:
    if not has_group(env, "launchplane.group_watch_viewer"):
        return False
    parameters = cast(Configuration, cast(object, env["ir.config_parameter"].sudo()))
    group = env.ref("launchplane.group_watch_viewer")
    return (
        env.uid == parameters.get_int("launchplane.watch_viewer")
        and is_watch_issuer(parameters.get_str("launchplane.production_issuer"))
        and env.user["all_group_ids"] == group["all_implied_ids"]
    )


def is_watch_issuer(issuer: str) -> bool:
    address = urlsplit(issuer)
    return address.scheme == "https" and address.path == "/application/o/launchplane-beds/"


# On a copy, an agent signs in with the Director's roles and can do what the Director can there.
def is_director(env: api.Environment) -> bool:
    if not has_group(env, "base.group_system") or not env.user["active"]:
        return False
    return env.uid == production_id(env, "admin") or (is_test_copy() and has_group(env, "launchplane.group_director"))


def who_acts(actor: str | Literal[False] | None) -> str:
    return "" if not actor or actor in AUTOMATIC else actor if actor in ("Director", "Client", "Tester") else "agent"


def who_is_needed(env: api.Environment, actor: str | Literal[False] | None) -> str:
    who = who_acts(actor)
    if who == "Director":
        return "Needs you" if is_director(env) else "Needs the Director"
    return "Needs an agent" if who == "agent" else f"Needs the {who.lower()}" if who else ""


def is_director_client(client: models.BaseModel) -> bool:
    director = production_id(client.env, "admin")
    if not director:
        return False
    actor = client.env(user=director, su=False)
    return is_director(actor) and actor.user["partner_id"] == client


class Users(models.Model):
    _inherit = "res.users"

    launchplane_seat_product_ids = fields.Many2many(
        "launchplane.product",
        "launchplane_seat_product_rel",
        "user_id",
        "product_id",
        string="Held products",
        groups="base.group_system",
        copy=False,
    )


def is_seat(env: api.Environment | None) -> bool:
    return bool(env and env.uid and has_group(env, SEAT))


def can_operate(env: api.Environment) -> bool:
    return not has_group(env, "launchplane.group_client") and (env.is_admin() or is_seat(env))


def can_read_host(env: api.Environment) -> bool:
    return not is_seat(env) and (
        can_operate(env) or (not has_group(env, "launchplane.group_client") and has_group(env, "launchplane.group_staff"))
    )


def can_hold_testing(env: api.Environment, *, keep: bool) -> bool:
    if has_group(env, "launchplane.group_staff") or has_group(env, "base.group_system"):
        return True
    return not keep and (has_group(env, "launchplane.group_client") or is_seat(env))


def can_work_on(env: api.Environment, product: str | int) -> bool:
    if not can_operate(env):
        return False
    if not is_seat(env):
        return True
    products = records(env(su=False), ProductRecord)
    field_name = "id" if isinstance(product, int) else "name"
    return bool(env.user["active"] and products.search_count([(field_name, "=", product), ARCHIVED_TOO], limit=1))


def visible_products(env: api.Environment) -> set[int] | None:
    products = records(env, ProductRecord)
    if not products.has_access("read"):
        return set()
    if can_read_host(env):
        return None
    return set(products.search([]).ids)
