import logging
from collections.abc import Callable
from os import environ
from threading import Event
from typing import cast

from odoo import api, fields, models
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import IntegrityError, OperationalError

from launchplane.git_host import GitHostError, MergeHost, MergeRefused, merge_host
from launchplane.product import ProductError
from launchplane.workflow import Publisher

from .client_asks import ended_start, find_ask, keep_ask
from .event_intake import publisher_for
from .merges import (
    APPROVED_HEAD,
    PREVIEW_CHECKING,
    MergeReceipt,
    Result,
    Said,
    can_ask_client,
    changed_since_approval,
    check_approval,
    client_says,
    matches_review,
    merge_change,
    merge_receipts,
    merges_without_client,
    unknown,
    waiting,
)
from .people import AUTOMATIC
from .reports import Product

_logger = logging.getLogger(__name__)


def approved_reviews(env: api.Environment, product: Product, repository: int) -> MergeReceipt:
    scope = [("product_id", "=", product.id), ("repository", "=", str(repository)), ("tree", "=", False)]
    reviews = merge_receipts(env).search([*scope, ("finished", "=", False)], order="id")
    return reviews.filtered(lambda review: client_says(review) == Said.APPROVED)


# A closed change waits for nothing, except to learn whether a merge that was sent has landed.
def still_open(reviews: MergeReceipt, source: Publisher) -> MergeReceipt:
    sent = merge_receipts(reviews.env).search([("review_id", "in", reviews.ids)])["review_id"]
    with merge_host(source.repository, "inspect") as host:
        numbers = {change.number for change in host.open_changes()}
    return reviews.filtered(lambda review: review.change in numbers or review in sent)


# A Client who undid their "Not right" reopened the question, but it was not theirs to ask.
def last_asker(review: MergeReceipt) -> models.BaseModel:
    env, name = review.env, str(review["product_id"].name)
    scope = [("product_id", "=", review["product_id"].id), ("change", "=", review.change), ("tree", "=", False)]
    askers = [each["actor_id"] for each in merge_receipts(env).search(fields.Domain(scope), order="id desc")]
    return next((each for each in askers if can_ask_client(env(user=each.id, su=False), name)), review["actor_id"])


# Someone who pushed says when their change is ready for the Client. A plain update is ready already.
def ask_again_after_update(host: MergeHost, review: MergeReceipt, head: str) -> None:
    product, number = cast(Product, review["product_id"]), int(review.change)
    ask = find_ask(review.env, product, number)
    # What it stopped for has passed since, or this would not be reached.
    passed = ask.stopped and ask.next_actor in ("CI", "CI or change author", "Reviewer")
    if (ask.head == head and not passed) or not host.was_only_updated(str(review.head), head):
        return
    ended = ended_start(review.env, product, number)
    keep_ask(
        product.with_user(last_asker(review)), product["client_id"], number, head, ended, waiting(PREVIEW_CHECKING, "Launchplane")
    )


def bring_up_to_date(review: MergeReceipt, source: Publisher) -> Result:
    try:
        with merge_host(source.repository) as host:
            change = host.change(int(review.change))
            same = matches_review(host, review, change, host.merge_base(change))
            if (change.state, change.target) != ("open", review.target) or not (
                same or host.was_only_updated(str(review.head), change.head)
            ):
                return changed_since_approval()
            host.update_branch(change)
    except MergeRefused as error:
        return waiting(str(error), "Change author")
    except GitHostError as error:
        return unknown(str(error))
    return waiting("Bringing the change up to date.", "Launchplane")


def merge_reviewed(review: MergeReceipt, source: Publisher) -> Result:
    result = merge_change(review.env, str(review["product_id"].name), int(review.change), APPROVED_HEAD)
    if result.outcome == "changed":
        with merge_host(source.repository, "inspect") as host:
            ask_again_after_update(host, review, result.head)
    return result


def keep_waits(registry: Registry, reviews: list[int], result: Result) -> None:
    with registry.cursor() as cursor:
        receipts = merge_receipts(api.Environment(cursor, SUPERUSER_ID, {}))
        for review in receipts.search([("id", "in", reviews), ("finished", "=", False)]):
            if (review.merge_wait, review.merge_next_actor) != (result.reason, result.next_actor):
                review.write({"merge_wait": result.reason, "merge_next_actor": result.next_actor})


# Each step reads the approval afresh, and saves what it learned apart from the calls to GitHub.
def continue_merge(
    registry: Registry, number: int, source: Publisher, step: Callable[[MergeReceipt, Publisher], Result]
) -> Result | None:
    with registry.cursor() as cursor:
        review = merge_receipts(api.Environment(cursor, SUPERUSER_ID, {})).browse(number)
        product = cast(Product, review["product_id"])
        if review.finished or merges_without_client(product) or check_approval(product, review):
            return None
        result = step(review, source)
    _logger.info("Approved change in %s: %s", source.repository, result.reason)
    keep_waits(registry, [number], result)
    return result


def is_moving(result: Result | None) -> bool:
    return bool(result and (result.outcome == "running" or result.can_retry or result.next_actor in AUTOMATIC))


# Answers whether something is still under way, so Launchplane should look again soon.
def merge_each(registry: Registry, reviews: list[int], source: Publisher, stopped: Event) -> bool:
    results: dict[int, Result | None] = {}
    for number in reviews:
        if stopped.is_set():
            return True
        results[number] = continue_merge(registry, number, source, merge_reviewed)
    late = [number for number, result in results.items() if result and result.outcome == "behind"]
    # One at a time, because each merge puts the other changes behind again.
    if late and any(result and result.outcome == "running" for result in results.values()):
        return True
    for number in late:
        if stopped.is_set() or is_moving(continue_merge(registry, number, source, bring_up_to_date)):
            return True
    return any(is_moving(result) for result in results.values())


def merge_what_is_open(registry: Registry, reviews: list[int], source: Publisher, stopped: Event) -> bool:
    try:
        with registry.cursor() as cursor:
            env = api.Environment(cursor, SUPERUSER_ID, {})
            numbers = still_open(merge_receipts(env).browse(reviews), source).ids
        return merge_each(registry, numbers, source, stopped)
    except MergeRefused as error:
        result = waiting(str(error))
    except GitHostError as error:
        result = unknown(str(error))
    keep_waits(registry, reviews, result)
    return result.can_retry


def merge_approved_changes(registry: Registry, repository: str, repository_id: int, stopped: Event) -> bool:
    try:
        with registry.cursor() as cursor:
            env = api.Environment(cursor, SUPERUSER_ID, {})
            match = publisher_for(env, repository)
            reviews = approved_reviews(env, match[0], repository_id).ids if match else []
        # A new version checks its worker before it serves, and must not touch a repository then.
        idle = stopped.is_set() or environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1"
        if not match or not reviews or idle:
            return bool(reviews)
        return merge_what_is_open(registry, reviews, match[1], stopped)
    except (IntegrityError, OperationalError, ProductError, ValueError) as error:
        _logger.warning("Could not merge what a Client approved in %s. Trying again. %s", repository, error)
        return True
