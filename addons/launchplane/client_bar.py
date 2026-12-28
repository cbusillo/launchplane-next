"""What a Client's own Testing site may show about one release. It reads only: every decision stays on Launchplane."""

from binascii import Error as NotBase64
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any, Final
from urllib.parse import urlencode

from odoo import api, http, models
from odoo.http import request
from odoo.tools.misc import hash_sign, verify_hash_signed  # pyright: ignore[reportUnknownVariableType]
from requests import RequestException, get
from werkzeug.exceptions import NotFound

from launchplane.instance import Verdict
from launchplane.public_check import Outcome, lane_public_host
from launchplane.record import Stands

from .backup_work import never_switched
from .controllers import allow_reader, current, json_response, unavailable_question
from .home import fresh_observation, latest_public_checks, production_targets, same_target
from .release_reviews import (
    ANSWERS,
    browser_session,
    is_serving_release,
    listed_changes,
    own_origin,
    render_review,
    review_for,
    waits_for_us,
)
from .release_start import is_unchanged
from .requests import MoveRequest, records
from .reviews import ReleaseReview, current_review
from .store import RequestStore, waits_for_release_window, was_review_testing_replaced

BAR_SCOPE: Final = "launchplane-client-bar"
# A release can wait up to 15 days for a time outside business hours. The review itself ends the pass sooner.
PASS_LIFE: Final = timedelta(days=16)
ANSWER_VERSION: Final = 1
# The public check runs every 30 seconds, so a finished release gets a few chances to be seen answering.
CONFIRMING: Final = timedelta(minutes=2)
BAR_PAGE: Final = "/environment_banner/review"
BAR_SECONDS: Final = 3
ENDED: Final[tuple[str, None]] = ("ended", None)
SAYS: Final = {
    "ready": "New version ready",
    "scheduled": "Goes live",
    "waiting": "Waiting for our team",
    "going": "Going live now",
    "live": "Live since",
    "failed": "Failed. The old version is still running.",
    "rejected": "Thanks, we got your answer.",
}


def sign_pass(review: ReleaseReview) -> str:
    return hash_sign(review.env(su=True), BAR_SCOPE, review.ids[0], expiration=PASS_LIFE)


def read_pass(env: api.Environment, signed: str) -> ReleaseReview:
    reviews = records(env(su=True), ReleaseReview)
    try:
        number: object = verify_hash_signed(env(su=True), BAR_SCOPE, signed)
    except ValueError, NotBase64:
        return reviews.browse()
    return reviews.browse(number).exists() if type(number) is int else reviews.browse()


def is_answering_since(product: models.BaseModel, moment: datetime) -> bool:
    number = product.ids[0]
    check, target = latest_public_checks(product.env, [number]).get(number), production_targets(product.env).get(number)
    healthy = check and target and same_target(check, target) and check.outcome == Outcome.HEALTHY
    checked = check.checked if check and healthy else None
    return isinstance(checked, datetime) and checked >= moment and fresh_observation(checked, datetime.now(UTC))


def finished_stage(row: MoveRequest) -> tuple[str, datetime | None]:
    ended = row.ended_at
    if not isinstance(ended, datetime) or not is_serving_release(row):
        return ENDED
    answering = is_answering_since(row["product_id"], ended)
    if row.stands == Stands.FAILED:
        kept = row.release_rollback_verified or never_switched(row)
        return ("failed" if answering and kept else "waiting"), None
    if row.release_verdict != Verdict.COMMITTED:
        return ENDED
    if answering:
        return "live", ended
    return ("going" if datetime.now(UTC) - ended.replace(tzinfo=UTC) < CONFIRMING else "waiting"), None


def accepted_stage(review: ReleaseReview) -> tuple[str, datetime | None]:
    row = review._request()  # pyright: ignore[reportPrivateUsage]
    if row.stands in (Stands.DONE, Stands.FAILED):
        return finished_stage(row)
    if row.stands not in (Stands.WAITING, Stands.WORKING):
        return ENDED if row else ("waiting", None)
    if waits_for_release_window(row) and isinstance(row.retry_at, datetime):
        on_time = row.retry_at.replace(tzinfo=UTC) > datetime.now(UTC) and not row["product_id"]["releases_held"]
        return ("scheduled", row.retry_at) if on_time else ("waiting", None)
    return ("waiting" if waits_for_us(row) or row["blocked_by_id"] else "going"), None


def release_stage(review: ReleaseReview) -> tuple[str, datetime | None]:
    if review["reopened_review_id"] or review["client_id"] != review["product_id"]["client_id"]:
        return ENDED
    if review.decision == "reject":
        # Thanks belongs to the version they rejected, not to the next one on Testing.
        return ENDED if review.temporary_hotfix or was_review_testing_replaced(review) else ("rejected", None)
    if review.decision:
        return ENDED if review.temporary_hotfix else accepted_stage(review)
    # An urgent fix is already live, so "New version ready" would be wrong. Its review stays on Launchplane.
    if review.temporary_hotfix or not is_unchanged(review):
        return ENDED
    refused = review._refusal(accepting=False)  # pyright: ignore[reportPrivateUsage]
    return ENDED if refused else ("ready", None)


def list_changes(review: ReleaseReview) -> list[dict[str, str | None]]:
    return [change._asdict() for change in listed_changes(review)]


def reader_origin(review: ReleaseReview) -> str:
    host = lane_public_host(review["product_id"].sudo()["testing_address"] or None)
    return f"https://{host}" if host else ""


def describe_release(review: ReleaseReview, own: str) -> dict[str, Any]:
    stage, at = release_stage(review)
    if stage == "ended":
        return {"version": ANSWER_VERSION, "stage": stage}
    page = f"{own}/release-reviews/{review.ids[0]}"
    return {
        "version": ANSWER_VERSION,
        "review": review.ids[0],
        "stage": stage,
        "says": SAYS[stage],
        "at": at.replace(tzinfo=UTC).isoformat() if at else None,
        # Testing can move on once the release is accepted, so the changes are listed only while they can be tried there.
        "changes": list_changes(review) if stage == "ready" else [],
        # A bar that sees "to" here fills it in and keeps its tab. An older one opens a window, which closes itself.
        "accept": f"{page}/accept?to=" if stage == "ready" else None,
        "reject": f"{page}/reject?to=" if stage == "ready" else None,
    }


# The bar hands over only where on its own site the Client was. The address itself always comes from the review.
def way_back(review: ReleaseReview, path: str) -> str:
    origin = reader_origin(review)
    on_site = path.startswith("/") and not path.startswith(("//", "/\\")) and path.isprintable()
    return f"{origin}{path if on_site else '/'}" if origin and path else ""


def can_answer_on_testing(review: ReleaseReview) -> bool:
    return bool(reader_origin(review)) and release_stage(review)[0] == "ready"


def is_odoo_site(review: ReleaseReview) -> bool:
    return bool(RequestStore.description(review["product_id"].sudo()).odoo)


# An Odoo site brings its own bar, and a version built before the bar has none. Launchplane shows it over any other site.
def shows_bar(review: ReleaseReview) -> bool:
    if not is_odoo_site(review):
        return True
    try:
        with get(f"{reader_origin(review)}{BAR_PAGE}", timeout=BAR_SECONDS, allow_redirects=False, stream=True) as page:
            return page.status_code == HTTPStatus.OK
    except RequestException:
        return False


def first_page(review: ReleaseReview) -> str:
    changed = next((change.path for change in listed_changes(review) if change.path), "")
    return changed or ("/odoo" if is_odoo_site(review) else "/")


def render_site(review: ReleaseReview, release: dict[str, Any], origin: str, landing: str) -> http.Response:
    shown = {"review": review, "release": release, "site": origin, "start": f"{origin}{landing}", "signed": sign_pass(review)}
    response = request.render("launchplane.release_site_page", shown)  # pyright: ignore[reportUnknownMemberType]
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = f"frame-src {origin}; frame-ancestors 'none'"
    return response


class ClientBar(http.Controller):
    @http.route("/client-bar", type="http", auth="public", methods=["GET", "OPTIONS"], csrf=False, save_session=False)
    def answer(self) -> http.Response:
        incoming = current.httprequest
        if incoming.method == "OPTIONS":
            # The browser asks before it sends the pass, so this answer names no site and says nothing about one.
            response = allow_reader(http.Response(status=HTTPStatus.NO_CONTENT), "*")
            response.headers["Access-Control-Allow-Headers"] = "Authorization"
            response.headers["Access-Control-Allow-Methods"] = "GET"
            return response
        review = read_pass(current.env, incoming.headers.get("Authorization", "").removeprefix("Bearer "))
        origin = reader_origin(review) if review else ""
        if not origin:
            return allow_reader(json_response({"version": ANSWER_VERSION, "stage": "ended"}), "*")
        return allow_reader(json_response(describe_release(review, own_origin(review.env))), origin)

    @http.route(
        ["/release-reviews/<int:number>", f"/release-reviews/<int:number>/<any({', '.join(ANSWERS)}):answer>"],
        type="http",
        auth="user",
        methods=["GET"],
    )
    def window(self, number: int, answer: str = "", to: str | None = None) -> http.Response:
        browser_session()
        try:
            return render_review(number, answer=answer, to=to)
        except NotFound:
            return unavailable_question()

    @http.route("/release-reviews/<int:number>/testing", type="http", auth="user", methods=["GET"])
    def open_testing(self, number: int) -> http.Response:
        browser_session()
        try:
            review = review_for(current.env, number)
        except NotFound:
            return unavailable_question()
        latest = current_review(review, review["product_id"], review["client_id"])
        # A refresh of Testing asks again about the same build, and the email still leads here.
        if latest != review and latest.build == review.build:
            return http.Response(status=HTTPStatus.SEE_OTHER, headers={"Location": f"/release-reviews/{latest.ids[0]}/testing"})
        origin, release = reader_origin(review), describe_release(review, own_origin(review.env))
        is_odoo = is_odoo_site(review)
        # An Odoo site can move on once the release is answered, and its bar already follows in the open tab.
        answered = release["stage"] in ("ended", "rejected") or (is_odoo and release["stage"] != "ready")
        if not origin or answered or not shows_bar(review):
            return http.Response(status=HTTPStatus.SEE_OTHER, headers={"Location": f"/release-reviews/{number}"})
        # Testing can move on after the answer, so a changed page may be gone.
        landing = first_page(review) if release["stage"] == "ready" else "/"
        if not is_odoo:
            return render_site(review, release, origin, landing)
        # The part after # stays in the browser, so the pass reaches no server log.
        passed = urlencode({"pass": sign_pass(review), "to": landing})
        response = http.Response(status=HTTPStatus.SEE_OTHER, headers={"Location": f"{origin}{BAR_PAGE}#{passed}"})
        response.headers["Cache-Control"] = "no-store"
        return response
