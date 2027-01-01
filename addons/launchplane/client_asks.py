import logging
import re
from http import HTTPStatus
from threading import Event
from typing import cast

from docker.errors import DockerException
from odoo import api, fields, http, models
from odoo.exceptions import AccessError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import IntegrityError, OperationalError

from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import MergeRefused
from launchplane.product import ProductError
from launchplane.record import Refused, Stands
from launchplane.secret_boundary import JsonValue

from .controllers import bearer_get, bearer_post, current, json_response
from .merges import (
    PREVIEW_CHECKING,
    PREVIEW_STARTING,
    MergeReceipt,
    Pending,
    Result,
    Said,
    can_ask_client,
    change_source,
    check_approval,
    client_says,
    current_review,
    is_current_decline,
    merge_receipts,
    prepare_review,
    waiting,
)
from .people import AUTOMATIC, is_seat
from .reports import Product
from .requests import MoveRequest, records
from .store import RequestStore, last_lane_request, last_start

_logger = logging.getLogger(__name__)
NEW_CLIENT = "The site's Client changed."


# An administrator pressed Ask Client and the preview has to start first. The worker asks once it is ready.
class ClientAsk(models.Model):
    _name = "launchplane.client.ask"
    _description = "Question waiting for its preview"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="cascade")
    change = fields.Integer(required=True)
    head = fields.Char(required=True)
    client_id = fields.Many2one("res.partner", required=True, ondelete="cascade")
    actor_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    ended_request = fields.Integer()
    started = fields.Boolean()
    reason = fields.Char(required=True)
    next_actor = fields.Char()
    stopped = fields.Boolean()
    _one_ask = models.UniqueIndex("(product_id, change)")


def find_ask(env: api.Environment, product: Product, change: int) -> ClientAsk:
    # noinspection PyTypeChecker
    return records(env(su=True), ClientAsk).search([("product_id", "=", product.id), ("change", "=", change)], limit=1)


# The preview start that had already ended, so its end is not taken for the end of the next one.
def ended_start(env: api.Environment, product: Product, change: int) -> int:
    asked = env, product.ids[0], f"preview-{change}"
    ended = (
        row.ids[0] for row in (last_lane_request(*asked), last_start(*asked)) if row.stands in (Stands.CANCELLED, Stands.FAILED)
    )
    return next(ended, 0)


def was_asked_since(product: models.BaseModel, change: int, start: MoveRequest) -> bool:
    ask = find_ask(product.env, cast(Product, product), change)
    return bool(ask and not ask.stopped and ask.ended_request >= start.ids[0])


def keep_ask(product: Product, client: models.BaseModel, change: int, head: str, ended: int, result: Result) -> None:
    env = product.env
    values = {
        "head": head,
        "client_id": client.ids[0],
        "actor_id": env.uid,
        "ended_request": ended,
        "started": result.reason == PREVIEW_STARTING,
        "reason": result.reason,
        "next_actor": result.next_actor,
        "stopped": False,
    }
    if ask := find_ask(env, product, change):
        ask.write(values)
    else:
        records(env(su=True), ClientAsk).create([{"product_id": product.id, "change": change, **values}])


# A Client who undid their "Not right" reopened the question, but it was not theirs to ask.
def last_asker(review: MergeReceipt) -> models.BaseModel:
    env, name = review.env, str(review["product_id"].name)
    scope = [("product_id", "=", review["product_id"].id), ("change", "=", review.change), ("tree", "=", False)]
    askers = [each["actor_id"] for each in merge_receipts(env).search(fields.Domain(scope), order="id desc")]
    return next((each for each in askers if can_ask_client(env(user=each.id, su=False), name)), review["actor_id"])


# In the name of whoever asked before, once the worker finds the change ready.
def ask_again(review: MergeReceipt, head: str) -> None:
    product, number = cast(Product, review["product_id"]), int(review.change)
    ended, starts = ended_start(review.env, product, number), waiting(PREVIEW_CHECKING, "Launchplane")
    keep_ask(product.with_user(last_asker(review)), product["client_id"], number, head, ended, starts)


def is_answered(product: Product, review: MergeReceipt, head: str, *, same_content: bool = False) -> bool:
    current = (review.head == head or same_content) and review["client_id"] == product["client_id"]
    return current and (check_approval(product, review) is None or is_current_decline(review))


def continue_ask(ask: ClientAsk) -> None:
    product = cast(Product, ask["product_id"])
    if not product["active"]:
        return
    if is_answered(product, current_review(ask.env, product, int(ask.change)), str(ask.head)):
        ask.unlink()
        return
    if product["client_id"] != ask["client_id"]:
        ask.write({"reason": NEW_CLIENT, "next_actor": "Administrator", "stopped": True})
        return
    actor = ask.env(user=ask["actor_id"].id, su=False)
    pending = Pending(str(ask.head), int(ask.ended_request), bool(ask.started))
    result = prepare_review(actor, str(product.name), int(ask.change), pending)
    if result.review:
        ask.unlink()
        return
    waits = result.next_actor in AUTOMATIC or result.can_retry
    started = ask.started or result.reason == PREVIEW_STARTING
    ask.write({"reason": result.reason, "next_actor": result.next_actor, "started": started, "stopped": not waits})


def continue_asks(registry: Registry, stopped: Event) -> None:
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        waiting = records(env, ClientAsk).search([("stopped", "=", False)], order="id").ids
    for number in waiting:
        if stopped.is_set():
            return
        try:
            with registry.cursor() as cursor:
                ask = records(api.Environment(cursor, SUPERUSER_ID, {}), ClientAsk).browse(number).exists()
                if ask and not ask.stopped:
                    continue_ask(ask)
        except (
            AccessError,
            ContainerHostError,
            DockerException,
            IntegrityError,
            OperationalError,
            OSError,
            ProductError,
            ValueError,
        ) as error:
            _logger.warning("Could not continue a waiting Client question (%s). The lane worker will retry.", type(error).__name__)


# A reason meant for an administrator can name another product.
def reason_for_seat(reason: str, actor: str) -> str:
    return "An administrator has to look at this." if actor == "Administrator" else reason


# A "Not right" always shows. An older version's approval does not hide why the Client was not asked about a newer one.
def is_settled(ask: ClientAsk, review: MergeReceipt) -> bool:
    said = client_says(review)
    if not ask.stopped or said not in (Said.APPROVED, Said.DECLINED):
        return False
    return said == Said.DECLINED or review.head == ask.head or ask["write_date"] < review["create_date"]


def describe_question(product: Product, change: int) -> dict[str, JsonValue]:
    review, ask = current_review(product.env, product, change), find_ask(product.env, product, change)
    shows_ask = ask and not review.landed and not is_settled(ask, review)
    if review.landed:
        did, waits, who = "Merged", None, None
    elif shows_ask:
        who = str(ask.next_actor or "")
        did, waits = "Not asked" if ask.stopped else "Not asked yet", reason_for_seat(str(ask.reason), who)
    elif is_current_decline(review):
        did, waits, who = "The Client said it isn't right", "A newer version", "Change author"
    elif not review or review.finished:
        did, waits, who = "Not asked", None, None
    elif client_says(review) == Said.APPROVED:
        who = str(review.merge_next_actor or "Launchplane")
        waits = reason_for_seat(str(review.merge_wait or "Launchplane merges it once every check passes"), who)
        did = "The Client approved it"
    else:
        did, waits, who = "The Client was asked", "The Client's answer", "Client"
    head = str(ask.head if shows_ask else review.head) if ask or review else None
    return {"did": did, "waiting": waits, "next_actor": who, "head": head}


def ask_from_seat(env: api.Environment, name: str, change: int, head: str) -> http.Response:
    try:
        product, _ = change_source(env, name, internal=False)
    except (MergeRefused, ProductError, Refused) as error:
        return json_response({"error": str(error)}, HTTPStatus.CONFLICT)
    ask, review = find_ask(env, product, change), current_review(env, product, change)
    pending = ask.head == head and not ask.stopped
    asked = review.head == head and review["client_id"] == product["client_id"] and not review.finished
    if is_answered(product, review, head):
        ask.filtered("stopped").unlink()
    elif not pending and not asked:
        started = waiting(PREVIEW_CHECKING, "Launchplane")
        keep_ask(product, product["client_id"], change, head, ended_start(env, product, change), started)
    return json_response(describe_question(product, change), HTTPStatus.ACCEPTED)


class ClientQuestions(http.Controller):
    @staticmethod
    def _refusal(product: str, number: int) -> http.Response | None:
        env = current.env
        if not is_seat(env) or not can_ask_client(env, product):
            return json_response({"error": "Only the seat that holds this product can ask its Client."}, HTTPStatus.FORBIDDEN)
        if not 0 < number < 10**9:
            return json_response({"error": "Name a change."}, HTTPStatus.UNPROCESSABLE_ENTITY)
        return None

    @bearer_post("/lanes/<product>/changes/<int:number>/ask")
    def ask(self, product: str, number: int, head: object = None, **other: object) -> http.Response:
        if refusal := self._refusal(product, number):
            return refusal
        if other or not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
            return json_response({"error": "Give the exact head you reviewed."}, HTTPStatus.UNPROCESSABLE_ENTITY)
        return ask_from_seat(current.env, product, number, head)

    @bearer_get("/lanes/<product>/changes/<int:number>/ask")
    def question(self, product: str, number: int) -> http.Response:
        if refusal := self._refusal(product, number):
            return refusal
        return json_response(describe_question(RequestStore.registration(current.env, product), number))
