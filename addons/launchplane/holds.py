from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from odoo import models

from launchplane.down_alert import eastern_time

from .reports import Product
from .requests import LaneRegistration, records


@dataclass(frozen=True)
class Hold:
    lane: str
    text: str
    end: str


def describe(since: object, by: models.BaseModel, stops: str) -> str:
    when = f" since {eastern_time(since.replace(tzinfo=UTC), datetime.now(UTC))}" if isinstance(since, datetime) else ""
    who = f" by {by['name']}" if by else ""
    return f"On hold{when}{who}, until someone ends it. {stops}"


def product_holds(products: Product) -> dict[int, list[Hold]]:
    sites: Any = products.sudo()
    copies: Any = records(sites.env, LaneRegistration).search(
        [("product_id", "in", products.ids), ("name", "=", "testing"), ("hold_since", "!=", False)]
    )
    holds: dict[int, list[Hold]] = {number: [] for number in products.ids}
    for site in sites.filtered("releases_held"):
        stops = "No new versions, going back, or applying password and key changes. An urgent hotfix can still start."
        text = describe(site.release_hold_since, site.release_hold_by_id, stops)
        holds[site.id].append(Hold("production", text, "Resume updates"))
    for copy in copies:
        stops = "Fresh live data and new versions from agents wait. An administrator can still put a version on it."
        text = describe(copy.hold_since, copy.hold_by_id, stops)
        holds[copy.product_id.id].append(Hold("testing", text, "End practice copy hold"))
    return holds
