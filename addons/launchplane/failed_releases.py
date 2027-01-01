import logging
from datetime import UTC, datetime, timedelta
from os import environ
from threading import Event
from typing import cast
from urllib.parse import urljoin

from odoo import api
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.down_alert import Outcome, eastern_time, post_notice
from launchplane.instance import Verdict
from launchplane.judge import Work
from launchplane.record import Stands
from launchplane.steps import Outcome as MoveOutcome
from launchplane.updating import NOT_FINISHED

from .control_request import PROXY_WENT_BACK
from .controllers import product_form_path
from .home import (
    NEEDS_AGENT,
    PAUSED_CHECK,
    SHOWS_BACK_SOON,
    PublicCheck,
    fresh_observation,
    latest_public_checks,
    notified_outcomes,
    read_alert_webhook,
)
from .release_state import closed_since, kept_the_old_version
from .requests import LATE, MoveRequest, records, was_set_aside, why_not_started

# The site's own check runs every 30 seconds and asks twice before it calls a site down.
CHECK_GRACE = timedelta(minutes=3)
RELEASE_GRACE = timedelta(minutes=15)
KEY_CHANGE_IS_NEWS = timedelta(days=1)
EARLIER = "The earlier version is still running."
LATER = "Another version has gone live since."
JOBS_OFF = "The new version is running, but its scheduled jobs are off."
UNKNOWN = "Launchplane can't tell which version is running."
OWN_PROXY = "Launchplane's update worked, but the new proxy it brought didn't, so the old one came back. Needs an agent."
OWN_UPDATE = "Launchplane is updated and working, but the update couldn't finish. Needs an agent."

_logger = logging.getLogger(__name__)


# Key changes that failed before they had a message stay quiet.
def is_an_old_key_change(row: MoveRequest, now: datetime) -> bool:
    return bool(row["settings_source_id"]) and now.replace(tzinfo=None) - stopped_at(row) > KEY_CHANGE_IS_NEWS


def unreported_failures(env: api.Environment, now: datetime) -> MoveRequest:
    rows = records(env, MoveRequest).search(
        [
            ("lane", "=", "production"),
            ("work", "=", Work.MOVE.value),
            ("stands", "=", Stands.FAILED),
            ("failure_notified", "=", False),
            ("product_id.name", "!=", CONTROL_PRODUCT),
        ],
        order="id",
    )
    late = [("lane", "=", "production"), ("stands", "=", Stands.WAITING), ("failure_notified", "=", False)]
    unstarted = records(env, MoveRequest).search([*late, ("product_id.name", "!=", CONTROL_PRODUCT)], order="id")
    news = rows.filtered(lambda row: not goes_on_by_itself(row) and not is_an_old_key_change(row, now))
    return news | unstarted.filtered(was_set_aside)


# Nobody else would say it: the site works, so the check from the other server finds nothing wrong.
def unfinished_own_update(env: api.Environment) -> MoveRequest:
    return records(env, MoveRequest).search(
        [
            ("product_id.name", "=", CONTROL_PRODUCT),
            ("lane", "=", "production"),
            ("stands", "=", Stands.WORKING),
            ("release_switch_sent", "=", True),
            ("waiting_for", "=", "Control administrator"),
            ("failure_notified", "=", False),
        ],
        limit=1,
    )


# The update itself worked, so only its answer knows that the proxy went back.
def own_proxy_went_back(env: api.Environment) -> MoveRequest:
    done = records(env, MoveRequest).search(
        [
            ("product_id.name", "=", CONTROL_PRODUCT),
            ("lane", "=", "production"),
            ("work", "=", Work.MOVE.value),
            ("stands", "=", Stands.DONE),
            ("failure_notified", "=", False),
        ],
        order="id desc",
    )
    return done.filtered(lambda row: PROXY_WENT_BACK in (row["saved_answer"] or {}))[:1]


def stopped_at(row: MoveRequest) -> datetime:
    return cast(datetime, row.waiting_since if was_set_aside(row) else row.ended_at)


# An interrupted release is queued again once, as a new request. That one reports how it ends.
def goes_on_by_itself(row: MoveRequest) -> bool:
    return bool(row["replaced_by_id"] and not row.release_retry and str(row["saved_error"] or "").startswith(NOT_FINISHED))


# A later change of keys follows only an earlier one.
def later_releases(row: MoveRequest) -> MoveRequest:
    later = row.search(
        [
            ("id", ">", row.id),
            ("product_id", "=", row["product_id"].id),
            ("lane", "=", "production"),
            ("work", "=", Work.MOVE.value),
        ]
    )
    return later if row["settings_source_id"] else later.filtered(lambda each: not each["settings_source_id"])


def jobs_are_off(row: MoveRequest) -> bool:
    answer: dict[str, object] = row["saved_answer"] or {}
    return answer.get("outcome") == MoveOutcome.BACKGROUND_SERVICE_FAILED


# A later release that switched and went back put no other version live. One whose jobs didn't start did.
def went_live_since(row: MoveRequest) -> bool:
    switched = later_releases(row).filtered(lambda later: later.release_verdict == Verdict.COMMITTED)
    return any(later.stands == Stands.DONE or (later.stands == Stands.FAILED and jobs_are_off(later)) for later in switched)


# After its switch a release serves visitors and still cleans up. One that waits before its switch, or that takes far longer
# than a release does, is not about to settle anything.
def is_about_to_settle(later: MoveRequest, now: datetime) -> bool:
    waits = later.waiting_for and not later.release_switch_sent
    began = min(later["attempt_ids"].mapped("create_date"), default=None)
    return bool(began and not waits and now.replace(tzinfo=None) - began < RELEASE_GRACE)


# None while the site's next check or its next try may still settle it, or while a Down message is on its way instead.
def what_runs(row: MoveRequest, check: PublicCheck | None, now: datetime) -> str | None:
    if went_live_since(row):
        return LATER
    next_try = later_releases(row).filtered(lambda later: later.stands == Stands.WORKING)[:1]
    if is_about_to_settle(next_try, now):
        return None
    ended = stopped_at(row)
    observed = check.observed if check else None
    outcome = check.outcome if check and observed and observed > ended and fresh_observation(observed, now) else None
    if outcome == Outcome.DOWN:
        return None
    if jobs_are_off(row):
        return JOBS_OFF
    if check and outcome == Outcome.STUCK and check.reason in (PAUSED_CHECK, SHOWS_BACK_SOON):
        closed = closed_since(row["release_review_id"], row)
        since = f"has been closed since {eastern_time(closed.replace(tzinfo=UTC), now)}" if closed else "is closed"
        return f"The site {since}. {NEEDS_AGENT}"
    kept = was_set_aside(row) or not row["attempt_ids"] or kept_the_old_version(row["release_review_id"], row)
    if outcome == Outcome.HEALTHY:
        return EARLIER if kept and not next_try.release_switch_sent else UNKNOWN
    return None if now.replace(tzinfo=None) - ended < CHECK_GRACE else UNKNOWN


def told_down(row: MoveRequest, check: PublicCheck | None) -> bool:
    since = check and check.observed and check.observed > stopped_at(row)
    return bool(check and since and check.outcome == Outcome.DOWN and Outcome.DOWN in notified_outcomes(check))


def what_happened(row: MoveRequest) -> str:
    if was_set_aside(row):
        return f"'s release didn't start.{why_not_started(row).removeprefix(LATE)}"
    if row["settings_source_id"]:
        return "'s key change failed."
    return " couldn't go back." if row["rollback_to_id"] else "'s release failed."


def report_failed_releases(registry: Registry, stopped: Event, now: datetime) -> None:
    if environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1" or not (webhook := read_alert_webhook()):
        return
    origin = environ.get("LAUNCHPLANE_NOTICE_ORIGIN", "")
    with registry.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(3, 3)")  # pyright: ignore[reportUnknownMemberType]
        if cursor.fetchone() != (True,):
            return
        env = api.Environment(cursor, SUPERUSER_ID, {})
        unfinished = unfinished_own_update(env)
        if own := unfinished or own_proxy_went_back(env):
            message = OWN_UPDATE if unfinished else OWN_PROXY
            link = urljoin(origin, product_form_path(env, own["product_id"].id)) if origin else ""
            own.failure_notified = post_notice(webhook, "Launchplane", Outcome.STUCK, link=link, message=message)
            if own.failure_notified:
                return
            _logger.warning("Could not deliver the notice about Launchplane's own update. Housekeeping will retry.")
        failures = unreported_failures(env, now)
        checks = latest_public_checks(env, failures["product_id"].ids)
        for row in failures:
            if stopped.is_set():
                return
            product, check = row["product_id"], checks.get(row["product_id"].id)
            # The site's history keeps a failed try that another version replaced. Nobody has to act on it anymore.
            if told_down(row, check) or (row.stands == Stands.FAILED and went_live_since(row)):
                row.failure_notified = True
                continue
            if (runs := what_runs(row, check, now)) is None:
                continue
            message = f"{product.display_name}{what_happened(row)} {runs}"
            link = urljoin(origin, product_form_path(env, product.id)) if origin else ""
            if post_notice(webhook, product.display_name, Outcome.STUCK, link=link, message=message):
                row.failure_notified = True
                # The next pass sends the next one, so a crash can repeat one message at most.
                return
            else:
                _logger.warning("Could not deliver the failed release notice for product %s. Housekeeping will retry.", product.id)
