import logging
from collections.abc import Callable
from functools import partial
from os import environ
from threading import Event
from typing import cast

from odoo import api
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import IntegrityError, OperationalError

from launchplane.git_host import MERGER_UNAVAILABLE, GitHostError, GitHostUnresponsiveError, MergeHost, MergeRefused, merge_host
from launchplane.product import ProductError
from launchplane.workflow import Publisher

from .client_asks import ask_again, find_ask
from .event_intake import publisher_for
from .merges import (
    APPROVED_HEAD,
    MergeReceipt,
    Result,
    Said,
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
from .pressed_merges import PressedMerge, how_it_ended, merge_pressed, press_updates, pressed_merges, waiting_presses
from .reports import Product
from .requests import records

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


# Someone who pushed says when their change is ready for the Client. A plain update is ready already.
def ask_again_after_update(host: MergeHost, review: MergeReceipt, head: str) -> None:
    product, number = cast(Product, review["product_id"]), int(review.change)
    ask = find_ask(review.env, product, number)
    # What it stopped for has passed since, or this would not be reached.
    passed = ask.stopped and ask.next_actor in ("CI", "CI or change author", "Reviewer")
    if (ask.head == head and not passed) or not host.was_only_updated(str(review.head), head, str(review.target)):
        return
    ask_again(review, head)


def bring_up_to_date(review: MergeReceipt | PressedMerge, source: Publisher) -> Result:
    try:
        with merge_host(source.repository) as host:
            if str(host.identity.repository_id) != review.repository:
                return waiting("The product's repository changed.")
            change = host.change(int(review.change))
            same = matches_review(host, review, change, host.merge_base(change), strict=True)
            if (change.state, change.target) != ("open", review.target) or not (
                same or host.was_only_updated(str(review.head), change.head, change.target)
            ):
                return changed_since_approval()
            host.update_branch(change)
    except MergeRefused as error:
        return Result("refused", str(error), "Change author")
    except GitHostError as error:
        return unknown(MERGER_UNAVAILABLE if isinstance(error, GitHostUnresponsiveError) else str(error))
    return waiting("Bringing the change up to date.", "Launchplane")


def merge_reviewed(review: MergeReceipt, source: Publisher) -> Result:
    result = merge_change(review.env, str(review["product_id"].name), int(review.change), APPROVED_HEAD)
    if result.outcome == "changed":
        with merge_host(source.repository, "inspect") as host:
            ask_again_after_update(host, review, result.head)
    return result


def keep_waits(registry: Registry, reviews: list[int], result: Result) -> None:
    actor = "Launchplane" if result.can_retry else result.next_actor
    with registry.cursor() as cursor:
        receipts = merge_receipts(api.Environment(cursor, SUPERUSER_ID, {}))
        for review in receipts.search([("id", "in", reviews), ("finished", "=", False)]):
            if (review.merge_wait, review.merge_next_actor) != (result.reason, actor):
                review.write({"merge_wait": result.reason, "merge_next_actor": actor})


# Each step reads the approval afresh, and saves what it learned apart from the calls to GitHub.
def continue_merge(registry: Registry, number: int, source: Publisher, *, update: bool) -> Result | None:
    with registry.cursor() as cursor:
        review = merge_receipts(api.Environment(cursor, SUPERUSER_ID, {})).browse(number)
        product = cast(Product, review["product_id"])
        if review.finished or not product["active"] or merges_without_client(product) or check_approval(product, review):
            return None
        result = bring_up_to_date(review, source) if update else merge_reviewed(review, source)
    _logger.info("Approved change in %s: %s", source.repository, result.reason)
    keep_waits(registry, [number], result)
    return result


def continue_press(registry: Registry, number: int, source: Publisher, *, update: bool) -> Result | None:
    with registry.cursor() as cursor:
        press = pressed_merges(api.Environment(cursor, SUPERUSER_ID, {})).browse(number).exists()
        if not press or not press["product_id"]["active"]:
            return None
        pressed = press.head, press["write_date"]
        result = bring_up_to_date(press, source) if update else merge_pressed(press)
    _logger.info("Pressed merge in %s: %s", source.repository, result.reason)
    with registry.cursor() as cursor:
        press = pressed_merges(api.Environment(cursor, SUPERUSER_ID, {})).browse(number).exists()
        if (press.head, press["write_date"]) != pressed:
            return result  # Someone pressed again meanwhile, and that press still counts.
        actor = "Launchplane" if result.can_retry else result.next_actor
        values = {"merge_wait": result.reason, "merge_next_actor": actor, "ended": how_it_ended(result)}
        if any((press[name] or "") != value for name, value in values.items()):
            press.write(values)
    return result


def is_moving(result: Result | None) -> bool:
    return bool(result and (result.outcome == "running" or result.can_retry or result.next_actor in AUTOMATIC))


# Answers whether something is still under way, so Launchplane should look again soon.
def merge_each(changes: list[Callable[..., Result | None]], stopped: Event) -> bool:
    results: list[Result | None] = []
    for carry_on in changes:
        if stopped.is_set():
            return True
        results.append(carry_on(update=False))
    late = [carry_on for carry_on, result in zip(changes, results, strict=True) if result and result.outcome == "behind"]
    # One at a time, because each merge puts the other changes behind again.
    if late and any(result and result.outcome == "running" for result in results):
        return True
    for carry_on in late:
        if stopped.is_set() or is_moving(carry_on(update=True)):
            return True
    return any(is_moving(result) for result in results)


def merge_what_is_open(registry: Registry, reviews: list[int], presses: list[int], source: Publisher, stopped: Event) -> bool:
    try:
        with registry.cursor() as cursor:
            env = api.Environment(cursor, SUPERUSER_ID, {})
            numbers = still_open(merge_receipts(env).browse(reviews), source).ids if reviews else []
        approved = [partial(continue_merge, registry, number, source) for number in numbers]
        return merge_each([*approved, *(partial(continue_press, registry, number, source) for number in presses)], stopped)
    except MergeRefused as error:
        result = waiting(str(error))
    except GitHostError as error:
        result = unknown(MERGER_UNAVAILABLE if isinstance(error, GitHostUnresponsiveError) else str(error))
    keep_waits(registry, reviews, result)
    return result.can_retry


def open_presses(registry: Registry, number: int, source: Publisher) -> list[int]:
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        product = records(env, Product).browse(number)
        try:
            press_updates(product, source)
        except GitHostError as error:
            _logger.info("Could not read the open updates of %s. %s", source.repository, error)
    # A press is saved apart from the look that found it.
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        return waiting_presses(env, records(env, Product).browse(number)).ids


def merge_approved_changes(registry: Registry, repository: str, repository_id: int, stopped: Event) -> bool:
    try:
        with registry.cursor() as cursor:
            env = api.Environment(cursor, SUPERUSER_ID, {})
            match = publisher_for(env, repository)
            reviews = approved_reviews(env, match[0], repository_id).ids if match else []
        # A new version checks its worker before it serves, and must not touch a repository then.
        idle = stopped.is_set() or environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1"
        if not match or idle:
            return bool(reviews)
        presses = open_presses(registry, match[0].ids[0], match[1])
        if not (reviews or presses):
            return False
        return merge_what_is_open(registry, reviews, presses, match[1], stopped)
    except (IntegrityError, OperationalError, ProductError, ValueError) as error:
        _logger.warning("Could not merge what a Client approved in %s. Trying again. %s", repository, error)
        return True
