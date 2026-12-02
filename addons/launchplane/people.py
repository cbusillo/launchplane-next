from typing import cast

from odoo import api, models

from .reports import Product as ProductRecord
from .requests import records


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


def can_operate(env: api.Environment) -> bool:
    return not has_group(env, "launchplane.group_client") and (env.is_admin() or has_group(env, "launchplane.group_agent"))


def can_read_host(env: api.Environment) -> bool:
    return can_operate(env) or (not has_group(env, "launchplane.group_client") and has_group(env, "launchplane.group_staff"))


def can_hold_testing(env: api.Environment) -> bool:
    return not has_group(env, "launchplane.group_client") and (
        has_group(env, "launchplane.group_staff") or has_group(env, "base.group_system")
    )


def visible_products(env: api.Environment) -> set[int] | None:
    products = records(env, ProductRecord)
    if not products.has_access("read"):
        return set()
    if can_read_host(env):
        return None
    return set(products.search([]).ids)
