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
from launchplane.judge import Work
from launchplane.record import Stands
from launchplane.steps import Outcome as MoveOutcome

from .controllers import product_form_path
from .home import PublicCheck, latest_public_checks, notified_outcomes, read_alert_webhook
from .release_state import kept_the_old_version
from .reports import PRELAUNCH
from .requests import MoveRequest, records

NOTICE_LIFE = timedelta(days=1)
# The site's own check runs every 30 seconds and asks twice before it calls a site down.
CHECK_GRACE = timedelta(minutes=3)
EARLIER = "The earlier version is still running."
UNKNOWN = "Launchplane can't tell which version is running."

_logger = logging.getLogger(__name__)


def unreported_failures(env: api.Environment, now: datetime) -> MoveRequest:
    rows = records(env, MoveRequest).search(
        [
            ("lane", "=", "production"),
            ("work", "=", Work.MOVE.value),
            ("stands", "=", Stands.FAILED),
            ("ended_at", ">", now.replace(tzinfo=None) - NOTICE_LIFE),
            ("failure_notified", "=", False),
            ("settings_source_id", "=", False),
            ("cancel_asked_at", "=", False),
            ("replaced_by_id", "=", False),
            ("product_id.production_use", "!=", PRELAUNCH),
            ("product_id.name", "!=", CONTROL_PRODUCT),
        ],
        order="id",
    )
    return rows.filtered(lambda row: not is_live_without_jobs(row))


# The new version is live. The site's own check already says that its scheduled jobs are off.
def is_live_without_jobs(row: MoveRequest) -> bool:
    answer: dict[str, object] = row["saved_answer"] or {}
    return answer.get("outcome") == MoveOutcome.BACKGROUND_SERVICE_FAILED


def told_down(check: PublicCheck | None) -> bool:
    return bool(check and check.outcome == Outcome.DOWN and Outcome.DOWN in notified_outcomes(check))


# None while the site's next check may still settle it.
def what_runs(row: MoveRequest, check: PublicCheck | None, now: datetime) -> str | None:
    ended = cast(datetime, row.ended_at)
    up = check is not None and bool(check.observed and check.observed > ended) and check.outcome == Outcome.HEALTHY
    if up:
        return EARLIER if not row["attempt_ids"] or kept_the_old_version(row["release_review_id"], row) else UNKNOWN
    return None if now.replace(tzinfo=None) - ended < CHECK_GRACE else UNKNOWN


def report_failed_releases(registry: Registry, stopped: Event, now: datetime) -> None:
    if environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1" or not (webhook := read_alert_webhook()):
        return
    origin = environ.get("LAUNCHPLANE_NOTICE_ORIGIN", "")
    with registry.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(3, 3)")  # pyright: ignore[reportUnknownMemberType]
        if cursor.fetchone() != (True,):
            return
        env = api.Environment(cursor, SUPERUSER_ID, {})
        failures = unreported_failures(env, now)
        checks = latest_public_checks(env, failures["product_id"].ids)
        for row in failures:
            if stopped.is_set():
                return
            product, check = row["product_id"], checks.get(row["product_id"].id)
            if told_down(check):
                row.failure_notified = True
                continue
            if (runs := what_runs(row, check, now)) is None:
                continue
            failed = " couldn't go back" if row["rollback_to_id"] else "'s release failed"
            message = f"{product.display_name}{failed}. {runs}"
            link = urljoin(origin, product_form_path(env, product.id)) if origin else ""
            if post_notice(webhook, product.display_name, Outcome.STUCK, link=link, message=message):
                row.failure_notified = True
            else:
                _logger.warning("Could not deliver the failed release notice for product %s. Housekeeping will retry.", product.id)
