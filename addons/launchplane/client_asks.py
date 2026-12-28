import logging
from threading import Event
from typing import cast

from docker.errors import DockerException
from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import OperationalError

from launchplane.docker_answers import ContainerHostError
from launchplane.product import ProductError
from launchplane.record import Stands

from .merges import (
    PREVIEW_STARTING,
    MergeReceipt,
    Pending,
    Result,
    check_approval,
    current_review,
    is_current_decline,
    prepare_review,
)
from .people import AUTOMATIC
from .reports import Product
from .requests import records
from .store import last_lane_request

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
    last = last_lane_request(env, product.ids[0], f"preview-{change}")
    return last.ids[0] if last.stands in (Stands.CANCELLED, Stands.FAILED) else 0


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


def is_answered(product: Product, review: MergeReceipt, head: str) -> bool:
    current = review.head == head and review["client_id"] == product["client_id"]
    return current and (check_approval(product, review) is None or is_current_decline(review))


def continue_ask(ask: ClientAsk) -> None:
    product = cast(Product, ask["product_id"])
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
        except (AccessError, ContainerHostError, DockerException, OperationalError, OSError, ProductError, ValueError) as error:
            _logger.warning("Could not continue a waiting Client question (%s). The lane worker will retry.", type(error).__name__)
