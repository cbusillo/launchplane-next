from http import HTTPStatus
from typing import cast

from odoo import api, fields, models
from psycopg2 import IntegrityError, OperationalError

from launchplane.git_host import Change, GitHostError, MergeHost, MergeRefused, merge_host
from launchplane.workflow import Publisher

from .merges import (
    NEWER_HEAD,
    Result,
    behind,
    change_source,
    check_unasked,
    current_review,
    manages_changes,
    matches_review,
    merge_change,
    merge_receipts,
    merges_without_client,
    unknown,
    waiting,
    wake_merge,
)
from .reports import Product
from .requests import records
from .store import RequestStore

SETTLED = ("merged", "already_merged", "landed_elsewhere", "closed", "changed", "refused")


# Someone pressed Merge on a change that has to be updated first. The press counts for that content alone.
class PressedMerge(models.Model):
    _name = "launchplane.pressed.merge"
    _description = "Merge waiting for its change to be updated"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="cascade")
    repository = fields.Char(required=True)
    change = fields.Integer(required=True)
    target = fields.Char(required=True)
    head = fields.Char(required=True)
    base = fields.Char(required=True)
    reason = fields.Text()
    actor_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    merge_wait = fields.Char()
    merge_next_actor = fields.Char()
    _one_press = models.UniqueIndex("(product_id, change)")


def pressed_merges(env: api.Environment) -> PressedMerge:
    # noinspection PyTypeChecker
    return records(env(su=True), PressedMerge)


def find_press(env: api.Environment, product: Product, change: int) -> PressedMerge:
    return pressed_merges(env).search([("product_id", "=", product.id), ("change", "=", change)], limit=1)


def waiting_presses(env: api.Environment, product: Product) -> PressedMerge:
    return pressed_merges(env).search([("product_id", "=", product.id)], order="id")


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
        return behind()
    with merge_host(source.repository, "inspect") as host:
        change = host.change(number)
        if change.head != head:
            return waiting(NEWER_HEAD, "Change author")
        if wait := check_unasked(host, product, change, merge_receipts(env).browse()):
            return wait
        repository, base = host.identity.repository_id, host.merge_base(change)
    values = {
        "repository": str(repository),
        "target": change.target,
        "head": head,
        "base": base,
        "reason": reason,
        "actor_id": env.uid,
        "merge_wait": False,
        "merge_next_actor": False,
    }
    with env.registry.cursor() as cursor:
        own = env(cr=cursor)
        if press := find_press(own, product, number):
            press.write(values)
        else:
            pressed_merges(own).create([{"product_id": product.id, "change": number, **values}])
    wake_merge(env, product.ids[0], repository)
    told = "Launchplane updates the change, then merges it."
    return Result("updating", told, "Launchplane", head=head, status=HTTPStatus.ACCEPTED)


def still_covers(host: MergeHost, press: PressedMerge, change: Change) -> bool:
    if press.repository != str(host.identity.repository_id) or press.target != change.target:
        return False
    if change.merged:
        return True
    updated = host.was_only_updated(str(press.head), change.head, change.target)
    return updated and matches_review(host, press, change, host.merge_base(change), strict=True)


def merge_pressed(press: PressedMerge, source: Publisher) -> Result:
    product, number = cast(Product, press["product_id"]), int(press.change)
    # Once a Client is asked, only their answer counts.
    if not merges_without_client(product) and current_review(press.env, product, number):
        return Result("refused", "The Client was asked about this change.", "Client")
    try:
        with merge_host(source.repository, "inspect") as host:
            change = host.change(number)
            if change.state == "closed" and not change.merged:
                return Result("closed", "The change was closed.")
            if not still_covers(host, press, change):
                return Result("changed", NEWER_HEAD, "Administrator")
    except MergeRefused as error:
        return waiting(str(error))
    except GitHostError as error:
        return unknown(str(error))
    actor = press.env(user=press["actor_id"].id, su=False)
    if not (actor.user["active"] and manages_changes(actor)):
        return Result("refused", "Whoever pressed Merge can't merge any more.", "Administrator")
    return merge_change(actor, str(product.name), number, change.head, str(press.reason or ""))
