import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any, Final, cast

from odoo import api, fields, http

from launchplane.act import Work
from launchplane.docker_answers import NO_PRIVATE_NETWORK, ContainerHostError
from launchplane.git_host import GitHostError, PublishedCommits, Standing, change_standing, published_commits
from launchplane.instance import Verdict
from launchplane.own_words import own_words
from launchplane.product import ProductError
from launchplane.record import RELEASE_HELD, Stands
from launchplane.secret_boundary import JsonValue
from launchplane.steps import Outcome
from launchplane.updating import COPY_REFUSED

from . import inventory
from .controllers import bearer_get, current, json_response
from .holds import product_holds
from .home import CHECKING, Observed, home_rows, host_rows, observe
from .hosts import host_connection
from .merges import NEEDS_SERVER, PREVIEW_CANCELLED, read_preview
from .people import can_operate, can_work_on, who_acts
from .preview_idle import own_generation
from .release_box import follow_release, followed_request, keeps_next_back
from .release_start import UNSURE, LiveVersion, Why, read_release, see_lanes
from .release_state import waits_for_resume
from .release_time import planned_release
from .reports import Product, product_named
from .requests import BACKING_UP, KEEPS_CRASHING, OTHER_BACKUP, MoveRequest, records
from .site_changes import REASONS
from .store import ROOM_WAIT, RequestStore, last_lane_request

NOT_HELD: Final = "This seat doesn't hold that product."
NO_SUCH_REQUEST: Final = "This product has no request with that number."
UNKNOWN: Final = "Unknown"
NOT_SEEN: Final = "Not seen running"
NO_SUCH_CHANGE: Final = "GitHub has no pull request with that number here."
# A change that is over needs no preview, whatever its last request says.
OVER: Final = {
    Standing.MERGED: ("It is merged, so it needs no preview.", "", "Nothing."),
    Standing.CLOSED: ("Its pull request is closed.", "An agent", "Reopen the pull request only if it is still wanted."),
}
# Any other text may hold a setting's name, a line from a site's log or another product's address. So only these are told.
CANT_TELL: Final = "Launchplane can't tell this here. It is on the request's page."
WAITS: Final = {
    BACKING_UP,
    KEEPS_CRASHING,
    NO_PRIVATE_NETWORK,
    OTHER_BACKUP,
    RELEASE_HELD,
    ROOM_WAIT,
    "Launchplane's worker is stopped.",
    "Waiting to start.",
}
WAITS_FOR_REQUEST: Final = re.compile(r"Waiting for request \d+\.")
ASK_DIRECTOR: Final = "Ask the Director to open the request's page."
STEP_BACK: Final = "Tell the Director. This was a step back to an earlier version."
CAUSES: Final = {
    NO_PRIVATE_NETWORK: "Remove a preview that nobody needs, then ask again.",
    COPY_REFUSED: "Look at the server's disk, then ask again.",
}
FAILED: Final = {
    Outcome.CHECK_FAILED: ("The version didn't pass its checks.", "Run the version's own checks, then push a fix."),
    Outcome.PUBLIC_CHECK_FAILED: ("Its public address didn't answer as it should.", "Open the address, then push a fix."),
    Outcome.NOT_UPDATED: ("Its data couldn't be updated to the new version.", "Run the update on a copy, then push a fix."),
    Outcome.BACKGROUND_SERVICE_FAILED: ("Its scheduled jobs didn't start.", "Run the jobs part of the version, then push a fix."),
}


RELEASE_NEXT: Final = {
    Why.UNSURE: "",
    Why.NO_WORKFLOW: "An agent",
    Why.NO_BUILD: "An agent",
    Why.UNKNOWN_LIVE: "",
    Why.ITSELF: "Launchplane",
    Why.UNDER_WAY: "Launchplane",
    Why.CURRENT: "",
    Why.PLANNED: "Launchplane",
    Why.RELEASING: "Launchplane",
    Why.REJECTED: "An agent",
    Why.CLIENT: "Client",
    Why.CLIENT_BUSY: "Client",
    Why.FAILED: "An agent",
    Why.NOT_RUNNING: "An agent",
    Why.ON_HOLD: "Whoever holds Testing",
    Why.NOT_YET: "Launchplane",
    Why.REFUSED: "Director",
    Why.NOT_WORKING: "An agent",
    Why.BEING_TESTED: "Launchplane",
    Why.CANNOT_TEST: "An agent",
    Why.OLD_CHECK: "Director",
    Why.FAILED_CHECK: "An agent",
    Why.NO_CHECK: "Director",
    Why.NO_NOTE: "An agent",
    Why.PAUSED: "Director",
}
# Each answer asks GitHub several times, so a seat that asks again at once gets the last one with its time.
ASK_AGAIN_AFTER: Final = timedelta(seconds=30)
recent_releases: Final[dict[tuple[str, int, int], tuple[datetime, dict[str, JsonValue]]]] = {}


# The page says "You" to the Director. A seat reads who that is.
def acts_next(actor: str | None) -> str:
    if not actor:
        return ""
    who = who_acts("Director" if actor == "Administrator" else actor)
    return {"agent": "An agent", "": "Launchplane"}.get(who, who)


def iso(moment: object) -> str | None:
    return moment.replace(tzinfo=UTC).isoformat() if isinstance(moment, datetime) else None


def explain_wait(row: MoveRequest) -> str:
    said = row.wait_reason or ""
    return said if not said or said in WAITS or WAITS_FOR_REQUEST.fullmatch(said) else CANT_TELL


def explain_failure(row: MoveRequest) -> tuple[str, str]:
    if row.stands != Stands.FAILED:
        return "", ""
    # A text that comes with an outcome may quote the site, so there only the outcome says what happened.
    outcome = cast(dict[str, Any], row["saved_answer"] or {}).get("outcome")
    error = "" if outcome else str(row["saved_error"] or "")
    cause = next((each for each in CAUSES if each in error), None)
    told = (cause, CAUSES[cause]) if cause else FAILED.get(cast(Outcome, outcome), (CANT_TELL, ASK_DIRECTOR))
    return (told[0], STEP_BACK) if row["rollback_to_id"] else told


# Only what a check of ours said. Every other reason may quote the site, so it stays on the page.
def tell_reason(row: MoveRequest) -> str:
    if row.stands != Stands.FAILED:
        return ""
    answer = cast(dict[str, Any], row["saved_answer"] or {})
    kept = f"{answer.get('error') or ''}\n{row['saved_error'] or ''}"
    return own_words(kept) or CANT_TELL


# These read the record as it was kept, because they give out only fixed sentences and what a check of ours said.
def describe_request(row: MoveRequest) -> dict[str, JsonValue]:
    kept = row.sudo()
    waits_for, (failed, solve) = explain_wait(kept), explain_failure(kept)
    # Only the Director ends a hold on releases, whoever the request names.
    actor = "Director" if waits_for == RELEASE_HELD else kept.next_actor
    return {
        "request": row.ids[0],
        "page": f"/odoo/{row.env.ref('launchplane.action_requests').sudo()['path']}/{row.ids[0]}",
        "lane": str(row.lane),
        "work": str(row.work),
        "stands": str(row.stands),
        "asked_by": str(row.asked_by or ""),
        "asked_at": iso(row["create_date"]),
        "run": str(row.run or ""),
        "waits_for": waits_for,
        "next": acts_next(actor or None) or ("An agent" if failed else ""),
        "since": iso(kept.wait_since),
        "expected_by": iso(kept.expected_by),
        "late": bool(kept.overdue),
        "failed": failed,
        "reason": tell_reason(kept),
        "solve": solve,
        "ended_at": iso(row.ended_at),
    }


def unfinished_requests(products: Product) -> MoveRequest:
    domain = fields.Domain([("product_id", "in", products.ids), ("stands", "in", [Stands.WAITING, Stands.WORKING])])
    return records(products.env, MoveRequest).search(domain, order="id")


def describe_version(product: Product, lane: str, build: str, generation: str) -> dict[str, JsonValue] | str:
    if not build:
        return UNKNOWN
    here = fields.Domain([("product_id", "=", product.id), ("lane", "=", lane), ("stands", "=", Stands.DONE)])
    requests = records(product.env, MoveRequest)
    put_here = moved = requests.search(here & fields.Domain("generation", "=", generation), limit=1)
    if put_here.build and put_here.build != build:
        put_here = moved = requests.browse()
    if put_here and not put_here.run:
        # A refresh of Testing's data starts the same version again, and only the move that switched to it knows the run.
        switched = fields.Domain([("build", "=", build), ("release_verdict", "=", Verdict.COMMITTED)])
        switched &= fields.Domain("ended_at", "<=", put_here.ended_at)
        moved = requests.search(here & switched, order="ended_at desc, id desc", limit=1)
    source, run = RequestStore.description(product).publishing_source, str(moved.run or "")
    version: dict[str, JsonValue] = {
        "build": build.partition("@")[2] or build,
        "run": run or UNKNOWN,
        "run_url": f"https://github.com/{source.repository}/actions/runs/{run}" if source and run else "",
        "started_by_request": put_here.ids[0] if put_here else UNKNOWN,
        "update_ended_at": iso(put_here.ended_at) or UNKNOWN,
    }
    return version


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
                served[lane] = snapshot.serving_builds.get((name, lane), ""), own_generation(check.active)
    lanes = [describe_lane(product, card, served.get(lane, ("", ""))) for lane, card in cards.items()]
    here = fields.Domain([("product_id", "=", product.id), ("name", "=", "production")])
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
    if row.stands == Stands.FAILED and row.work == Work.MOVE:
        return str(asked["failed"]), str(asked["next"]), str(asked["solve"])
    if row.stands == Stands.CANCELLED and row.work == Work.MOVE:
        return PREVIEW_CANCELLED, "An agent", "Push a new version, unless a newer run than this request's has finished."
    if row.work == Work.RETIRE and row.stands == Stands.DONE:
        return "It was removed.", "An agent", "Push a new version if the pull request is open."
    return "Launchplane couldn't confirm that it answers.", "An agent", "Open its address. Ask again in a minute."


class NoSuchChange(Exception):
    pass


def read_standing(product: Product, number: int) -> Standing | None:
    source = RequestStore.description(product).publishing_source
    try:
        return change_standing(source, number) if source else None
    except GitHostError:
        return None


def describe_change(product: Product, number: int) -> dict[str, JsonValue]:
    lane = f"preview-{number}"
    if RequestStore.description(product).single_instance:
        return explain("No previews", "A bot has no previews.", "", "Nothing.")
    last = last_lane_request(product.env, product.ids[0], lane).with_env(product.env(su=False))
    asked = describe_request(last) if last else None
    found: dict[str, JsonValue] = {"request": asked}
    reading = read_preview(product.env, product, number)
    # A request that isn't over already says what happens next.
    under_way = last.stands in (Stands.WAITING, Stands.WORKING)
    standing = None if reading.build or reading.paused or under_way else read_standing(product, number)
    if standing and (over := OVER.get(standing)):
        return explain(UNKNOWN if reading.build is None and reading.has_server else NOT_SEEN, *over) | found
    if standing == Standing.MISSING:
        raise NoSuchChange
    if not reading.has_server:
        return explain(NOT_SEEN, NEEDS_SERVER, "Director", "The Director chooses a server on the product's page.") | found
    if reading.build is None:
        return explain(UNKNOWN, "Its server didn't answer.", "Launchplane", "Ask again in a minute.") | found
    if reading.paused and not under_way:
        return explain("Asleep", "Nobody used it for a while.", "Anyone", "Open it. That wakes it.") | found
    solve = (
        "Check that the pull request is open, comes from this repository, and that its build passed. A preview starts after that."
    )
    unsure = "" if standing else " It can't tell whether the pull request is open."
    never = f"Launchplane has not been asked for one yet.{unsure}", UNKNOWN, solve
    told = explain_last_request(last, asked) if asked else never
    if not reading.build:
        return explain(NOT_SEEN, *told) | found
    found["address"], found["version"] = reading.address, describe_version(product, lane, reading.build, reading.generation)
    is_newest = last.stands == Stands.DONE or not last
    return explain("Running", *(("", "", "") if is_newest else told)) | found


# Nothing when GitHub doesn't answer.
def read_commits(product: Product, live: int | None, testing: int | None) -> PublishedCommits | None:
    source = RequestStore.description(product).publishing_source
    try:
        return published_commits(source, live, testing) if source else PublishedCommits()
    except GitHostError:
        return None


# Whether a release is offered is the product page's own judgment. Its text stays there, because it may quote the Client.
def describe_release(product: Product) -> dict[str, JsonValue]:
    site = product.sudo()
    try:
        seen = see_lanes(site)
    except ContainerHostError, inventory.InventoryUnavailable:
        seen = None
    release, box = read_release(site, seen), follow_release(site)
    why = cast(Why | None, release.get("why")) or (None if seen else Why.UNSURE)
    row = records(site.env, MoveRequest).browse(release.get("request_id") or ())
    if why is None and box and keeps_next_back(box):
        why, row = Why.RELEASING, followed_request(site)
    if why == Why.PLANNED:
        row = planned_release(site)
    # A release that waits for a person names them. The reason alone can't.
    waits_for = str(describe_request(row)["next"]) if row and why in (Why.UNDER_WAY, Why.RELEASING, Why.PLANNED) else ""
    live = seen.live if seen else LiveVersion(known=False)
    testing = seen.testing.active if seen and seen.testing else None
    version = describe_version(site, "testing", str(testing.build), own_generation(testing)) if testing else UNKNOWN
    run = UNKNOWN if isinstance(version, str) else str(version["run"])
    commits = read_commits(site, live.run, int(run) if run.isdecimal() else None)
    if commits is None:
        why, commits = why or Why.UNSURE, PublishedCommits()
    # Only the Director ends a hold on releases, before the request itself says so, too.
    if row and waits_for_resume(row):
        waits_for = "Director"
    return {
        "can_release": None if why and why.startswith(UNSURE) else not why,
        "why": str(why or ""),
        "next": waits_for or (RELEASE_NEXT[why] if why else "Director"),
        "request": row.ids[0] if row else None,
        "live": None if live.known and not live.build else {"run": str(live.run or UNKNOWN), "commit": commits.live or UNKNOWN},
        "testing": {"run": run, "commit": commits.testing or UNKNOWN},
        "testing_commits_ahead": commits.ahead,
    }


def describe_release_once(product: Product) -> dict[str, JsonValue]:
    asked, now = (product.env.cr.dbname, product.env.uid, product.ids[0]), datetime.now(UTC)
    if (kept := recent_releases.get(asked)) and now - kept[0] < ASK_AGAIN_AFTER:
        return kept[1]
    told = {"read_at": told_at(now), **describe_release(product)}
    recent_releases[asked] = now, told
    return told


def told_at(now: datetime) -> str:
    return now.replace(microsecond=0).isoformat()


def answer(body: dict[str, JsonValue]) -> http.Response:
    return json_response({"read_at": told_at(datetime.now(UTC)), **body})


def answer_about(product: Product, describe: Callable[[Product], dict[str, JsonValue]]) -> http.Response:
    try:
        return answer(describe(product))
    except NoSuchChange:
        return json_response({"error": NO_SUCH_CHANGE}, HTTPStatus.NOT_FOUND)
    except ProductError:
        return json_response({"error": "Unknown. This product's description could not be read."}, HTTPStatus.SERVICE_UNAVAILABLE)


class SeatReads(http.Controller):
    @staticmethod
    def _held(env: api.Environment, name: str) -> Product | None:
        return product_named(env, name) if can_work_on(env, name) else None

    @bearer_get("/lanes")
    def read_products(self) -> http.Response:
        if not can_operate(current.env):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        products = records(current.env, Product).search([], order="name")
        waiting = {row["product_id"].id for row in unfinished_requests(products) if describe_request(row)["next"] == "An agent"}
        listed = [{"product": str(each.name), "waits_for_agent": each.id in waiting} for each in products]
        return answer({"products": cast(JsonValue, listed)})

    @bearer_get("/lanes/<product>")
    def read_product(self, product: str) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        return answer_about(held, describe_product)

    @bearer_get("/lanes/<product>/release")
    def read_release(self, product: str) -> http.Response:
        if not (held := self._held(current.env, product)):
            return json_response({"error": NOT_HELD}, HTTPStatus.FORBIDDEN)
        return answer_about(held, lambda row: {"product": product} | describe_release_once(row))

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
