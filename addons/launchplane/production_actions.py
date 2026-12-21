import re
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from odoo.tools.misc import format_datetime

from launchplane.product import ProductError
from launchplane.record import Refused
from launchplane.secret_boundary import SECRET_REMOVED

from .merges import note_title
from .release_reviews import completed
from .reports import LIVE, Product
from .requests import MoveRequest, records
from .rollback import rollback_original
from .store import RequestStore

EASTERN = ZoneInfo("America/New_York")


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


def saved_version_name(row: MoveRequest) -> str:
    review = row["release_review_id"]
    note = note_title(review.changes or row.release_changes or "")
    if note and note != SECRET_REMOVED:
        return note

    build = str(row.build or "")
    image, _, digest = build.partition("@")
    _, _, tag = image.rsplit("/", 1)[-1].partition(":")
    link = review.source_link or row.release_source
    commit = re.fullmatch(r"https?://[^?#]+/commit/([0-9a-f]{7,40})/?(?:[?#].*)?", link or "")
    if commit:
        return commit[1][:8]
    if match := re.fullmatch(r"(?:sha-)?([0-9a-f]{7,40})", tag):
        return match[1][:8]
    if tag and tag != "latest":
        return tag
    return f"Build {digest.removeprefix('sha256:')[:12]}" if digest else image


def eastern_time(row: MoveRequest, at: datetime) -> str:
    utc = at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)
    year = utc.astimezone(EASTERN).year
    pattern = "MMM d, h:mm a 'ET'" if year == datetime.now(EASTERN).year else "MMM d, y, h:mm a 'ET'"
    return format_datetime(row.env, utc.replace(tzinfo=None), tz=EASTERN.key, dt_format=pattern)


def move_label(row: MoveRequest) -> dict[str, Any]:
    if not row:
        return {}
    try:
        served = RequestStore.settings_origin(row)
    except Refused:
        served = row
    release = served["rollback_to_id"] or served
    ended = served["ended_at"]
    return {
        "number": row.ids[0],
        "build": row.build,
        "name": saved_version_name(release),
        "since": eastern_time(row, ended) if isinstance(ended, datetime) else "",
    }


def accepted_build(source: MoveRequest) -> str:
    try:
        return str(RequestStore.checked_acceptance(source).build) if source else ""
    except Refused, ProductError:
        return ""


def production_actions(product: Product, inventory: dict[str, Any]) -> dict[str, Any]:
    source = routed_move(product, "production", inventory)
    tested = routed_move(product, "testing", inventory)
    earlier = rollback_build(product, source) if source else source
    accepted = accepted_build(source)
    try:
        description = RequestStore.description(product)
    except ProductError:
        description = None
    serving_description: dict[str, Any] = (source["accepted_description"] or {}) if source else {}
    earlier_description: dict[str, Any] = (earlier["accepted_description"] or {}) if earlier else {}
    settings = bool(
        accepted
        and accepted == source.build
        and description
        and description.single_instance
        and serving_description.get("single_instance")
    )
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
        if accepted
        and description
        and tested
        and product.production_use == LIVE
        and proven_testing == tested.build
        and tested.build != source.build
        else {},
        "earlier": move_label(earlier),
        "settings": settings,
        "rollback_pauses": bool(earlier_description.get("database")),
        "hotfix_pauses": bool(description and description.database),
        "pending": [
            {
                "number": row.ids[0],
                "kind": "rollback" if row["rollback_to_id"] else "bot-settings" if row["settings_source_id"] else "hotfix",
                "target": move_label(row["rollback_to_id"])
                if row["rollback_to_id"]
                else move_label(row)
                if not row["settings_source_id"]
                else {},
                "wait": row.wait_reason or "",
                "actor": row.next_actor or "",
                "cancel_requested": bool(row.cancel_asked_at),
            }
            for row in pending
        ],
    }
