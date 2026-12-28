from datetime import UTC, datetime
from typing import Any

from odoo import models

from launchplane.down_alert import eastern_time

from .reports import Product
from .requests import LaneRegistration, records


def describe(since: object, by: models.BaseModel) -> str:
    parts = ["On hold", by["name"] if by else ""]
    if isinstance(since, datetime):
        day, _, _ = eastern_time(since.replace(tzinfo=UTC), datetime.now(UTC), show_date=True).partition(" at ")
        parts.append(f"since {day}")
    return " · ".join(filter(None, parts))


def product_holds(products: Product) -> dict[int, dict[str, str]]:
    sites: Any = products.sudo()
    copies: Any = records(sites.env, LaneRegistration).search(
        [("product_id", "in", products.ids), ("name", "=", "testing"), ("hold_since", "!=", False)]
    )
    holds: dict[int, dict[str, str]] = {number: {} for number in products.ids}
    for site in sites.filtered("releases_held"):
        holds[site.id]["production"] = describe(site.release_hold_since, site.release_hold_by_id)
    for copy in copies:
        holds[copy.product_id.id]["testing"] = describe(copy.hold_since, copy.hold_by_id)
    return holds
