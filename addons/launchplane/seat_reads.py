import re
from collections.abc import Callable
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, Final, cast

from odoo import api, fields, http

from launchplane.act import Work
from launchplane.docker_answers import ContainerHostError
from launchplane.product import ProductError
from launchplane.record import Stands
from launchplane.secret_boundary import JsonValue
from launchplane.steps import CopyOutcome, MaintenanceOutcome, Outcome, RetireOutcome

from . import inventory
from .controllers import bearer_get, current, json_response
from .holds import product_holds
from .home import CHECKING, Observed, home_rows, host_rows, observe
from .hosts import host_connection
from .merges import NEEDS_SERVER, PREVIEW_CANCELLED, PREVIEW_FAILED, read_preview
from .people import can_operate, can_work_on, who_acts
from .reports import Product, product_named
from .requests import MoveRequest, records
from .site_changes import REASONS
from .store import RequestStore, last_lane_request

NOT_HELD: Final = "This seat doesn't hold that product."
NO_SUCH_REQUEST: Final = "This product has no request with that number."
LEFT_OUT: Final = "Left out here. It is on the request's page."
UNKNOWN: Final = "Unknown"
NOT_SEEN: Final = "Not seen running"
STOPPED_EARLY: Final = "stopped before it finished"
OUTCOMES: Final = {str(each) for kind in (Outcome, RetireOutcome, MaintenanceOutcome, CopyOutcome) for each in kind}
# Launchplane's own sentence about a wait may name a setting, a key file, a service or a job, and then says which it is.
NAMES_A_SETTING: Final = re.compile(
    r"setting|service|private|credential|secret|variable|parameter|token|password|\bkeys?\b|\bjobs?\b|\bbot\b", re.IGNORECASE
)


# The page says "You" to the Director. A seat reads who that is.
def acts_next(actor: str | bool | None) -> str:
    if not isinstance(actor, str) or not actor:
        return ""
    who = who_acts("Director" if actor == "Administrator" else actor)
    return {"agent": "An agent", "": "Launchplane"}.get(who, who)


def iso(moment: object) -> str | None:
    return moment.replace(tzinfo=UTC).isoformat() if isinstance(moment, datetime) else None


def readable_wait(row: MoveRequest) -> str:
    said = row.wait_reason or ""
    return LEFT_OUT if (row.sudo().wait_reason and not said) or "\n" in said or NAMES_A_SETTING.search(said) else said


# A failure's text may end with the site's own log, so a seat gets only which step it was. Who acts next is never a secret,
# but a wait whose text could not be checked loses it.
def describe_request(row: MoveRequest) -> dict[str, JsonValue]:
    kept = row.sudo()
    outcome = str(cast(dict[str, Any], kept["answer"] or {}).get("outcome", ""))
    return {
        "request": row.ids[0],
        "page": f"/odoo/{row.env.ref('launchplane.action_requests').sudo()['path']}/{row.ids[0]}",
        "lane": str(row.lane),
        "work": str(row.work),
        "stands": str(row.stands),
        "asked_by": str(row.asked_by or ""),
        "asked_at": iso(row["create_date"]),
        "run": str(row.run or ""),
        "waits_for": readable_wait(row),
        "next": acts_next(kept.next_actor),
        "since": iso(kept.wait_since),
        "expected_by": iso(kept.expected_by),
        "late": bool(kept.overdue),
        "failed": (outcome if outcome in OUTCOMES else STOPPED_EARLY) if row.stands == Stands.FAILED else "",
        "ended_at": iso(row.ended_at),
    }


def unfinished_requests(products: Product) -> MoveRequest:
    domain = fields.Domain([("product_id", "in", products.ids), ("stands", "in", [Stands.WAITING, Stands.WORKING])])
    return records(products.env, MoveRequest).search(domain, order="id")


def describe_version(product: Product, lane: str, build: str, generation: str = "") -> dict[str, JsonValue] | str:
    if not build:
        return UNKNOWN
    domain = fields.Domain([("product_id", "=", product.id), ("lane", "=", lane), ("build", "=", build), ("work", "=", Work.MOVE)])
    domain &= fields.Domain("generation", "=", generation) if generation else fields.Domain("stands", "=", Stands.DONE)
    move = records(product.env, MoveRequest).search(domain, order="id desc", limit=1)
    source, run = RequestStore.description(product).publishing_source, str(move.run or "")
    return {
        "build": build.partition("@")[2] or build,
        "run": run,
        "run_url": f"https://github.com/{source.repository}/actions/runs/{run}" if source and run else "",
        "update_ended_at": iso(move.ended_at),
    }


# Home judges a lane with more rights than a seat has, and then a request's text isn't checked. So only its number is used.
def describe_lane(product: Product, card: dict[str, Any], served: tuple[str, str]) -> dict[str, JsonValue]:
    asked = cast(dict[str, Any], card.get("request") or {})
    row = records(product.env, MoveRequest).search([("id", "=", asked.get("id", 0))])
    return {
        "lane": card["lane"],
        "state": UNKNOWN if card["label"] in ("", CHECKING) else card["label"],
        "why": "" if row else card.get("reason") or "",
        "request": describe_request(row) if row else None,
        "address": card.get("url") or "",
        "version": describe_version(product, card["lane"], *served),
        "checked_at": card.get("checked") or UNKNOWN,
        "read_at": card.get("observed") or UNKNOWN,
    }


def describe_product(product: Product) -> dict[str, JsonValue]:
    site, name = product.sudo(), str(product.name)
    [row] = home_rows(site, None, Observed(pending=True))
    cards: dict[str, dict[str, Any]] = {card["lane"]: card for card in (row["testing"], row["production"], *row["previews"])}
    served: dict[str, tuple[str, str]] = {}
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
        for (owner, lane), check in observe(snapshot).checks.items():
            if snapshot and check.active and owner == product.id:
                served[lane] = snapshot.serving_builds.get((name, lane), ""), str(check.active.generation or "")
    lanes = [describe_lane(product, card, served.get(lane, ("", ""))) for lane, card in cards.items()]
    here = [("product_id", "=", product.id), ("name", "=", "production")]
    return {
        "product": name,
        "live_site_runs_here": bool(product.env["launchplane.lane.registration"].search_count(here)),
        "unread_servers": unread,
        "lanes": cast(JsonValue, lanes),
        "requests": [describe_request(request) for request in unfinished_requests(product)],
        "holds": cast(JsonValue, product_holds(product)[product.ids[0]]),
    }


def explain(preview: str, reason: str, who: str, solve: str) -> dict[str, JsonValue]:
    return {"preview": preview, "why": REASONS.get(reason, reason), "next": who, "solve": solve}


# These say what the last request did. Whether a preview runs despite it, only its server can say.
def explain_last_request(row: MoveRequest, asked: dict[str, JsonValue]) -> tuple[str, str, str]:
    if row.stands in (Stands.WAITING, Stands.WORKING):
        who = str(asked["next"] or "Launchplane")
        solve = "Nothing. Launchplane goes on by itself." if who == "Launchplane" else "See what the request waits for."
        return str(asked["waits_for"] or "Launchplane is working on it."), who, solve
    if row.stands in (Stands.FAILED, Stands.CANCELLED) and row.work == Work.MOVE:
        reason = PREVIEW_FAILED if row.stands == Stands.FAILED else PREVIEW_CANCELLED
        return reason, "An agent", "Push a new version, unless a newer run than this request's has finished."
    if row.work == Work.RETIRE and row.stands == Stands.DONE:
        return "It was removed.", "An agent", "Reopen the pull request if it was closed."
    return "Launchplane couldn't confirm that it answers.", "An agent", "Open its address. Ask again in a minute."


def describe_change(product: Product, number: int) -> dict[str, JsonValue]:
    lane = f"preview-{number}"
    if RequestStore.description(product).single_instance:
        return explain("No previews", "A bot has no previews.", "", "Nothing.")
    last = last_lane_request(product.env, product.ids[0], lane).with_env(product.env(su=False))
    asked = describe_request(last) if last else None
    found: dict[str, JsonValue] = {"request": asked}
    reading = read_preview(product.env, product, number)
    if not reading.has_server:
        return explain(NOT_SEEN, NEEDS_SERVER, "Director", "The Director chooses a server on the product's page.") | found
    if reading.build is None:
        return explain(UNKNOWN, "Its server didn't answer.", "Launchplane", "Ask again in a minute.") | found
    if reading.paused and last.stands not in (Stands.WAITING, Stands.WORKING):
        return explain("Asleep", "Nobody used it for a while.", "Anyone", "Open it. That wakes it.") | found
    solve = (
        "Check that the pull request is open, comes from this repository, and that its build passed. A preview starts after that."
    )
    never = "Launchplane has not been asked for one yet.", UNKNOWN, solve
    told = explain_last_request(last, asked) if asked else never
    if not reading.build:
        return explain(NOT_SEEN, *told) | found
    found["address"], found["version"] = reading.address, describe_version(product, lane, reading.build)
    is_newest = last.stands == Stands.DONE or not last
    return explain("Running", *(("", "", "") if is_newest else told)) | found


def answer(body: dict[str, JsonValue]) -> http.Response:
    return json_response({"read_at": datetime.now(UTC).replace(microsecond=0).isoformat(), **body})


# Home also looks at the public addresses of other products, so one of those may be the unreadable one.
def answer_about(product: Product, describe: Callable[[Product], dict[str, JsonValue]]) -> http.Response:
    try:
        return answer(describe(product))
    except ProductError:
        return json_response({"error": "Unknown. A product's description could not be read."}, HTTPStatus.SERVICE_UNAVAILABLE)


class SeatReads(http.Controller):
    @staticmethod
    def _held(env: api.Environment, name: str) -> Product | None:
        return product_named(env, name) if can_work_on(env, name) else None

    @bearer_get("/lanes")
    def read_products(self) -> http.Response:
        if not can_operate(current.env):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        products = records(current.env, Product).search([], order="name")
        waiting = {row["product_id"].id for row in unfinished_requests(products) if acts_next(row.sudo().next_actor) == "An agent"}
        listed: list[JsonValue] = [{"product": str(each.name), "waits_for_agent": each.id in waiting} for each in products]
        return answer({"products": listed})

    @bearer_get("/lanes/<product>")
    def read_product(self, product: str) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        return answer_about(held, describe_product)

    @bearer_get("/lanes/<product>/changes/<int:number>")
    def read_change(self, product: str, number: int) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        return answer_about(held, lambda row: {"product": product, "change": number} | describe_change(row, number))

    @bearer_get("/lanes/<product>/requests/<int:number>")
    def read_request(self, product: str, number: int) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        row = records(held.env, MoveRequest).search([("id", "=", number), ("product_id", "=", held.id)], limit=1)
        if not row:
            return json_response({"error": NO_SUCH_REQUEST}, HTTPStatus.NOT_FOUND)
        return answer({"product": product} | describe_request(row))
