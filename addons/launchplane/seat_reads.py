import re
from collections.abc import Iterable
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, Final, cast

from odoo import api, fields, http

from launchplane.act import Work
from launchplane.product import Product as Description
from launchplane.product import ProductError
from launchplane.record import COMMAND_HISTORY_PREFIX, Stands
from launchplane.secret_boundary import JsonValue

from . import inventory
from .boundary import history_for_request
from .controllers import bearer_get, current, json_response
from .event_intake import wake_reason
from .holds import product_holds
from .home import Observed, home_rows, observe
from .hosts import lane_host
from .merges import BUILD_WAIT, NEEDS_SERVER, PREVIEW_CANCELLED, PREVIEW_FAILED, PREVIEW_STARTING
from .people import can_work_on, who_acts
from .preview_idle import describe_preview, pending_preview_move
from .reports import Product, product_named
from .requests import MoveRequest, as_request, records
from .site_changes import REASONS
from .store import RequestStore, last_lane_request

NOT_HELD: Final = "This seat doesn't hold that product."
NO_SUCH_REQUEST: Final = "This product has no request with that number."
NAMES_A_SETTING: Final = "The details name a setting, so they are left out."
NOT_CHECKED: Final = "Unknown. The details could not be checked for secrets, so they are left out."
UNKNOWN: Final = "Unknown"
NOT_RUN_HERE: Final = "Not run by this Launchplane"
LOOKS_LIKE_A_SETTING: Final = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b|\bsettings? [\w-]+[._][\w.-]+")
BY_ITSELF: Final = "Nothing. Launchplane does it by itself."
NEW_VERSION: Final = "Push a new version."


# The page says "You" to the Director. A seat reads who that is.
def acts_next(actor: str | None) -> str:
    who = who_acts("Director" if actor == "Administrator" else actor)
    return {"agent": "An agent", "": "Launchplane"}.get(who, who) if actor else ""


def read_time() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def names_in(value: object) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in cast(dict[str, object], value).items():
            yield key
            yield from names_in(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in cast(Iterable[object], value):
            yield from names_in(item)


def setting_names(description: Description) -> set[str]:
    declared: list[object] = [
        description.production_settings,
        description.background_settings,
        description.production_destinations,
        description.bot_settings,
        description.private_names,
    ]
    if odoo := description.odoo:
        testing = odoo.testing
        declared += [
            testing.parameters,
            testing.credentials,
            testing.jobs,
            list(testing.sign_in_providers),
            odoo.production_destinations,
        ]
        for name, service in testing.services.items():
            declared += [name, service.parameters, service.credentials, service.jobs]
    return {name for name in names_in([each for each in declared if each]) if len(name) > 2}


class Words:
    """What a seat may read of a text that Launchplane kept about its product."""

    def __init__(self, product: Product) -> None:
        try:
            self.names = setting_names(RequestStore.description(product))
        except ProductError:
            self.names = None

    def of(self, text: object) -> str:
        if not isinstance(text, str) or not text:
            return ""
        said = text.partition(COMMAND_HISTORY_PREFIX)[0]
        named = self.names is None or any(re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", said) for name in self.names)
        return NAMES_A_SETTING if named or LOOKS_LIKE_A_SETTING.search(said) else said


def describe_request(row: MoveRequest, words: Words) -> dict[str, JsonValue]:
    asked = as_request(row)
    kept = cast(dict[str, Any], history_for_request(row, asked.model_dump(mode="json")))
    error = words.of(kept["error"]) or (NOT_CHECKED if row.sudo()["saved_error"] else "")
    return {
        "request": row.ids[0],
        "lane": kept["lane"],
        "work": asked.work.value,
        "stands": asked.stands.value,
        "asked_by": asked.asked_by,
        "asked_at": kept["asked_at"],
        "run": asked.run,
        "waits_for": words.of(kept["wait_reason"]),
        "next": acts_next(asked.next_actor),
        "since": kept["wait_since"],
        "expected_by": kept["expected_by"],
        "late": asked.overdue,
        "error": error,
        "ended_at": kept["ended_at"],
    }


def unfinished_requests(product: Product) -> MoveRequest:
    domain = fields.Domain([("product_id", "=", product.id), ("stands", "in", [Stands.WAITING, Stands.WORKING])])
    return records(product.env, MoveRequest).search(domain, order="id")


def observe_product(product: Product) -> tuple[inventory.Snapshot | None, Observed]:
    try:
        snapshot = inventory.read_hosts(product.env, set(product.ids))
    except inventory.InventoryUnavailable:
        return None, Observed(unavailable=True)
    return snapshot, observe(snapshot)


def describe_version(product: Product, lane: str, observed: Observed) -> dict[str, JsonValue] | str:
    check = observed.checks.get((product.ids[0], lane))
    active = check.active if check and check.serving else None
    if not active or not isinstance(active.generation, str):
        return UNKNOWN
    move = records(product.env, MoveRequest).search(
        [("product_id", "=", product.id), ("lane", "=", lane), ("generation", "=", active.generation)], limit=1
    )
    source = RequestStore.description(product).publishing_source
    run = str(move.run or "")
    return {
        "build": str(active.build).partition("@")[2] or str(active.build),
        "run": run,
        "run_url": f"https://github.com/{source.repository}/actions/runs/{run}" if source and run else "",
        "since": move.ended_at.replace(tzinfo=UTC).isoformat() if isinstance(move.ended_at, datetime) else UNKNOWN,
    }


# Home judges a lane with more rights than a seat has, and then a request's text isn't filtered. So only its number is used.
def describe_lane(product: Product, card: dict[str, Any], observed: Observed, words: Words) -> dict[str, JsonValue]:
    asked = cast(dict[str, Any], card.get("request") or {})
    row = records(product.env, MoveRequest).search([("id", "=", asked.get("id", 0))])
    request = describe_request(row, words) if row else None
    return {
        "lane": card["lane"],
        "state": card["label"] or NOT_RUN_HERE,
        "why": words.of(card["reason"]),
        "request": request,
        "address": card.get("url") or "",
        "version": describe_version(product, card["lane"], observed) if card["label"] else "",
        "checked_at": card.get("checked") or UNKNOWN,
        "read_at": card.get("observed") or UNKNOWN,
    }


def describe_product(product: Product) -> dict[str, JsonValue]:
    words = Words(product)
    snapshot, observed = observe_product(product)
    [row] = home_rows(product.sudo(), snapshot, observed)
    cards = [row["testing"], row["production"], *row["previews"]]
    return {
        "read_at": read_time(),
        "product": str(product.name),
        "servers": "Read" if snapshot else UNKNOWN,
        "lanes": [describe_lane(product, card, observed, words) for card in cards],
        "requests": [describe_request(request, words) for request in unfinished_requests(product)],
        "holds": cast(JsonValue, product_holds(product)[product.ids[0]]),
    }


def explain_preview(reason: str, who: str, solve: str, **more: JsonValue) -> dict[str, JsonValue]:
    return {"preview": "None", "why": REASONS.get(reason, reason), "next": who, "solve": solve, **more}


def explain_last_request(row: MoveRequest, words: Words) -> dict[str, JsonValue]:
    asked = describe_request(row, words)
    if row.stands in (Stands.WAITING, Stands.WORKING):
        return explain_preview(PREVIEW_STARTING, str(asked["next"] or "Launchplane"), BY_ITSELF, request=asked)
    if row.work == Work.RETIRE and row.stands == Stands.DONE:
        return explain_preview("The preview was removed.", "An agent", "Reopen the change if it was closed.", request=asked)
    if row.stands == Stands.FAILED:
        return explain_preview(PREVIEW_FAILED, "An agent", NEW_VERSION, request=asked)
    if row.stands == Stands.CANCELLED:
        return explain_preview(PREVIEW_CANCELLED, "An agent", NEW_VERSION, request=asked)
    return explain_preview("It was started, but it doesn't answer.", "An agent", NEW_VERSION, request=asked)


def explain_no_build(product: Product, lane: str) -> dict[str, JsonValue]:
    source = RequestStore.description(product).publishing_source
    if source is None:
        return explain_preview("This site has no build workflow.", "An agent", "Add the build workflow to the product.")
    if lane_host(product.env, str(product.name), lane) is None:
        return explain_preview(NEEDS_SERVER, "Director", "The Director chooses a server on the product's page.")
    solve = (
        "See that the pull request is open, comes from this repository, and that its build passed for its newest version. "
        "Then run the build again or push a new version."
    )
    said = wake_reason(product.env, source.repository)
    about_another = "preview-" in said and not re.search(rf"\b{lane}\b", said)
    return explain_preview(BUILD_WAIT, "An agent", solve, launchplane_says="" if about_another else Words(product).of(said))


def describe_change(product: Product, number: int) -> dict[str, JsonValue]:
    lane, words = f"preview-{number}", Words(product)
    found: dict[str, JsonValue] = {"read_at": read_time(), "product": str(product.name), "change": number}
    if RequestStore.is_bot(product):
        return found | explain_preview("A bot has no previews.", "", "Nothing. It has a Testing site only.")
    snapshot, observed = observe_product(product)
    last = pending_preview_move(product.env, product.ids[0], lane) or last_lane_request(product.env, product.ids[0], lane)
    last = last.with_env(product.env)
    if snapshot is None:
        known = explain_last_request(last, words) if last else None
        unread: dict[str, JsonValue] = {
            "preview": UNKNOWN,
            "why": "The server didn't answer.",
            "next": "Launchplane",
            "solve": "Ask again later.",
        }
        unread["request"] = known["request"] if known else None
        return found | unread
    reading = describe_preview(product.env, product, lane, snapshot)
    if reading.build:
        running: dict[str, JsonValue] = {"preview": "Running", "address": reading.address}
        running["version"] = describe_version(product, lane, observed)
        return found | running
    if reading.paused:
        return found | explain_preview("Nobody used it for a while.", "", "Open it. That wakes it.") | {"preview": "Asleep"}
    return found | (explain_last_request(last, words) if last else explain_no_build(product, lane))


class SeatReads(http.Controller):
    @staticmethod
    def _held(env: api.Environment, name: str) -> Product | None:
        return product_named(env, name) if can_work_on(env, name) else None

    @bearer_get("/lanes/<product>")
    def read_product(self, product: str) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        return json_response(describe_product(held))

    @bearer_get("/lanes/<product>/changes/<int:number>")
    def read_change(self, product: str, number: int) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        return json_response(describe_change(held, number))

    @bearer_get("/lanes/<product>/requests/<int:number>")
    def read_request(self, product: str, number: int) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        row = records(held.env, MoveRequest).search([("id", "=", number), ("product_id", "=", held.id)], limit=1)
        if not row:
            return json_response({"error": NO_SUCH_REQUEST}, HTTPStatus.NOT_FOUND)
        return json_response({"read_at": read_time(), "product": product, **describe_request(row, Words(held))})
