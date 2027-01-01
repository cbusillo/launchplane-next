import re
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from typing import cast

from odoo import api, fields, http, models
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import IntegrityError, OperationalError
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from launchplane.git_host import GitHostError, MergeRefused, review_host
from launchplane.secret_boundary import JsonValue
from launchplane.workflow import Publisher

from .client_asks import reason_for_seat
from .controllers import bearer_get, bearer_post, current, json_response
from .merges import (
    APPROVED_HEAD,
    CONFLICTS,
    NEWER_HEAD,
    NOT_OPEN,
    RENOVATE,
    Result,
    can_ask_client,
    change_source,
    check_unasked,
    current_review,
    manages_changes,
    merge_change,
    merge_receipts,
    merges_without_client,
    unknown,
    waiting,
    wake_merge,
)
from .people import is_director_client, is_seat
from .reports import Product
from .requests import records
from .store import RequestStore

ENDED = ("merged", "already_merged", "landed_elsewhere", "closed", "changed", "refused", "withdrawn")
UPDATES = re.compile(r"(?m)^Renovate-Updates: (.+)$")
NOT_YOURS = "Only the seat that holds this product can say a change is ready, and only where finished changes merge here."


class DependencyUpdate(BaseModel):
    kind: str = Field(validation_alias="updateType")
    version: str = Field(default="", validation_alias="currentVersion")


UPDATE_LIST = TypeAdapter(list[DependencyUpdate])


# Someone pressed Merge, or said a change is ready, before it could merge. It counts for that version alone.
class PressedMerge(models.Model):
    _name = "launchplane.pressed.merge"
    _description = "Merge waiting for its change"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="cascade")
    repository = fields.Char(required=True)
    change = fields.Integer(required=True)
    target = fields.Char(required=True)
    head = fields.Char(required=True)
    base = fields.Char(required=True)
    reason = fields.Text()
    actor_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    ready_at = fields.Datetime()
    merge_wait = fields.Char()
    merge_next_actor = fields.Char()
    # How it ended, or nothing while it still waits.
    ended = fields.Char()
    _one_press = models.UniqueIndex("(product_id, change)")


def pressed_merges(env: api.Environment) -> PressedMerge:
    # noinspection PyTypeChecker
    return records(env(su=True), PressedMerge)


def find_press(env: api.Environment, product: Product, change: int) -> PressedMerge:
    return pressed_merges(env).search([("product_id", "=", product.id), ("change", "=", change)], limit=1)


def waiting_presses(env: api.Environment, product: Product) -> PressedMerge:
    return pressed_merges(env).search([("product_id", "=", product.id), ("ended", "=", False)], order="id")


# Off until a product's merges have moved here, so installing the merge App alone starts nothing. A seat may not read it.
def merges_by_itself(product: Product) -> bool:
    return bool(product.sudo()["merges_finished"]) and is_director_client(product["client_id"])


# Launchplane itself says it for small updates. On any other product, only an administrator can start a merge.
def can_say_ready(env: api.Environment, product: Product) -> bool:
    says = env.su or can_ask_client(env, str(product.name))
    return manages_changes(env) or (says and merges_by_itself(product))


def how_it_ended(result: Result) -> str:
    return "conflict" if result.reason == CONFLICTS else result.outcome if result.outcome in ENDED else ""


def keep_press(env: api.Environment, name: str, number: int, head: str, reason: str) -> Result:
    try:
        return record_press(env, name, number, head, reason)
    except MergeRefused as error:
        return waiting(str(error))
    except GitHostError as error:
        return unknown(str(error))
    except IntegrityError, OperationalError:
        return unknown("Could not keep this merge. Press Merge again.")


def record_press(env: api.Environment, name: str, number: int, head: str, reason: str) -> Result:
    internal = merges_without_client(RequestStore.registration(env, name))
    product, source = change_source(env, name, internal=internal)
    # What a Client approved is brought up to date without a press.
    if not internal and current_review(env, product, number):
        return waiting("The Client approved this change, so it merges by itself.", "Launchplane")
    with review_host(source.repository) as host:
        change = host.change(number)
        if change.head != head:
            return waiting(NEWER_HEAD, "Change author")
        if change.state != "open":
            return waiting(NOT_OPEN, "Change author")
        if wait := check_unasked(host, product, change, merge_receipts(env).browse()):
            return wait
        repository, base = host.identity.repository_id, host.merge_base(change)
    values: dict[str, str | int | bool | datetime] = {
        "repository": str(repository),
        "target": change.target,
        "head": head,
        "base": base,
        "reason": reason,
        "actor_id": env.uid,
        "merge_wait": False,
        "merge_next_actor": False,
        "ended": False,
        "ready_at": datetime.now(UTC).replace(tzinfo=None),
    }
    with env.registry.cursor() as cursor:
        own = env(cr=cursor)
        if press := find_press(own, product, number):
            if not press.ended and press.head == head and press.ready_at:
                values.pop("ready_at")
            press.write(values)
        else:
            pressed_merges(own).create([{"product_id": product.id, "change": number, **values}])
    wake_merge(env, product.ids[0], repository)
    told = "Launchplane merges it once it is up to date and its checks pass."
    return Result("updating", told, "Launchplane", head=head, status=HTTPStatus.ACCEPTED)


def merge_pressed(press: PressedMerge) -> Result:
    product, number = cast(Product, press["product_id"]), int(press.change)
    # Once a Client is asked, only their answer counts.
    if not merges_without_client(product) and current_review(press.env, product, number):
        return Result("withdrawn", "The Client was asked about this change.", "Client")
    who = press["actor_id"].id
    actor = press.env(user=who, su=who == SUPERUSER_ID)
    if not can_say_ready(actor, product) or not (actor.su or actor.user["active"]):
        return Result("withdrawn", "Whoever asked for this merge can't any more.", "Administrator")
    result = merge_change(actor, str(product.name), number, APPROVED_HEAD, str(press.reason or ""), press)
    return replace(result, outcome="closed") if result.reason == NOT_OPEN else result


# The same updates the old train landed by itself. A major one, or anyone else's commit, needs someone to say it is ready.
def is_small_update(messages: list[str]) -> bool:
    return bool(messages) and all(is_small(message) for message in messages)


def is_small(message: str) -> bool:
    found = UPDATES.findall(message)
    try:
        updates = UPDATE_LIST.validate_json(found[0]) if len(found) == 1 else []
    except ValidationError:
        return False
    # Before version 1, a minor update may break things.
    return bool(updates) and all(
        each.kind in ("patch", "digest") or (each.kind == "minor" and re.match(r"v?[1-9]", each.version)) for each in updates
    )


def press_updates(product: Product, source: Publisher) -> None:
    env = product.env
    if not merges_by_itself(product):
        return
    with review_host(source.repository) as host:
        for each in (each for each in host.open_changes() if each.author == RENOVATE):
            press = find_press(env, product, each.number)
            # One that was only withdrawn is taken up again once merges are switched back on.
            considered = press and (not press.ended or (press.head == each.head and press.ended != "withdrawn"))
            if not considered and is_small_update(host.signed_messages(each.number, RENOVATE)):
                keep_press(env, str(product.name), each.number, each.head, "A small dependency update.")


def describe_press(product: Product, change: int) -> dict[str, JsonValue]:
    press = find_press(product.env, product, change)
    if not press:
        return {"did": "Nobody said it is ready", "waiting": None, "next_actor": None, "head": None}
    head = str(press.head)
    if press.ended in ("merged", "already_merged"):
        return {"did": "Merged", "waiting": None, "next_actor": None, "head": head}
    who = str(press.merge_next_actor or "Launchplane")
    waits = str(press.merge_wait or "Launchplane merges it once every check passes")
    if press.ended:
        return {"did": "Stopped", "waiting": waits, "next_actor": who, "head": head}
    return {"did": "Ready", "waiting": reason_for_seat(waits, who), "next_actor": who, "head": head}


# The press was saved apart from this request, which can't see it.
def read_press(product: Product, change: int) -> dict[str, JsonValue]:
    with product.env.registry.cursor() as cursor:
        return describe_press(product.with_env(product.env(cr=cursor)), change)


class ReadyChanges(http.Controller):
    @staticmethod
    def _product(name: str) -> Product | None:
        env = current.env
        if not is_seat(env) or not can_ask_client(env, name):
            return None
        product = RequestStore.registration(env, name)
        return product if can_say_ready(env, product) else None

    @bearer_post("/lanes/<product>/changes/<int:number>/ready")
    def say(self, product: str, number: int, head: object = None, **other: object) -> http.Response:
        if not (row := self._product(product)):
            return json_response({"error": NOT_YOURS}, HTTPStatus.FORBIDDEN)
        if other or not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head) or not 0 < number < 10**9:
            return json_response({"error": "Give the change and the exact head you reviewed."}, HTTPStatus.UNPROCESSABLE_ENTITY)
        kept = keep_press(current.env, product, number, head, f"{current.env.user['name']} said it is ready.")
        if kept.outcome != "updating":
            return json_response({"error": kept.reason, "next_actor": kept.next_actor}, kept.status)
        return json_response(read_press(row, number), HTTPStatus.ACCEPTED)

    @bearer_get("/lanes/<product>/changes/<int:number>/ready")
    def read(self, product: str, number: int) -> http.Response:
        row = self._product(product)
        return json_response(describe_press(row, number)) if row else json_response({"error": NOT_YOURS}, HTTPStatus.FORBIDDEN)
