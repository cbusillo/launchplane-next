import logging
from datetime import datetime, timedelta
from os import environ
from threading import Event
from typing import cast
from urllib.parse import urljoin

from odoo import api
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.down_alert import Outcome, post_notice
from launchplane.instance import Verdict
from launchplane.judge import Work
from launchplane.record import Stands
from launchplane.steps import Outcome as MoveOutcome
from launchplane.updating import NOT_FINISHED

from .controllers import product_form_path
from .home import PublicCheck, fresh_observation, latest_public_checks, notified_outcomes, read_alert_webhook
from .release_state import kept_the_old_version
from .requests import LATE, MoveRequest, records, was_set_aside, why_not_started

# The site's own check runs every 30 seconds and asks twice before it calls a site down.
CHECK_GRACE = timedelta(minutes=3)
EARLIER = "The earlier version is still running."
LATER = "Another version has gone live since."
JOBS_OFF = "The new version is running, but its scheduled jobs are off."
UNKNOWN = "Launchplane can't tell which version is running."
OWN_UPDATE = "Launchplane is updated and working, but the update couldn't finish. Needs an agent."

_logger = logging.getLogger(__name__)


def unreported_failures(env: api.Environment) -> MoveRequest:
    rows = records(env, MoveRequest).search(
        [
            ("lane", "=", "production"),
            ("work", "=", Work.MOVE.value),
            ("stands", "=", Stands.FAILED),
            ("failure_notified", "=", False),
            ("settings_source_id", "=", False),
            ("product_id.name", "!=", CONTROL_PRODUCT),
        ],
        order="id",
    )
    late = [("lane", "=", "production"), ("stands", "=", Stands.WAITING), ("failure_notified", "=", False)]
    unstarted = records(env, MoveRequest).search([*late, ("product_id.name", "!=", CONTROL_PRODUCT)], order="id")
    return rows.filtered(lambda row: not goes_on_by_itself(row)) | unstarted.filtered(was_set_aside)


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


def stopped_at(row: MoveRequest) -> datetime:
    return cast(datetime, row.waiting_since if was_set_aside(row) else row.ended_at)


# An interrupted release is queued again once, as a new request. That one reports how it ends.
def goes_on_by_itself(row: MoveRequest) -> bool:
    return bool(row["replaced_by_id"] and not row.release_retry and str(row["saved_error"] or "").startswith(NOT_FINISHED))


# New keys put no other version live.
def has_later_release(row: MoveRequest, **state: object) -> bool:
    later = [
        ("id", ">", row.id),
        ("product_id", "=", row["product_id"].id),
        ("lane", "=", "production"),
        ("settings_source_id", "=", False),
    ]
    return bool(row.search_count([*later, *((name, "=", value) for name, value in state.items())], limit=1))


# A later release that switched and went back put no other version live either.
def went_live_since(row: MoveRequest) -> bool:
    return has_later_release(row, stands=Stands.DONE, release_verdict=Verdict.COMMITTED)


# Visitors may already see it while it finishes.
def is_later_one_switching(row: MoveRequest) -> bool:
    return has_later_release(row, stands=Stands.WORKING, release_switch_sent=True)


# None while the site's next check or a later release may still settle it, or while a Down message is on its way instead.
def what_runs(row: MoveRequest, check: PublicCheck | None, now: datetime) -> str | None:
    answer: dict[str, object] = row["saved_answer"] or {}
    if went_live_since(row):
        return LATER
    if is_later_one_switching(row):
        return None
    ended = stopped_at(row)
    observed = check.observed if check else None
    outcome = check.outcome if check and observed and observed > ended and fresh_observation(observed, now) else None
    if outcome == Outcome.DOWN:
        return None
    if answer.get("outcome") == MoveOutcome.BACKGROUND_SERVICE_FAILED:
        return JOBS_OFF
    kept = was_set_aside(row) or not row["attempt_ids"] or kept_the_old_version(row["release_review_id"], row)
    if outcome == Outcome.HEALTHY:
        return EARLIER if kept else UNKNOWN
    return None if now.replace(tzinfo=None) - ended < CHECK_GRACE else UNKNOWN


def told_down(row: MoveRequest, check: PublicCheck | None) -> bool:
    since = check and check.observed and check.observed > stopped_at(row)
    return bool(check and since and check.outcome == Outcome.DOWN and Outcome.DOWN in notified_outcomes(check))


def what_happened(row: MoveRequest) -> str:
    if was_set_aside(row):
        return f"'s release didn't start.{why_not_started(row).removeprefix(LATE)}"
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
        if own := unfinished_own_update(env):
            link = urljoin(origin, product_form_path(env, own["product_id"].id)) if origin else ""
            own.failure_notified = post_notice(webhook, "Launchplane", Outcome.STUCK, link=link, message=OWN_UPDATE)
            if own.failure_notified:
                return
            _logger.warning("Could not deliver the notice about Launchplane's own update. Housekeeping will retry.")
        failures = unreported_failures(env)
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
