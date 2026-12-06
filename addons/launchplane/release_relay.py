from datetime import timedelta
from hashlib import sha256

from odoo import api, models
from odoo.tools.misc import hash_sign, verify_hash_signed  # pyright: ignore[reportUnknownVariableType]

from launchplane.control_release import is_control
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.record import Asked

from .people import has_group
from .reports import Product
from .store import RequestStore

RELAY_SCOPE = "launchplane.release_relay"
RELAY_VALIDITY = timedelta(minutes=15)


def check_release_intent(asked: Asked) -> None:
    from .release_reviews import valid_text

    if (
        asked.work is not Work.MOVE
        or asked.lane != "testing"
        or is_control(asked.product, asked.lane)
        or not asked.release_changes
        or not valid_text(asked.release_changes)
    ):
        raise ProductError("A release request needs plain-text changes on a product testing move.")


def member(env: api.Environment, product: Product, actor: int) -> bool:
    user = active_person(env, actor)
    return bool(user["partner_id"] == product["client_id"] or user in (product["team_id"]["user_ids"] | product["responsible_id"]))


def active_person(env: api.Environment, actor: int) -> models.BaseModel:
    user = env["res.users"].sudo().browse(actor).exists()
    person = env(user=actor, su=False)
    if not user or not user["active"] or not has_group(person, "base.group_user") or has_group(person, "launchplane.group_agent"):
        raise ProductError("Name the active person who asked for the release.")
    return user


def relay_details(product: Product, asked: Asked, person: int, agent: int) -> list[int | str]:
    return [product.ids[0], product["client_id"].ids[0], person, agent, sha256(asked.named().model_dump_json().encode()).hexdigest()]


def approve_relay(env: api.Environment, asked: Asked, agent: int) -> str:
    check_release_intent(asked)
    product = RequestStore.registration(env, asked.product)
    if not member(env, product.sudo(), env.uid):
        raise ProductError("Only a person on this product can authorize a release relay.")
    account = env["res.users"].sudo().browse(agent).exists()
    if not account or not account["active"] or not has_group(env(user=agent, su=False), "launchplane.group_agent"):
        raise ProductError("Name an active Launchplane agent to relay the release.")
    proof = relay_details(product.sudo(), asked, env.uid, agent)
    return hash_sign(env(su=True), RELAY_SCOPE, proof, expiration=RELAY_VALIDITY)


def release_asker(env: api.Environment, asked: Asked, permit: str = "") -> tuple[Asked, tuple[int, int] | None]:
    if asked.release_changes is None and asked.release_asked_by_id is None and not permit:
        return asked, None
    check_release_intent(asked)
    actor = asked.release_asked_by_id or env.uid
    product = RequestStore.registration(env, asked.product).sudo()
    if has_group(env, "launchplane.group_agent"):
        if not member(env, product, actor) or not permits_relay(env, product, asked, actor, permit):
            raise ProductError("The person on this product must authorize this release relay.")
    elif actor != env.uid or permit:
        raise ProductError("Request this release under your own name.")
    else:
        active_person(env, actor)
    return asked.model_copy(update={"release_asked_by_id": actor}), (product.ids[0], product["client_id"].ids[0])


def permits_relay(env: api.Environment, product: Product, asked: Asked, person: int, permit: str) -> bool:
    if not permit or len(permit) > 1024:
        return False
    details = relay_details(product, asked.model_copy(update={"release_asked_by_id": None}), person, env.uid)
    try:
        return verify_hash_signed(env(su=True), RELAY_SCOPE, permit) == details  # pyright: ignore[reportUnknownMemberType]
    except ValueError:
        return False
