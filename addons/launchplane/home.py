import asyncio
import logging
import re
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from os import environ
from threading import Event
from time import monotonic
from typing import Any, cast
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from odoo import api, fields, models
from odoo.exceptions import AccessError, MissingError
from odoo.http import request
from odoo.http.retrying import retrying
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import ProgrammingError
from psycopg2.errors import QueryCanceled

from launchplane.act import HOST_OPERATOR
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.docker_answers import NO_PRIVATE_NETWORK, ContainerHostError
from launchplane.docker_limits import RUN_ONCE_DEADLINE_SECONDS
from launchplane.down_alert import EASTERN, confirm_outcome, eastern_time, post_notice, production_notice
from launchplane.host_backup import control_backup_subject, read_status
from launchplane.instance import InstanceState, Verdict, background_service_container_of, is_test_copy, web_address_of
from launchplane.judge import Condition, Kind, Standing, Work
from launchplane.proxy import public_lane_url
from launchplane.public_check import SITE_UNREACHABLE, Outcome, Result, Target, check_products
from launchplane.record import ATTEMPTED, COMMAND_HISTORY_PREFIX, RELEASE_HELD, Stands
from launchplane.running import InstanceAnswer, LaneAnswer, WebAddressJudged
from launchplane.steps import PREVIOUS_CHECK_PROBLEM
from launchplane.steps import Outcome as MoveOutcome
from launchplane.telling import CHECK_SAVED_FIELDS
from launchplane.updating import COPY_REFUSED, FAILED_TO_REOPEN

from . import inventory
from .assistant_waits import product_waits
from .backup_work import REOPEN_FAILURES, RESTART_FAILURES, release_can_retry
from .controllers import current as current_request
from .controllers import product_form_path
from .decisions import Question, is_director_session
from .description import product_description
from .event_intake import stuck_since
from .executor import executor_running
from .holds import product_holds
from .hosts import HostRecord, default_host_record, host_connection
from .keys import open_own
from .merges import note_title
from .models import DataHealth, data_health, human_age, latest_moves
from .people import has_group, is_seat, visible_products, who_acts, who_is_needed
from .preview_idle import is_idle_pause, latest_preview_move, preview_link
from .reports import LIVE, PRODUCTION_USES, Product
from .requests import (
    PREVIEW,
    LaneRegistration,
    MoveRequest,
    client_time,
    is_unopened_release,
    records,
    waits_for_other_backup,
    was_set_aside,
    why_not_started,
)
from .reviews import open_rejection_incidents
from .signin import HOME
from .sizing_status import request_restart
from .store import began
from .work_counts import work_rows

type LaneKey = tuple[int, str]
PUBLIC_CHECK_INTERVAL = 30
CHECK_FRESHNESS = timedelta(seconds=2 * PUBLIC_CHECK_INTERVAL)
CHECK_GAP_GRACE = timedelta(seconds=10 * PUBLIC_CHECK_INTERVAL)
UNREAD_NOTICE_AFTER = timedelta(minutes=2)
NEEDS_YOU = "Needs you. Open the site."
NEEDS_AGENT = "Needs an agent."
PAUSED_CHECK = "Production is intentionally paused."
WORK_UNDER_WAY = "Update or maintenance."
SHOWS_BACK_SOON = "Back soon page."
QUIET_CHECKS = {PAUSED_CHECK, WORK_UNDER_WAY, SHOWS_BACK_SOON}
HOST_UNREAD = "Server didn't answer."
REASON_UNKNOWN = "Reason unknown."
JOBS_OFF = "Up, but scheduled jobs are off."
LANE_UNVERIFIED = "Live site not confirmed."
UNKNOWN = "Unknown"
CHECKING = "Checking"
REQUEST_NUMBER = re.compile(r"(?i)\brequest #?\d+")
RELEASE_IDENTIFIER = re.compile(
    r"(?i)\b(?:sha256:[a-f0-9]+|[a-f0-9]{7,64}|(?:request|PR|commit)\s+#?\d+|\d{4}-\d{2}-\d{2}T\d{2}:\d{2})\b"
)
_logger = logging.getLogger(__name__)


class PublicCheck(models.Model):
    _name = "launchplane.public.check"
    _description = "Public production check"

    product_id = fields.Many2one("launchplane.product", required=True, ondelete="restrict", index=True)
    address = fields.Char(required=True)
    health_path = fields.Char(required=True)
    outcome = fields.Selection([(value.value, value.value) for value in Outcome], required=True)  # pyright: ignore[reportArgumentType]
    reason = fields.Char()
    observed = fields.Datetime(required=True)
    previous_observed = fields.Datetime()
    checked = fields.Datetime()
    latest = fields.Boolean()
    confirmed_outcome = fields.Char()
    notified_outcome = fields.Char()
    # Kept beside the site's own outcome, because its visitors may never use this name.
    second_problem = fields.Char()
    second_since = fields.Datetime()
    second_notified = fields.Char()

    _one_latest = models.UniqueIndex("(product_id) WHERE latest")


def latest_public_checks(env: api.Environment, products: list[int]) -> dict[int, PublicCheck]:
    rows = records(env, PublicCheck).sudo().search([("latest", "=", True), ("product_id", "in", products)])
    return {row["product_id"].id: row for row in rows}


def public_target(product: Product, registered: Collection[str]) -> Target | None:
    if not product.public_address or (product.production_use != LIVE and (registered or product["host_id"])):
        return None
    description = product_description(product["description"])
    if "production" in registered and (description.single_instance or product.name == CONTROL_PRODUCT):
        return None
    return Target(product.public_address, description.health_path, second_name=description.production_alias)


def public_targets(env: api.Environment, only: Collection[int] | None = None) -> dict[int, Target]:
    domain = fields.Domain("public_address", "!=", False)
    products = records(env, Product).search(domain if only is None else domain & fields.Domain("id", "in", list(only)))
    registered: dict[int, set[str]] = defaultdict(set)
    for lane in records(env, LaneRegistration).search([("product_id", "in", products.ids)]):
        registered[lane["product_id"].id].add(str(lane.name))
    return {row.ids[0]: target for row in products if (target := public_target(row, registered[row.ids[0]]))}


@dataclass(frozen=True)
class ManagedTarget(Target):
    host_id: int


@dataclass(frozen=True)
class ManagedCheck(Result):
    generation: str | None = None
    # Set only while an update behind Back soon needs someone.
    back_soon_since: datetime | None = None


def production_targets(env: api.Environment, public: dict[int, Target] | None = None) -> dict[int, Target]:
    targets = public_targets(env) if public is None else public.copy()
    lanes = records(env, LaneRegistration).search(
        [
            ("name", "=", "production"),
            ("product_id.active", "=", True),
            ("product_id.production_use", "=", LIVE),
            ("product_id.name", "!=", CONTROL_PRODUCT),
        ]
    )
    default = default_host_record(env)
    for lane in lanes:
        host: HostRecord = lane["host_id"] or default
        host_id = host.ids[0] if host else 0
        number = lane["product_id"].id
        site = targets.get(number) or Target(f"host:{host_id}", "production")
        targets[number] = ManagedTarget(site.address, site.health_path, host_id, second_name=site.second_name)
    return targets


def same_target(row: PublicCheck | None, target: Target) -> bool:
    return bool(row and row.address == target.address and row.health_path == target.health_path)


# The live site checks all the time, so its last check is when a copy was taken. A copy shows every site as it was then.
def copied_at(env: api.Environment) -> datetime | None:
    if not is_test_copy():
        return None
    last = records(env, PublicCheck).sudo().search([], order="observed desc", limit=1).observed
    return last.replace(tzinfo=UTC) if isinstance(last, datetime) else None


def fresh_observation(at: datetime, now: datetime) -> bool:
    return now - (at if at.tzinfo else at.replace(tzinfo=UTC)) < CHECK_FRESHNESS


def check_unread(reason: str | bool | None) -> bool:
    return bool(reason and reason not in QUIET_CHECKS)


def checked_live_sites(env: api.Environment) -> set[int]:
    live = records(env, Product).sudo().search([("production_use", "=", LIVE), ("name", "!=", CONTROL_PRODUCT)])
    lanes = records(env, LaneRegistration).sudo().search([("name", "=", "production"), ("product_id", "in", live.ids)])
    return {lane["product_id"].id for lane in lanes} | {product.ids[0] for product in live if product.public_address}


# None for a planned pause, an update or a site that waits for a person, which says nothing about the worker.
def check_finished(row: PublicCheck | None, now: datetime) -> bool | None:
    at = row.observed if row else None
    if row is None or not isinstance(at, datetime) or not fresh_observation(at, now):
        return False
    if row.outcome != Outcome.STUCK or row.reason == JOBS_OFF:
        return True
    return False if check_unread(row.reason) and row.reason not in (NEEDS_YOU, NEEDS_AGENT) else None


def checks_have_stopped(env: api.Environment, now: datetime) -> bool:
    sites = checked_live_sites(env)
    latest = latest_public_checks(env, list(sites))
    answers = {check_finished(latest.get(number), now) for number in sites}
    return False in answers and True not in answers


def is_change(row: PublicCheck, result: Result) -> bool:
    return row.outcome != result.outcome or (result.outcome is Outcome.STUCK and (row.reason or "") != result.reason)


def ends_quiet_time(row: PublicCheck, result: Result) -> bool:
    return row.outcome == Outcome.STUCK and not check_unread(row.reason) and check_unread(result.reason)


def alert_values(row: PublicCheck | None, result: Result, gap: bool, at: datetime) -> dict[str, Any]:
    sample = result.outcome
    confirmed = Outcome(row.confirmed_outcome or Outcome.HEALTHY) if row else Outcome.HEALTHY
    failed_before = bool(row and row.outcome == Outcome.DOWN and not gap)
    if isinstance(result, ManagedCheck) and sample is Outcome.DOWN and not failed_before:
        confirmed = Outcome.HEALTHY
    values: dict[str, Any] = {
        "confirmed_outcome": confirm_outcome(confirmed, sample, failed_before).value,
        "notified_outcome": row.notified_outcome if row else False,
    }
    continuous = (
        row
        and row.outcome == sample
        and not gap
        and (sample is not Outcome.STUCK or check_unread(row.reason) == check_unread(result.reason))
    )
    values["previous_observed"] = (row.previous_observed or row.observed) if row and continuous else at
    return values


def second_name_values(row: PublicCheck | None, target: Target, result: Result, at: datetime) -> dict[str, Any]:
    name, second = target.second_name, result.second
    unknown = {"second_problem": False, "second_since": False}
    if not name or (second and second.outcome is Outcome.HEALTHY):
        return unknown | {"second_notified": False}
    if result.outcome is not Outcome.HEALTHY or second is None or second.outcome is Outcome.STUCK:
        return unknown
    failing = bool(row and row.observed and at - row.observed <= CHECK_FRESHNESS and second_problem_of(row, name))
    return {"second_problem": f"{name}: {second.reason}"} | ({} if failing else {"second_since": at})


def second_problem_of(row: PublicCheck, name: str) -> str:
    problem = str(row.second_problem or "")
    return problem if problem.startswith(f"{name}: ") else ""


def second_name_problem(row: PublicCheck | None, target: Target | None, now: datetime) -> str:
    if not row or not target or not target.second_name or not same_target(row, target) or row.outcome != Outcome.HEALTHY:
        return ""
    return second_problem_of(row, target.second_name) if row.observed and fresh_observation(row.observed, now) else ""


def save_public_checks(
    env: api.Environment, targets: Mapping[int, Target], results: Mapping[int, Result], previous_sweep: datetime | None = None
) -> dict[int, timedelta]:
    model = records(env, PublicCheck)
    latest = latest_public_checks(env, list(results))
    current = production_targets(env)
    new: list[dict[str, Any]] = []
    downtime: dict[int, timedelta] = {}
    for number, result in results.items():
        target = targets[number]
        if current.get(number) != target:
            continue
        row = latest.get(number)
        at = result.at.replace(tzinfo=None)
        previous = row.observed if row else False
        if isinstance(previous, datetime) and previous >= at:
            continue
        same = same_target(row, target)
        previous_check = row.checked if row and same else False
        if row and same and ends_quiet_time(row, result):
            previous_check = row.observed
        values = {
            "product_id": number,
            "address": target.address,
            "health_path": target.health_path,
            "outcome": result.outcome.value,
            "reason": result.reason,
            "observed": at,
            "checked": previous_check if result.outcome is Outcome.STUCK else at,
        }
        late = isinstance(previous, datetime) and at - previous > CHECK_FRESHNESS
        gap = (
            isinstance(previous, datetime) and previous.replace(tzinfo=UTC) < previous_sweep
            if isinstance(target, ManagedTarget) and previous_sweep is not None
            else late
        )
        if not row or not same or is_change(row, result) or late:
            new.append(values | {"previous_observed": previous})
        if (
            row
            and same
            and not gap
            and result.outcome is Outcome.HEALTHY
            and row.outcome == Outcome.DOWN
            and Outcome.DOWN in notified_outcomes(row)
            and (since := row.previous_observed)
        ):
            downtime[number] = at - since
        latest_values = values | alert_values(row if same or isinstance(target, ManagedTarget) else None, result, gap, at)
        latest_values |= second_name_values(row, target, result, at)
        if row:
            row.write(latest_values)
        else:
            new.append(latest_values | {"latest": True})
    if new:
        model.create(new)
    return downtime


def read_alert_webhook(registry: Registry) -> str:
    return open_own(registry, "alerts")


def production_is_still_paused(product: Product) -> bool:
    number = product.ids[0]
    lane = records(product.env, LaneRegistration).search([("product_id", "=", number), ("name", "=", "production")], limit=1)
    if not lane:
        return False
    host: HostRecord = lane["host_id"] or default_host_record(product.env)
    return bool(host and read_managed_checks(product.env, host.ids[0], {number})[number].reason == PAUSED_CHECK)


def check_gap_notice(product: Product, check: PublicCheck | None, started: datetime, now: datetime) -> tuple[Outcome, str] | None:
    paused = bool(check and check.reason == PAUSED_CHECK)
    verdict = check.checked.replace(tzinfo=UTC) if check and check.checked else None
    last = verdict
    notified = product.check_gap_notified
    if check and check.outcome == Outcome.STUCK:
        if not check_unread(check.reason):
            last = check.observed.replace(tzinfo=UTC) if check.observed else None
        elif check.observed and fresh_observation(check.observed, now) and Outcome.STUCK in notified_outcomes(check):
            return None
    elif verdict is not None and fresh_observation(verdict, now):
        return (Outcome.HEALTHY, f"{product.display_name} is being checked again.") if notified else None

    changed = product["write_date"]
    since = max(started, changed.replace(tzinfo=UTC) if isinstance(changed, datetime) else started, last or started)
    if notified or now - since < CHECK_GAP_GRACE or (paused and production_is_still_paused(product)):
        return None
    return Outcome.STUCK, f"Can't check {product.display_name}. No result for {CHECK_GAP_GRACE // timedelta(minutes=1)} minutes."


def record_check_gap_notice(registry: Registry, number: int, notified: bool) -> None:
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})

        def record_delivery() -> None:
            live = records(env, Product).search([("id", "=", number), ("production_use", "=", LIVE)], limit=1)
            if live:
                live.check_gap_notified = notified

        retrying(record_delivery, env, close_on_commit=False)


def report_check_gaps(registry: Registry, stopped: Event, started: datetime, now: datetime) -> None:
    if stopped.is_set() or environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1" or not (webhook := read_alert_webhook(registry)):
        return
    origin = environ.get("LAUNCHPLANE_NOTICE_ORIGIN", "")
    with registry.cursor() as lock:
        lock.execute("SELECT pg_try_advisory_xact_lock(3, 2)")  # pyright: ignore[reportUnknownMemberType]
        if lock.fetchone() != (True,):
            return
        with registry.cursor() as cursor:
            env = api.Environment(cursor, SUPERUSER_ID, {})
            live = records(env, Product).search([("production_use", "=", LIVE), ("name", "!=", CONTROL_PRODUCT)])
            latest = latest_public_checks(env, live.ids)
            for product in live:
                if stopped.is_set():
                    return
                notice = check_gap_notice(product, latest.get(product.ids[0]), started, now)
                if notice is None:
                    continue
                outcome, message = notice
                link = urljoin(origin, f"{HOME}?product={product.id}") if origin else ""
                if post_notice(webhook, product.display_name or str(product.name), outcome, link=link, message=message):
                    record_check_gap_notice(registry, product.ids[0], outcome is Outcome.STUCK)
                else:
                    _logger.warning("Could not deliver the check-gap notice for product %s. Housekeeping will retry.", product.id)


def notice_due(row: PublicCheck, result: Result, notified: set[str]) -> bool:
    outcome = result.outcome
    if outcome in notified:
        return False
    if outcome is Outcome.STUCK:
        since = row.previous_observed
        return (
            isinstance(result, ManagedCheck)
            and check_unread(result.reason)
            and isinstance(since, datetime)
            and result.at.replace(tzinfo=None) - since >= UNREAD_NOTICE_AFTER
        )
    if outcome is Outcome.HEALTHY:
        return bool(notified)
    return row.confirmed_outcome == outcome


def notified_outcomes(row: PublicCheck) -> set[str]:
    return set((row.notified_outcome or "").split(",")) & {Outcome.DOWN, Outcome.STUCK}


# Names the version that runs, not the step back or key change that put it there.
def serving_name(move: MoveRequest) -> str:
    from .recovery import day_and_time, version_source, went_live

    return day_and_time(went_live(version_source(move)))[1]


def live_release_title(env: api.Environment, number: int, generation: str | None) -> str:
    if generation is None:
        return ""
    move = records(env, MoveRequest).search(
        [("product_id", "=", number), ("lane", "=", "production"), ("generation", "=", generation)], limit=1
    )
    return release_title(move) if move else ""


def release_title(move: MoveRequest) -> str:
    review = move["release_review_id"]
    for note in (review["changes"] if review and not review["temporary_hotfix"] else "", move["saved_release_changes"]):
        title = note_title(str(note or ""))
        if title and not RELEASE_IDENTIFIER.search(title):
            return title
    return ""


def deliver_production_notice(
    env: api.Environment, row: PublicCheck, result: Result, webhook: str, origin: str, down_for: timedelta | None
) -> bool:
    product = row["product_id"]
    number = product.id
    managed = isinstance(result, ManagedCheck)
    path = f"{HOME}?product={number}" if managed else product_form_path(env, number)
    reason = ""
    title = ""
    if result.outcome is Outcome.DOWN:
        if isinstance(result, ManagedCheck):
            title = live_release_title(env, number, result.generation)
    elif result.outcome is Outcome.STUCK and result.reason == HOST_UNREAD:
        reason = "Its server isn't answering."
    elif managed and result.outcome is Outcome.STUCK:
        reason = result.reason or ""
    since = (row.previous_observed or result.at).replace(tzinfo=UTC)
    message = production_notice(
        product.display_name,
        result.outcome,
        since,
        datetime.now(UTC),
        reason=reason,
        title=title,
        down_for=down_for,
        back_soon_since=result.back_soon_since if isinstance(result, ManagedCheck) else None,
    )
    if managed and result.reason == JOBS_OFF:
        message = f"{product.display_name} is up, but scheduled jobs are off."
    return post_notice(webhook, product.display_name, result.outcome, link=urljoin(origin, path) if origin else "", message=message)


def second_notice_due(row: PublicCheck, target: Target) -> bool:
    failed_before = row.second_since and row.observed and row.second_since < row.observed
    told = row.second_notified == target.second_name
    return bool(failed_before and not told and second_name_problem(row, target, datetime.now(UTC)))


def deliver_second_notice(row: PublicCheck, target: Target, webhook: str, origin: str) -> bool:
    product = row["product_id"]
    message = f"{product.display_name}'s other address, {target.second_name}, isn't working. The site is up."
    link = urljoin(origin, f"{HOME}?product={product.id}") if origin else ""
    return post_notice(webhook, product.display_name, Outcome.DOWN, link=link, message=message)


def send_public_notices(
    registry: Registry, results: Mapping[int, Result], stopped: Event, downtime: Mapping[int, timedelta] | None = None
) -> None:
    if not (webhook := read_alert_webhook(registry)):
        return
    origin = environ.get("LAUNCHPLANE_NOTICE_ORIGIN", "")
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        targets = production_targets(env)
        for number, row in latest_public_checks(env, list(results)).items():
            if stopped.is_set():
                break
            target, result = targets.get(number), results[number]
            if target is None or not same_target(row, target) or row.observed != result.at.replace(tzinfo=None):
                continue
            if row["product_id"].name == CONTROL_PRODUCT or (
                isinstance(result, ManagedCheck) and datetime.now(UTC) - result.at >= CHECK_FRESHNESS
            ):
                continue
            if second_notice_due(row, target):
                if deliver_second_notice(row, target, webhook, origin):
                    row.second_notified = target.second_name
                    cursor.commit()
                else:
                    _logger.warning("Could not deliver the second address notice for product %s. The next check will retry.", number)
            notified = notified_outcomes(row)
            if not notice_due(row, result, notified):
                continue
            if deliver_production_notice(env, row, result, webhook, origin, downtime.get(number) if downtime else None):
                row.notified_outcome = False if result.outcome is Outcome.HEALTHY else ",".join(sorted(notified | {result.outcome}))
                cursor.commit()
            else:
                _logger.warning("Could not deliver the production check notice for product %s. The next check will retry.", number)


def record_production_checks(
    registry: Registry,
    targets: Mapping[int, Target],
    results: Mapping[int, Result],
    stopped: Event,
    previous_sweep: datetime | None = None,
) -> None:
    if results and not stopped.is_set():
        with registry.cursor() as cursor:
            downtime = save_public_checks(api.Environment(cursor, SUPERUSER_ID, {}), targets, results, previous_sweep)
        send_public_notices(registry, results, stopped, downtime)


def combined_check(managed: ManagedCheck, public: Result | None) -> ManagedCheck:
    managed = replace(managed, second=public.second if public else None)
    if managed.outcome == Outcome.DOWN or (managed.outcome == Outcome.STUCK and not check_unread(managed.reason)):
        return managed
    if not public or not fresh_observation(public.at, datetime.now(UTC)):
        return replace(managed, outcome=Outcome.STUCK, reason=managed.reason or "No public check")
    if public.outcome == Outcome.DOWN or managed.outcome == Outcome.HEALTHY:
        return replace(managed, outcome=public.outcome, reason=public.reason, at=min(public.at, managed.at))
    return managed


def sample_public_checks(registry: Registry, stopped: Event, previous_sweep: datetime | None = None) -> None:
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        public = public_targets(env)
        targets = production_targets(env, public)
        last_attempt = {
            number: at.replace(tzinfo=UTC)
            for number, row in latest_public_checks(env, list(targets)).items()
            if (at := row.observed)
        }

    def probe(numbers: Collection[int]) -> dict[int, Result]:
        if not numbers or stopped.is_set():
            return {}
        order = sorted(numbers, key=lambda number: last_attempt.get(number, datetime.min.replace(tzinfo=UTC)))
        # noinspection PyBroadException
        try:
            return asyncio.run(check_products({number: public[number] for number in order}))
        except Exception:
            _logger.exception("The public production sweep failed.")
            return {number: Result(Outcome.STUCK, "No public check") for number in numbers}

    external = [n for n in public if not isinstance(targets[n], ManagedTarget)]
    record_production_checks(registry, public, probe(external), stopped)
    by_host: dict[int, dict[int, Target]] = defaultdict(dict)
    for number, target in targets.items():
        if isinstance(target, ManagedTarget):
            by_host[target.host_id][number] = target
    for host_id, lanes in by_host.items():
        if stopped.is_set():
            break
        sites = lanes.keys() & public.keys()
        results = probe(sites)
        with registry.cursor() as cursor:
            env = api.Environment(cursor, SUPERUSER_ID, {})
            managed_results = read_managed_checks(env, host_id, lanes)
        for number in sites:
            managed_results[number] = combined_check(managed_results[number], results.get(number))
        record_production_checks(registry, lanes, managed_results, stopped, previous_sweep)


def sweep_public_checks(registry: Registry, stopped: Event, previous_sweep: datetime | None = None) -> None:
    with registry.cursor() as lock:
        lock.execute("SELECT pg_try_advisory_xact_lock(3, 1)")  # pyright: ignore[reportUnknownMemberType]
        if lock.fetchone() == (True,):
            sample_public_checks(registry, stopped, previous_sweep)


def run_public_checks(registry: Registry, stopped: Event) -> None:
    previous_sweep = datetime.now(UTC)
    while not stopped.is_set():
        next_sweep = monotonic() + PUBLIC_CHECK_INTERVAL
        started = datetime.now(UTC)
        try:
            sweep_public_checks(registry, stopped, previous_sweep)
        except Exception:
            _logger.exception("Could not read or save public production checks.")
        previous_sweep = started
        stopped.wait(max(0, next_sweep - monotonic()))


@dataclass(frozen=True)
class LaneCheck:
    lane: LaneAnswer
    address: WebAddressJudged | None
    active: InstanceAnswer | None
    at: datetime
    serving: bool
    paused: bool


@dataclass(frozen=True)
class Surface:
    label: str
    reason: str = ""
    request_id: int | None = None
    next_actor: str = ""
    internal: bool = False


@dataclass
class Observed:
    checks: dict[LaneKey, LaneCheck] = field(default_factory=dict[LaneKey, LaneCheck])
    unavailable: bool = False
    pending: bool = False
    production_subjects: dict[int, str] = field(default_factory=dict[int, str])
    copy_ages: inventory.CopyAges = field(default_factory=dict[tuple[str, str], datetime | None])


def observe(snapshot: inventory.Snapshot | None) -> Observed:
    if snapshot is None:
        return Observed(unavailable=True)
    answer = inventory.LaneInventory.model_validate_json(snapshot.body)
    result = Observed(production_subjects=snapshot.production_subjects, copy_ages=snapshot.copy_ages)
    addresses = {row.web_address: row for row in answer.web_addresses}
    instances = {row.container: row for row in answer.instances}
    for lane in answer.lanes:
        key = lane.product, lane.lane
        if (owner := snapshot.lanes.get(key)) is None:
            continue
        address = addresses.get(web_address_of(*key))
        active = instances.get(address.sends_to_container or "") if address else None
        serving = bool(
            active
            and address
            and snapshot.owners.get((*key, str(active.generation))) == owner
            and address.standing is Standing.GOOD
            and snapshot.serving_builds.get(key)
        )
        paused = any(finding.kind is Kind.ROUTE_DISABLED for finding in lane.findings) and any(
            (part.product, part.lane) == key
            and part.state is InstanceState.PAUSED
            and snapshot.owners.get((*key, str(part.generation))) == owner
            for part in instances.values()
        )
        result.checks[owner, lane.lane] = LaneCheck(
            lane, address, active, snapshot.lane_read_at.get(key, answer.read_at), serving, paused
        )
    return result


def jobs_off(check: LaneCheck) -> bool:
    jobs = background_service_container_of(check.active.container) if check.active else None
    return any(
        finding.kind == Kind.NO_BACKGROUND_SERVICE
        or (finding.subject == jobs and finding.kind in {Kind.STOPPED, Kind.NOT_RUNNING, Kind.UNSTEADY})
        for finding in check.lane.findings
    )


# Work on a site someone had closed before gets as long as work that closed it. Updates measured so far took seconds, and
# Launchplane waits no longer than this for any one step. After a switch the page goes away at once.
def is_closed_too_long(check: LaneCheck | None, started: datetime, now: datetime) -> bool:
    if not (check and check.address and check.address.shows_back_soon_page):
        return False
    return now - max(check.lane.back_soon_since or started, started) > timedelta(seconds=RUN_ONCE_DEADLINE_SECONDS)


def managed_check(
    snapshot: inventory.Snapshot, check: LaneCheck | None, number: int, now: datetime, *, waiting: str = ""
) -> ManagedCheck:
    if check is None or not fresh_observation(check.at, now):
        return ManagedCheck(Outcome.STUCK, waiting or LANE_UNVERIFIED, at=now)
    lane, address, active = check.lane, check.address, check.active
    stuck = waiting and not address_down(check)
    # A release runs under Testing's server. When production has its own, it shows only Back soon, as for a planned pause.
    if not lane.a_move_is_at_work and (check.paused or (lane.in_maintenance and not stuck)):
        return ManagedCheck(Outcome.STUCK, PAUSED_CHECK, check.at)
    if stuck:
        closed = lane.back_soon_since if address and address.shows_back_soon_page else None
        return ManagedCheck(Outcome.STUCK, waiting, check.at, back_soon_since=lane.in_maintenance_since or closed)
    if not waiting and lane.a_move_is_at_work:
        return ManagedCheck(Outcome.STUCK, WORK_UNDER_WAY, check.at)
    if not waiting and address and address.shows_back_soon_page:
        return ManagedCheck(Outcome.STUCK, SHOWS_BACK_SOON, check.at)
    owner = snapshot.owners.get((lane.product, lane.lane, str(active.generation))) if active else None
    generation = active.generation if active and owner == number and isinstance(active.generation, str) else None
    if active and active.state is InstanceState.PAUSED:
        return ManagedCheck(Outcome.STUCK, LANE_UNVERIFIED, check.at, generation)
    if address_down(check):
        return ManagedCheck(Outcome.DOWN, SITE_UNREACHABLE, check.at, generation)
    if check.serving:
        if jobs_off(check):
            return ManagedCheck(Outcome.STUCK, JOBS_OFF, check.at, generation)
        return ManagedCheck(Outcome.HEALTHY, at=check.at, generation=generation)
    return ManagedCheck(Outcome.STUCK, LANE_UNVERIFIED, check.at, generation)


def read_managed_checks(env: api.Environment, host_id: int, lanes: Collection[int]) -> dict[int, ManagedCheck]:
    host = records(env, HostRecord).browse(host_id).exists()
    snapshot = None
    observed = Observed()
    if host:
        # noinspection PyBroadException
        try:
            snapshot = inventory.read_inventory(env, set(lanes), host_connection(host))
            observed = observe(snapshot)
        except ContainerHostError, inventory.InventoryUnavailable:
            snapshot = None
        except Exception:
            _logger.exception("The production host check failed for host %s.", host_id)
            snapshot = None
    now = datetime.now(UTC)
    reasons: dict[int, str] = {}
    waiting = records(env, MoveRequest).search(
        [
            ("product_id", "in", list(lanes)),
            ("lane", "=", "production"),
            ("stands", "=", Stands.WORKING),
        ]
    )
    for move in waiting:
        check = observed.checks.get((move["product_id"].id, "production"))
        if move.waiting_for not in ("Director", HOST_OPERATOR):
            if is_closed_too_long(check, began(move).replace(tzinfo=UTC), now):
                reasons[move["product_id"].id] = NEEDS_AGENT
            continue
        if release_can_retry(move):
            reason = NEEDS_YOU
        elif move.waiting_for == HOST_OPERATOR:
            reason = NEEDS_AGENT
        else:
            reason = NEEDS_YOU
        reasons[move["product_id"].id] = reason
    if snapshot is None:
        return {number: ManagedCheck(Outcome.STUCK, reasons.get(number, HOST_UNREAD), now) for number in lanes}
    return {
        number: managed_check(snapshot, observed.checks.get((number, "production")), number, now, waiting=reasons.get(number, ""))
        for number in lanes
    }


def cancelled_with_earlier_problem(move: MoveRequest) -> bool:
    return move.stands == Stands.CANCELLED and str(move.sudo()["saved_error"] or "").startswith(PREVIOUS_CHECK_PROBLEM)


def failed_over_previous(check: LaneCheck | None, last: MoveRequest, serving: MoveRequest) -> bool:
    if not check or not check.serving or not check.active or not last:
        return False
    if last.stands != Stands.FAILED and not cancelled_with_earlier_problem(last):
        return False
    if last.release_original:
        return check.active.container == last.release_original
    return bool(serving and serving.ids[0] < last.ids[0] and serving.stands == Stands.DONE and serving.lane == last.lane)


def recovery_failed(move: MoveRequest) -> bool:
    return move.stands == Stands.FAILED or (
        move.needs_operator and (move.error in REOPEN_FAILURES or move.error in RESTART_FAILURES)
    )


def missing_installed_addon(move: MoveRequest, error: str) -> bool:
    if not move["rollback_to_id"]:
        return False
    reason, _, _ = error.partition(COMMAND_HISTORY_PREFIX)
    attempted = ATTEMPTED[Work.MOVE].format(lane=move.lane, product=move.product, build=move.build)
    prefix = f"{attempted} stopped: The earlier build is missing installed addons: "
    names, separator, next_step = reason.removeprefix(prefix).partition(". Production was left as it was. ")
    return (
        reason.startswith(prefix)
        and bool(separator)
        and next_step == "Test and release a hotfix that keeps those addons' code."
        and all(name.isidentifier() for name in names.split(", "))
    )


def recovery_failure_reason(move: MoveRequest, target: str, previous: str) -> str:
    error = str(move.error or "")
    # A failed restart can leave the request waiting with no final answer.
    problem = next((event.error for event in move["attempt_ids"]["event_ids"] if event.did == CHECK_SAVED_FIELDS), None)
    if error in REOPEN_FAILURES:
        reason = f"The {previous} couldn't run on today's data." if previous else FAILED_TO_REOPEN
        return f"{problem} {reason}" if problem else reason
    if error in RESTART_FAILURES:
        return f"The {previous or 'previous version'} couldn't restart."
    answer: dict[str, Any] = move["answer"] or {}
    if answer.get("reopened_with_previous_problem") is True:
        attempted = target or "requested version"
        failed = (
            f"The {attempted} failed its checks."
            if answer.get("outcome") == MoveOutcome.CHECK_FAILED
            else problem or f"The {attempted} didn't finish."
        )
        return f"{failed} The {previous or 'previous version'} still has an earlier problem."
    if plain := next((said for said in (NO_PRIVATE_NETWORK, COPY_REFUSED) if said in error), None):
        return plain
    match answer.get("outcome"):
        case MoveOutcome.PUBLIC_CHECK_FAILED:
            return f"The {target or 'requested version'} failed the public check."
        case MoveOutcome.CHECK_FAILED:
            return f"The {target or 'requested version'} failed its checks." if move["rollback_to_id"] else "It failed its checks."
        case MoveOutcome.BACKGROUND_SERVICE_FAILED:
            return "Scheduled jobs didn't start."
        case _:
            if missing_installed_addon(move, error):
                return f"{target or 'The earlier version'} is missing an installed add-on."
            if problem or (move["rollback_to_id"] and answer.get("outcome") == MoveOutcome.NOT_UPDATED):
                return str(problem or "The earlier version can't keep today's data. Start a hotfix.")
            return REASON_UNKNOWN


def request_problem(
    label: str, move: MoveRequest, *, failure_summary: bool = False, target: str = "", previous: str = ""
) -> Surface:
    if cancelled_with_earlier_problem(move):
        who = "Director" if move.lane == "production" else "Testing operator"
        return Surface(label, "The running version still has an earlier problem.", move.ids[0], who)
    recovery = move.lane == "production" and (move["rollback_to_id"] or move["release_review_id"].temporary_hotfix)
    actor = move.next_actor or "Control administrator"
    if failure_summary or (recovery and (recovery_failed(move) or move.needs_operator)):
        return Surface(label, recovery_failure_reason(move, target, previous), move.ids[0], actor)
    reason = move.wait_reason or move.error or REASON_UNKNOWN
    return Surface(
        label,
        reason,
        move.ids[0],
        actor,
        internal=reason == move.error and move.stands != Stands.FAILED and who_acts(actor) == "agent",
    )


def waits_on_a_person(move: MoveRequest) -> Surface | None:
    if was_set_aside(move):
        return Surface("Waiting", why_not_started(move), move.ids[0], str(move.next_actor))
    if move.waiting_for == HOST_OPERATOR and executor_running():
        return Surface("Waiting", move.error or "", move.ids[0], HOST_OPERATOR, internal=True)
    return Surface("Waiting", "Updates are paused.", move.ids[0], "Director") if move.error == RELEASE_HELD else None


def move_surface(move: MoveRequest) -> Surface | None:
    from .release_schedule import waits_until
    from .store import waits_for_release_window, waits_for_room

    if not move:
        return None
    if waits := waits_on_a_person(move):
        return waits
    if (waits_for_room(move) and executor_running()) or (waits_for_other_backup(move) and not move.overdue):
        return Surface("Waiting", move.error or "", move.ids[0])
    if move.overdue or move.needs_operator:
        return request_problem("Stuck", move)
    if waits_for_release_window(move) and isinstance(move.retry_at, datetime):
        if not executor_running():
            return request_problem("Stuck", move)
        return Surface("Scheduled", move.client_progress or "", move.ids[0])
    starting = is_unopened_release(move)
    if starting and (at := waits_until(move)):
        return Surface("Scheduled", f"Goes live {client_time(move['release_client_id'], at)}.", move.ids[0])
    if starting or (move.stands == Stands.WORKING and move.work in (Work.MOVE, Work.REFRESH)):
        return Surface("Deploying")
    return None


def saved_surface(move: MoveRequest, *, registered: bool) -> Surface:
    # Reading saved error text as the viewer asks the host which secrets to mask.
    surface = move_surface(move.sudo())
    if surface and surface.request_id and surface.label != "Scheduled":
        return replace(surface, reason="Details", internal=False)
    return surface or Surface(CHECKING if registered else "")


def address_down(check: LaneCheck | None) -> bool:
    return bool(
        check and not check.paused and check.address and check.address.answers is False and not check.address.shows_back_soon_page
    )


def is_opening_preview(move: MoveRequest) -> bool:
    lane = move.lane or ""
    if (
        move.stands != Stands.WORKING
        or move.work != Work.MOVE
        or move.release_verdict == Verdict.COMMITTED
        or not PREVIEW.fullmatch(lane)
    ):
        return False
    opened = fields.Domain(
        [("work", "=", Work.MOVE), "|", ("stands", "=", Stands.DONE), ("release_verdict", "=", Verdict.COMMITTED)]
    )
    removed = fields.Domain([("work", "=", Work.RETIRE), ("stands", "=", Stands.DONE)])
    changed = opened | removed
    earlier = fields.Domain([("id", "<", move.ids[0]), ("product_id", "=", move["product_id"].id), ("lane", "=", lane)])
    last = move.search(earlier & changed, order="id desc", limit=1)
    return last.work != Work.MOVE


def lane_surface(check: LaneCheck | None, unread: bool, move: MoveRequest, data: DataHealth, failed: MoveRequest | None) -> Surface:
    if check and check.paused and not failed:
        return Surface("Paused")
    if address_down(check) and not is_opening_preview(move):
        return Surface("Down", SITE_UNREACHABLE)
    surface = move_surface(move)
    if surface and surface.label != "Scheduled":
        return surface
    if unread:
        return Surface(UNKNOWN, HOST_UNREAD)
    if failed:
        label = (
            "Check problem" if failed.stands == Stands.CANCELLED else "Release failed" if failed.lane == "production" else "Stuck"
        )
        return request_problem(label, failed)
    if data.status:
        unread = data.status == "Backup unread"
        return Surface(data.status, "Backup unknown" if unread else "No checked backup for testing")
    if check and not check.serving:
        return Surface(UNKNOWN, "Running version unknown")
    if check and check.lane.condition != Condition.GOOD:
        return Surface("Stuck", "Server check failed")
    return surface or Surface("Healthy" if check else "")


def lane_card(product: Product, name: str, check: LaneCheck | None, surface: Surface, *, private: bool) -> dict[str, Any]:
    if check and surface.label == "Healthy" and not fresh_observation(check.at, datetime.now(UTC)):
        surface = Surface(UNKNOWN, "Last check too old")
    address = check.address if check else None
    match = PREVIEW.fullmatch(name)
    url = (
        public_lane_url(address.public_host or address.web_address) if not private and address and address.sends_to_container else ""
    )
    if match and not private:
        paused = check and check.lane.in_maintenance and is_idle_pause(latest_preview_move(product.env, product.ids[0], name))
        if paused and surface.request_id is None and surface.label != "Down":
            surface = Surface("Paused")
        if url or paused or surface.label == "Paused":
            url = preview_link(str(product.name), int(match[1]))
    reason = REQUEST_NUMBER.sub("another update", surface.reason)
    return {
        "lane": name,
        "name": f"PR #{match[1]}" if match else name.capitalize(),
        "label": surface.label,
        "reason": reason if surface.request_id is None else "",
        "request": {
            "id": surface.request_id,
            "reason": "Details" if surface.internal else reason,
            "needs": who_is_needed(product.env, surface.next_actor),
        }
        if surface.request_id
        else None,
        "checked": check.at.isoformat() if address and address.answers is not None and check else None,
        "observed": check.at.isoformat() if check else None,
        "url": url,
    }


def check_surface(check: PublicCheck) -> Surface:
    if not check.observed or not fresh_observation(check.observed, copied_at(check.env) or datetime.now(UTC)):
        return Surface(UNKNOWN, "Last check too old")
    if check.outcome != Outcome.STUCK:
        return Surface(str(check.outcome), check.reason or "")
    if check.reason == PAUSED_CHECK:
        return Surface("Paused")
    return Surface("Stuck" if check.reason == JOBS_OFF else UNKNOWN, check.reason or "")


def public_card(card: dict[str, Any], target: Target, check: PublicCheck | None) -> dict[str, Any]:
    card = {**card, "url": "" if target.address.startswith("host:") else target.address}
    if not check or not same_target(check, target):
        if card["label"] == Outcome.HEALTHY:
            return card | {"label": UNKNOWN, "reason": "No public check"}
        return card
    surface = check_surface(check)
    return card | {
        "label": surface.label,
        "reason": surface.reason,
        "checked": check.checked.replace(tzinfo=UTC).isoformat() if check.checked else None,
        "observed": check.observed.replace(tzinfo=UTC).isoformat() if check.observed else None,
    }


# A copy has no server to ask, so what only a server knows stays empty.
def copied_row(row: dict[str, Any]) -> dict[str, Any]:
    def recorded(card: dict[str, Any]) -> dict[str, Any]:
        return card | {"label": "" if card["label"] == CHECKING else card["label"]}

    lanes = {name: recorded(row[name]) for name in ("testing", "production", "preview")}
    return row | lanes | {"previews": [recorded(card) for card in row["previews"]], "backup_status": ""}


def describe_backup(binding: str, subject: str | None) -> dict[str, str]:
    at = datetime.now(UTC)
    status = read_status(binding, at)
    if status is None:
        return {"backup_status": "Backup unread", "backup": "", "backup_reason": "No backup report."}
    if subject is None:
        return {
            "backup_status": "Backup unread",
            "backup": "",
            "backup_reason": "Backup can't be matched to the site.",
        }
    if status.subject != subject:
        return {
            "backup_status": "Backup unread",
            "backup": "",
            "backup_reason": "Backup report is for other data.",
        }
    age = human_age(status.newest_at.astimezone(UTC)) if status.newest_at is not None else ""
    return {
        "backup_status": "" if status.is_current(at) else "Backup overdue",
        "backup": age,
        "backup_valid_until": status.valid_until.isoformat(),
    }


# Whoever reads this got it from Launchplane, and no server answers for it.
def own_live_card(product: Product, card: dict[str, Any]) -> dict[str, Any]:
    if product.name != CONTROL_PRODUCT or is_test_copy():
        return card
    now = datetime.now(UTC)
    running = records(product.env, MoveRequest).search(
        [
            ("product_id", "=", product.ids[0]),
            ("lane", "=", "production"),
            ("work", "=", Work.MOVE.value),
            ("stands", "=", "done"),
            ("ended_at", "!=", False),
        ],
        order="ended_at desc",
        limit=1,
    )
    details = {"updated": updated_line(running, now)}
    if card["label"] in ("", CHECKING):
        seen = now.isoformat()
        details.update(label=Outcome.HEALTHY.value, checked=seen, observed=seen)
    return card | details


def product_row(
    product: Product,
    observed: Observed,
    registered: dict[str, str],
    moves: dict[LaneKey, MoveRequest],
    latest: dict[LaneKey, MoveRequest],
    generations: dict[tuple[int, str], MoveRequest],
    data: DataHealth,
    public: PublicCheck | None,
    saved_target: Target | None = None,
) -> dict[str, Any]:
    product_id = product.ids[0]
    description = product_description(product["description"])
    kind = "Odoo" if description.odoo or product.name == CONTROL_PRODUCT else "Website" if product["description"] else ""
    checks = {name: value for (owner, name), value in observed.checks.items() if owner == product_id}
    current = {name for owner, name in moves if owner == product_id}
    fallback = records(product.env, MoveRequest)
    cards: dict[str, dict[str, Any]] = {}
    now = datetime.now(UTC)
    lanes: set[str] = {"testing", "production", *checks, *registered, *current}
    for name in sorted(lanes):
        key = product_id, name
        check = checks.get(name)
        active = check.active if check else None
        last = latest.get(key, fallback)
        unread = name in registered and observed.unavailable
        lane_data = data if name == "testing" and (check or name in registered) else DataHealth(False, "", "")
        serving = generations.get((product_id, str(active.generation)), fallback) if active else fallback
        failed = last if failed_over_previous(check, last, serving) else None
        move = moves.get(key, fallback)
        surface = (
            saved_surface(move, registered=name in registered)
            if observed.pending
            else lane_surface(check, unread, move, lane_data, failed)
        )
        cards[name] = lane_card(product, name, check, surface, private=description.single_instance)
        cards[name]["data_age"] = inventory.copy_age_line(observed.copy_ages, (str(product.name), name), now)
        if serving and check and check.serving and name == "testing":
            cards[name]["serving"] = serving_name(serving)
        if serving and name == "production" and product.production_use == LIVE:
            cards[name]["updated"] = updated_line(serving, now)

    testing, production = cards.pop("testing"), cards.pop("production")
    host = product["host_id"]
    if observed.pending:
        down = public and public.outcome == Outcome.DOWN and production["label"] not in {"Paused", "Deploying"}
        if saved_target and (down or production["label"] in {"", CHECKING}):
            production = public_card(production, saved_target, public)
    elif (
        not description.single_instance
        and (product.production_use == LIVE or not checks)
        and (target := public_target(product, registered))
        and (
            "production" not in registered
            or production["label"] == Outcome.HEALTHY
            or (public and public.outcome == Outcome.DOWN and production["label"] not in {"Paused", "Deploying", Outcome.DOWN})
        )
    ):
        production = public_card(production, target, public)
    if production["label"] == Outcome.DOWN and public and check_surface(public).label == Outcome.DOWN and public.previous_observed:
        # When it went down says more than when it was last looked at.
        production |= {"checked": public.previous_observed.replace(tzinfo=UTC).isoformat()}
    production = own_live_card(product, production)
    preview = {"lane": "preview", "label": "", "reason": ""}
    if not cards and host and observed.pending:
        preview["label"] = CHECKING
    elif not cards and host and observed.unavailable:
        preview |= {"label": UNKNOWN, "reason": HOST_UNREAD}
    backup = (
        describe_backup(
            product.backup_binding or "",
            control_backup_subject() if product.name == CONTROL_PRODUCT else observed.production_subjects.get(product_id),
        )
        if product.name == CONTROL_PRODUCT
        or (
            not data.before_production
            and not (observed.pending and "production" in registered)
            and (product.backup_binding or description.database is not None)
            and (
                product.production_use != LIVE
                or not registered.get("production")
                or registered["production"] == environ.get("LAUNCHPLANE_DEFAULT_HOST")
            )
        )
        else {"backup_status": "", "backup": ""}
    )
    return {
        "id": product_id,
        "name": product.display_name,
        "kind": "Bot" if description.single_instance else kind,
        "stage": "" if product.production_use == LIVE else dict(PRODUCTION_USES).get(str(product.production_use), ""),
        "client": product["client_id"].name or "",
        "moved": product.production_use != LIVE or product.name == CONTROL_PRODUCT or "production" in {*registered, *checks},
        "testing": testing,
        "production": production,
        "previews": list(cards.values()),
        "preview": preview,
        **backup,
    }


def home_rows(
    products: Product, snapshot: inventory.Snapshot | None, observed: Observed, here: Mapping[int, set[str]] | None = None
) -> list[dict[str, Any]]:
    from .store import reserved_previews

    env = products.env
    signed_in = not request or current_request.session.uid == env.uid or (is_seat(env) and not is_test_copy())
    public = latest_public_checks(env, products.ids) if signed_in else {}
    everything = env(su=True)
    targets = production_targets(everything, public_targets(everything, products.ids)) if observed.pending and signed_in else {}
    backups = data_health(products, snapshot)
    default_host = default_host_record(env).name or ""
    registered: dict[int, dict[str, str]] = defaultdict(dict)
    previews = {product.ids[0]: reserved_previews(env, product.ids[0]) for product in products}
    for lane in records(env, LaneRegistration).search([("product_id", "in", products.ids)]):
        owner, name = lane["product_id"].id, str(lane.name)
        if name in ("testing", "production") or name in previews[owner]:
            registered[owner][name] = lane["host_id"].name or default_host
    requests = records(env, MoveRequest)
    current = requests.search([("product_id", "in", products.ids), ("stands", "in", ["working", "waiting"])], order="id")
    if here is not None:
        # A request on another host would ask that host which secrets to mask.
        current = current.browse([row.ids[0] for row in current if row.lane in here[row["product_id"].id]])
    moves = {(row["product_id"].id, str(row.lane)): row for row in current if row.stands == Stands.WORKING}
    for row in current.sorted(is_unopened_release):
        moves.setdefault((row["product_id"].id, str(row.lane)), row)
    lanes = {"production", *(name for _, name in observed.checks)}
    latest = latest_moves(env, products.ids, sorted(lanes), outcomes_only=True)
    active_generations: set[str] = set()
    for check in observed.checks.values():
        active = check.active
        if check.serving and active is not None and isinstance(active.generation, str):
            active_generations.add(active.generation)
    generations = {
        (row["product_id"].id, str(row.generation)): row
        for row in requests.search([("product_id", "in", products.ids), ("generation", "in", list(active_generations))])
    }
    return [
        product_row(
            product,
            observed,
            registered[product.ids[0]],
            moves,
            latest,
            generations,
            backups[product.ids[0]],
            public.get(product.ids[0]),
            targets.get(product.ids[0]),
        )
        for product in products
    ]


def host_rows(products: Product, host: HostRecord, snapshot: inventory.Snapshot | None) -> list[dict[str, Any]]:
    observed = observe(snapshot)
    default = default_host_record(products.env)
    here: dict[int, set[str]] = defaultdict(set)
    for lane in records(products.env, LaneRegistration).search([("product_id", "in", products.ids)]):
        if (lane["host_id"] or default) == host:
            here[lane["product_id"].id].add(str(lane.name))
    for owner, name in observed.checks:
        here[owner].add(name)
    placed = products.sudo().filtered(lambda product: product["host_id"] == host).ids
    rows: list[dict[str, Any]] = []
    involved = products.filtered(lambda product: product.id in here or product.id in placed)
    for row in home_rows(involved, snapshot, observed, here):
        lanes = here[row["id"]]
        part = {"id": row["id"], "previews": [card for card in row["previews"] if card["lane"] in lanes]}
        part |= {name: row[name] for name in ("testing", "production") if name in lanes}
        if "production" in lanes:
            part["production"] = row["production"] | {name: value for name, value in row.items() if name.startswith("backup")}
        if row["id"] in placed:
            part["preview"] = row["preview"]
        rows.append(part)
    return rows


def _open_questions(env: api.Environment, products: list[int]) -> dict[str, Any] | None:
    if not is_director_session(env):
        return None
    try:
        with env.cr.savepoint(flush=False):
            scope = fields.Domain("product_id", "in", products) | fields.Domain("product_id", "=", False)
            domain = fields.Domain("waiting_on", "=", "you") & scope
            # noinspection PyProtectedMember
            groups = cast(
                list[tuple[Product, int, int]],
                records(env, Question)._read_group(domain, ["product_id"], ["__count", "id:min"]),  # pyright: ignore[reportPrivateUsage,reportUnknownMemberType]
            )
    except (AccessError, MissingError, ProgrammingError, QueryCanceled, ValueError, SyntaxError) as error:
        _logger.warning("Could not read open questions for Home (%s)", type(error).__name__)
        return {"total": None, "by_product": {}}
    return {
        "total": sum(count for _, count, _ in groups),
        "by_product": {product.id: {"count": count, "first": first} for product, count, first in groups if product},
    }


def open_incidents(env: api.Environment, products: list[int]) -> dict[int, list[int]]:
    if not is_director_session(env):
        return {}
    incidents: dict[int, list[int]] = defaultdict(list)
    for review in open_rejection_incidents(env, products):
        incidents[review["product_id"].id].append(review["testing_id"].id)
    return incidents


def day_began(now: datetime) -> datetime:
    return now.astimezone(ZoneInfo(EASTERN)).replace(hour=0, minute=0, second=0, microsecond=0)


# When the version that runs went live. New keys on the same version are no update.
def updated_line(move: MoveRequest, now: datetime) -> str:
    while move["settings_source_id"]:
        move = move["settings_source_id"]
    if not isinstance(move.ended_at, datetime):
        return ""
    at = move.ended_at.replace(tzinfo=UTC)
    today, local = day_began(now), at.astimezone(ZoneInfo(EASTERN))
    if local >= today:
        return f"Updated {eastern_time(at, now).removesuffix(' ET')}"
    if local.date() == (today - timedelta(days=1)).date():
        return "Updated yesterday"
    return f"Updated {eastern_time(at, now, show_date=True).partition(' at ')[0]}"


def updates_today(products: Product, now: datetime) -> dict[str, int]:
    from .failed_releases import goes_on_by_itself, went_live_since

    live = products.filtered(lambda product: product["production_use"] == LIVE)
    ended = (
        records(products.env, MoveRequest)
        .sudo()
        .search(
            [
                ("product_id", "in", live.ids),
                ("lane", "=", "production"),
                ("work", "=", Work.MOVE.value),
                ("settings_source_id", "=", False),
                ("stands", "in", [Stands.DONE.value, Stands.FAILED.value]),
                ("ended_at", ">=", day_began(now).astimezone(UTC).replace(tzinfo=None)),
            ]
        )
    )
    done = ended.filtered(lambda row: row.stands == Stands.DONE)
    failed = (ended - done).filtered(lambda row: not goes_on_by_itself(row) and not went_live_since(row))
    return {"sites": len(done["product_id"]), "failed": len(failed["product_id"])}


class HomeProduct(models.Model):
    _inherit = "launchplane.product"

    def restart_web(self, workers: int | None = None, memory_mib: int | None = None) -> int:
        self.ensure_one()
        return request_restart(records(self.env, Product).browse(self.ids), workers, memory_mib)

    def _check_home_access(self) -> None:
        if not has_group(self.env, "base.group_system"):
            # noinspection PyProtectedMember,PyUnresolvedReferences
            raise AccessError(self.env._("Only administrators can open Launchplane Home."))  # pyright: ignore[reportUnknownMemberType]

    def action_questions(self) -> dict[str, Any]:
        # noinspection PyProtectedMember,PyUnresolvedReferences
        action = cast(Any, self.env["ir.actions.actions"])._for_xml_id("launchplane.action_needs_you")
        return action | {"context": {"search_default_you": True, "search_default_product_id": self.id}}

    @api.model
    @api.readonly
    def home_dashboard(self) -> dict[str, Any]:
        self._check_home_access()
        read_started = datetime.now(UTC)
        products = records(self.env, Product).search([])
        incidents = open_incidents(self.env, products.ids)
        holds = product_holds(products)
        waits = product_waits(products) if is_director_session(self.env) else {}
        work = work_rows(products)
        rows = home_rows(products, None, Observed(pending=True))
        shown: dict[str, Any]
        copied = copied_at(self.env)
        if is_test_copy():
            when = eastern_time(copied, read_started, show_date=True) if copied else ""
            shown = {"rows": [copied_row(row) for row in rows], "copied": when, "hosts": []}
        else:
            hosts = inventory.inventory_hosts(self.env, visible_products(self.env))
            shown = {"rows": rows, "copied": "", "hosts": [host.ids[0] for host in hosts]}
        return shown | {
            "rows": [
                row
                | {
                    "incidents": incidents.get(row["id"], []),
                    "holds": holds[row["id"]],
                    "work": work.get(row["id"]),
                    "waits": waits.get(row["id"], {}),
                }
                for row in shown["rows"]
            ],
            "canEndHolds": is_director_session(self.env),
            "today": updates_today(products, copied or read_started),
            "at": (copied or read_started).isoformat(),
            "questions": _open_questions(self.env, products.ids),
            "stuckWake": stuck_since(self.env),
        }

    @api.model
    @api.readonly
    def home_host(self, number: int) -> dict[str, Any]:
        self._check_home_access()
        seen = visible_products(self.env)
        host = next((row for row in inventory.inventory_hosts(self.env, seen) if row.ids[0] == number), None)
        if host is None:
            return {"read": True, "name": "", "warning": "", "rows": []}
        snapshot = None
        # noinspection PyBroadException
        try:
            snapshot = inventory.read_from_host(self.env, seen, host_connection(host))
        except ContainerHostError, inventory.InventoryUnavailable:
            pass
        except Exception:
            _logger.exception("Could not read host %s for Home.", number)
        return {
            "read": snapshot is not None,
            "name": host.name,
            "warning": inventory.certificate_warning(self.env, host),
            "rows": host_rows(records(self.env, Product).search([]), host, snapshot),
        }
