from typing import Any

from launchplane.product import ProductError
from launchplane.record import Refused

from .release_reviews import completed
from .reports import LIVE, Product
from .requests import MoveRequest, records
from .rollback import rollback_original
from .store import RequestStore


def routed_move(product: Product, lane: str, inventory: dict[str, Any]) -> MoveRequest:
    model = records(product.env, MoveRequest)
    active = [
        row
        for row in inventory["instances"]
        if row["product_id"] == product.id
        and row["lane"] == lane
        and row["receives_visitors_for"]
        and (lane == "production" or row["state"] == "running")
        and not row["is_update"]
        and not row["other_image"]
    ]
    if len(active) != 1 or not isinstance(active[0]["generation"], str):
        return model.browse()
    try:
        move = completed(model, product, lane, active[0]["generation"])
    except Refused:
        return model.browse()
    return move if move.build == active[0]["build"] else model.browse()


def rollback_build(product: Product, source: MoveRequest) -> MoveRequest:
    try:
        return RequestStore.rollback_target(rollback_original(product.env, product, source.ids[0]))
    except Refused, ProductError:
        return source.browse()


def move_label(row: MoveRequest) -> dict[str, Any]:
    return {"number": row.id, "build": row.build} if row else {}


def is_single_bot(product: Product) -> bool:
    try:
        return RequestStore.description(product).single_instance
    except ProductError:
        return False


def production_actions(product: Product, inventory: dict[str, Any]) -> dict[str, Any]:
    source = routed_move(product, "production", inventory)
    tested = routed_move(product, "testing", inventory)
    earlier = rollback_build(product, source) if source else source
    settings = bool(source and is_single_bot(product))
    pending = records(product.env, MoveRequest).search(
        [
            ("product_id", "=", product.id),
            ("lane", "=", "production"),
            ("stands", "in", ["waiting", "working"]),
            "|",
            "|",
            ("rollback_to_id", "!=", False),
            ("settings_source_id", "!=", False),
            ("release_review_id.temporary_hotfix", "=", True),
        ],
        order="id desc",
    )
    key = (str(product.name), "testing")
    proven_testing = next((row["serving_build"] for row in inventory["lanes"] if (row["product"], row["lane"]) == key), None)
    return {
        "current": move_label(source),
        "tested": move_label(tested)
        if source and tested and product.production_use == LIVE and proven_testing == tested.build and tested.build != source.build
        else {},
        "earlier": move_label(earlier),
        "settings": settings,
        "pending": [
            {
                "number": row.ids[0],
                "kind": "rollback" if row["rollback_to_id"] else "bot-settings" if row["settings_source_id"] else "hotfix",
                "wait": row.wait_reason or "",
                "actor": row.next_actor or "",
                "cancel_requested": bool(row.cancel_asked_at),
            }
            for row in pending
        ],
    }
