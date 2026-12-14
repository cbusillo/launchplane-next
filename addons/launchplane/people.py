from typing import Literal, Protocol, cast
from urllib.parse import urlsplit

from odoo import api, models

from .reports import Product as ProductRecord
from .requests import records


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
        agent = self.env.ref("launchplane.group_agent", raise_if_not_found=False)
        return groups | agent if agent else groups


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


def is_director(env: api.Environment) -> bool:
    return env.uid == production_id(env, "admin") and has_group(env, "base.group_system") and bool(env.user["active"])


def is_director_client(client: models.BaseModel) -> bool:
    director = production_id(client.env, "admin")
    if not director:
        return False
    actor = client.env(user=director, su=False)
    return is_director(actor) and actor.user["partner_id"] == client


def can_operate(env: api.Environment) -> bool:
    return not has_group(env, "launchplane.group_client") and (env.is_admin() or has_group(env, "launchplane.group_agent"))


def can_read_host(env: api.Environment) -> bool:
    return can_operate(env) or (not has_group(env, "launchplane.group_client") and has_group(env, "launchplane.group_staff"))


def can_hold_testing(env: api.Environment, *, keep: bool) -> bool:
    if has_group(env, "launchplane.group_staff") or has_group(env, "base.group_system"):
        return True
    return not keep and (has_group(env, "launchplane.group_client") or has_group(env, "launchplane.group_agent"))


def visible_products(env: api.Environment) -> set[int] | None:
    products = records(env, ProductRecord)
    if not products.has_access("read"):
        return set()
    if can_read_host(env):
        return None
    return set(products.search([]).ids)
