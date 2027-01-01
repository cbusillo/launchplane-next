import re
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, Final, cast

from odoo import api, fields, http

from launchplane.act import Work
from launchplane.docker_answers import ContainerHostError
from launchplane.product import ProductError
from launchplane.record import COMMAND_HISTORY_PREFIX, Stands
from launchplane.secret_boundary import JsonValue

from . import inventory
from .controllers import bearer_get, current, json_response
from .holds import product_holds
from .home import CHECKING, Observed, home_rows, host_rows
from .hosts import host_connection
from .merges import NEEDS_SERVER, PREVIEW_CANCELLED, PREVIEW_FAILED, PREVIEW_STARTING, read_preview
from .people import can_operate, can_work_on, who_acts
from .reports import Product, product_named
from .requests import MoveRequest, records
from .site_changes import REASONS
from .store import RequestStore, last_lane_request

NOT_HELD: Final = "This seat doesn't hold that product."
NO_SUCH_REQUEST: Final = "This product has no request with that number."
ABOUT_SETTINGS: Final = "The details are about settings or keys, so they are left out."
NOT_CHECKED: Final = "Unknown. The details could not be checked for secrets, so they are left out."
UNKNOWN: Final = "Unknown"
NOTHING_HERE: Final = "Nothing runs here"
# Every error that names a setting, a key file, a service or a job also says what kind of thing it names.
NAMES_A_SETTING: Final = re.compile(
    r"setting|service|private|credential|secret|variable|parameter|token|password|\bkeys?\b|\bjobs?\b|\bbot\b|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b",
    re.IGNORECASE,
)


# The page says "You" to the Director. A seat reads who that is.
def acts_next(actor: str | bool | None) -> str:
    if not isinstance(actor, str) or not actor:
        return ""
    who = who_acts("Director" if actor == "Administrator" else actor)
    return {"agent": "An agent", "": "Launchplane"}.get(who, who)


def iso(moment: object) -> str | None:
    return moment.replace(tzinfo=UTC).isoformat() if isinstance(moment, datetime) else None


def readable(text: str | bool | None) -> str:
    said = text.partition(COMMAND_HISTORY_PREFIX)[0] if isinstance(text, str) else ""
    return ABOUT_SETTINGS if NAMES_A_SETTING.search(said) else said


def or_not_checked(text: str | bool | None, raw: object) -> str:
    return readable(text) or (NOT_CHECKED if raw else "")


# Read as the seat, a request's texts have passed the check for secrets, or are empty when it could not run. Without its
# text a wait also loses whose move it is, and that is never a secret.
def describe_request(row: MoveRequest) -> dict[str, JsonValue]:
    kept = row.sudo()
    return {
        "request": row.ids[0],
        "lane": str(row.lane),
        "work": str(row.work),
        "stands": str(row.stands),
        "asked_by": str(row.asked_by or ""),
        "asked_at": iso(row["create_date"]),
        "run": str(row.run or ""),
        "waits_for": or_not_checked(row.wait_reason, kept.wait_reason),
        "next": acts_next(kept.next_actor),
        "since": iso(kept.wait_since),
        "expected_by": iso(kept.expected_by),
        "late": bool(kept.overdue),
        "error": or_not_checked(row.error, kept["saved_error"]),
        "ended_at": iso(row.ended_at),
    }


def unfinished_requests(products: Product) -> MoveRequest:
    domain = fields.Domain([("product_id", "in", products.ids), ("stands", "in", [Stands.WAITING, Stands.WORKING])])
    return records(products.env, MoveRequest).search(domain, order="id")


def describe_version(product: Product, lane: str, build: str) -> dict[str, JsonValue] | str:
    if not build:
        return UNKNOWN
    domain = fields.Domain(
        [("product_id", "=", product.id), ("lane", "=", lane), ("build", "=", build), ("stands", "=", Stands.DONE)]
    )
    move = records(product.env, MoveRequest).search(domain, order="id desc", limit=1)
    source, run = RequestStore.description(product).publishing_source, str(move.run or "")
    return {
        "build": build.partition("@")[2] or build,
        "run": run,
        "run_url": f"https://github.com/{source.repository}/actions/runs/{run}" if source and run else "",
        "update_ended_at": iso(move.ended_at),
    }


# Home judges a lane with more rights than a seat has, and then a request's text isn't checked. So only its number is used.
def describe_lane(product: Product, card: dict[str, Any], build: str, *, is_placed: bool) -> dict[str, JsonValue]:
    asked = cast(dict[str, Any], card.get("request") or {})
    row = records(product.env, MoveRequest).search([("id", "=", asked.get("id", 0))])
    label = "" if card["label"] == CHECKING else card["label"]
    state = label or (UNKNOWN if is_placed else NOTHING_HERE)
    return {
        "lane": card["lane"],
        "state": state,
        "why": readable(card.get("reason")),
        "request": describe_request(row) if row else None,
        "address": card.get("url") or "",
        "version": "" if state == NOTHING_HERE else describe_version(product, card["lane"], build),
        "checked_at": card.get("checked") or UNKNOWN,
        "read_at": card.get("observed") or UNKNOWN,
    }


def describe_product(product: Product) -> dict[str, JsonValue]:
    site, name = product.sudo(), str(product.name)
    [row] = home_rows(site, None, Observed(pending=True))
    cards: dict[str, dict[str, Any]] = {card["lane"]: card for card in (row["testing"], row["production"], *row["previews"])}
    builds: dict[str, str] = {}
    unread = 0
    for host in inventory.inventory_hosts(product.env, set(product.ids)):
        try:
            snapshot = inventory.read_from_host(product.env, set(product.ids), host_connection(host))
        except ContainerHostError, inventory.InventoryUnavailable:
            snapshot = None
            unread += 1
        for part in host_rows(site, host, snapshot):
            shown = [part[lane] for lane in ("testing", "production") if lane in part]
            cards |= {card["lane"]: card for card in (*shown, *part["previews"])}
        if snapshot:
            builds |= {lane: build for (owner, lane), build in snapshot.serving_builds.items() if owner == name}
    placed = {str(lane["name"]) for lane in product.env["launchplane.lane.registration"].search([("product_id", "=", product.id)])}
    lanes = [describe_lane(product, card, builds.get(lane, ""), is_placed=lane in placed) for lane, card in cards.items()]
    return {
        "product": name,
        "live_site_runs_here": bool(row["moved"]),
        "unread_servers": unread,
        "lanes": cast(JsonValue, lanes),
        "requests": [describe_request(request) for request in unfinished_requests(product)],
        "holds": cast(JsonValue, product_holds(product)[product.ids[0]]),
    }


def explain(preview: str, reason: str, who: str, solve: str) -> dict[str, JsonValue]:
    return {"preview": preview, "why": REASONS.get(reason, reason), "next": who, "solve": solve}


def explain_last_request(row: MoveRequest) -> dict[str, JsonValue]:
    if row.stands in (Stands.WAITING, Stands.WORKING):
        asked = describe_request(row)
        who = str(asked["next"] or "Launchplane")
        reason = "It is being removed." if row.work == Work.RETIRE else str(asked["waits_for"] or PREVIEW_STARTING)
        solve = "Nothing. Launchplane goes on by itself." if who == "Launchplane" else "See what the request waits for."
        return explain("None", reason, who, solve)
    if row.stands in (Stands.FAILED, Stands.CANCELLED) and row.work == Work.MOVE:
        reason = PREVIEW_FAILED if row.stands == Stands.FAILED else PREVIEW_CANCELLED
        return explain("None", reason, "An agent", "Push a new version, unless a newer run than this request's has finished.")
    if row.work == Work.RETIRE and row.stands == Stands.DONE:
        return explain("None", "It was removed.", "An agent", "Reopen the pull request if it was closed.")
    return explain(UNKNOWN, "Launchplane couldn't confirm that it answers.", "An agent", "Open its address. Ask again in a minute.")


def describe_change(product: Product, number: int) -> dict[str, JsonValue]:
    lane = f"preview-{number}"
    try:
        if RequestStore.description(product).single_instance:
            return explain("None", "A bot has no previews.", "", "Nothing.")
    except ProductError:
        return explain(UNKNOWN, "The product's description could not be read.", "An agent", "Correct the product's description.")
    last = last_lane_request(product.env, product.ids[0], lane).with_env(product.env(su=False))
    request: dict[str, JsonValue] = {"request": describe_request(last) if last else None}
    reading = read_preview(product.env, product, number)
    if not reading.has_server:
        return explain("None", NEEDS_SERVER, "Director", "The Director chooses a server on the product's page.") | request
    if reading.build is None:
        return explain(UNKNOWN, "Its server didn't answer.", "Launchplane", "Ask again in a minute.") | request
    if reading.build:
        newest_failed = last.stands == Stands.FAILED and last.work == Work.MOVE and last.build != reading.build
        told = explain_last_request(last) if newest_failed else explain("", "", "", "")
        request["address"], request["version"] = reading.address, describe_version(product, lane, reading.build)
        return told | {"preview": "An older version runs" if newest_failed else "Running"} | request
    if reading.paused and last.stands not in (Stands.WAITING, Stands.WORKING):
        return explain("Asleep", "Nobody used it for a while.", "Anyone", "Open it. That wakes it.") | request
    if last:
        return explain_last_request(last) | request
    solve = (
        "Check that the pull request is open, comes from this repository, and that its build passed. A preview starts after that."
    )
    return explain("None", "Launchplane has not been asked for one yet.", UNKNOWN, solve) | request


def answer(body: dict[str, JsonValue]) -> http.Response:
    return json_response({"read_at": datetime.now(UTC).replace(microsecond=0).isoformat(), **body})


class SeatReads(http.Controller):
    @staticmethod
    def _held(env: api.Environment, name: str) -> Product | None:
        return product_named(env, name) if can_work_on(env, name) else None

    @bearer_get("/lanes")
    def read_products(self) -> http.Response:
        if not can_operate(current.env):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        products = records(current.env, Product).search([], order="name")
        waiting = {row["product_id"].id for row in unfinished_requests(products) if who_acts(row.sudo().next_actor) == "agent"}
        listed: list[JsonValue] = [{"product": str(each.name), "waits_for_agent": each.id in waiting} for each in products]
        return answer({"products": listed})

    @bearer_get("/lanes/<product>")
    def read_product(self, product: str) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        return answer(describe_product(held))

    @bearer_get("/lanes/<product>/changes/<int:number>")
    def read_change(self, product: str, number: int) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        return answer({"product": product, "change": number} | describe_change(held, number))

    @bearer_get("/lanes/<product>/requests/<int:number>")
    def read_request(self, product: str, number: int) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        row = records(held.env, MoveRequest).search([("id", "=", number), ("product_id", "=", held.id)], limit=1)
        if not row:
            return json_response({"error": NO_SUCH_REQUEST}, HTTPStatus.NOT_FOUND)
        return answer({"product": product} | describe_request(row))
