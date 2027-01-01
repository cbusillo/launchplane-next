import logging
from collections.abc import Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from itertools import count
from pathlib import Path
from threading import Event
from types import MappingProxyType
from typing import cast
from uuid import uuid4

from docker.errors import DockerException
from githubkit.exception import GitHubException
from odoo import api, fields, http, models
from odoo.exceptions import ValidationError
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import IntegrityError, OperationalError

import launchplane.git_host as git_host
from launchplane.docker_answers import ContainerHostError
from launchplane.event_hint import BODY_LIMIT, EVENT_PATH, WakeHint, signed_body, wake_hint
from launchplane.git_host import EventSource, GitHostError, PreviewChange, PreviewChanges, PreviewSigns, Publication
from launchplane.instance import LaneReading, Reading
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import Asked, CarriesASecret, Gate, RecordError, Refused
from launchplane.workflow import Publisher

from .boundary import process_secrets
from .controllers import current, json_response
from .hosts import lane_host, waiting_hosts
from .preview_idle import pending_preview_move
from .reports import Product
from .requests import PREVIEW, LaneRegistration, MoveRequest, records
from .store import (
    EventAdmission,
    EventUnchanged,
    PreviewPaused,
    Published,
    RequestStore,
    build_due_for_check,
    reopen_preview,
    reserved_previews,
)

SECRET = Path("/run/secrets/launchplane-events/webhook")
WAKE_INTERVAL = 30
WAKE_RETRY = timedelta(minutes=5)
TESTING_INTERVAL = 120
LOOKS_PER_PREVIEW_WAKE = 30
SLEEPING_PREVIEW = "Waiting for a preview to open."
APPROVED_CHANGE = "Waiting to merge a change its Client approved."
STUCK_AFTER = timedelta(minutes=30)
_logger = logging.getLogger(__name__)


class SourceWake(models.Model):
    _name = "launchplane.source.wake"
    _description = "Pending source-control event"

    repository = fields.Char(required=True)
    repository_number = fields.Char(required=True)
    version = fields.Char(required=True)
    reason = fields.Char()
    since = fields.Datetime(required=True, default=fields.Datetime.now)  # pyright: ignore[reportUnknownMemberType]
    _repository = models.Constraint("unique(repository)", "One wake per repository.")

    # The time starts over after an ordinary wait, and keeps running through repeated failures.
    def follow(self, values: dict[str, str | bool]) -> None:
        waited = self.reason in (SLEEPING_PREVIEW, APPROVED_CHANGE)
        self.write(values | ({"since": datetime.now(UTC).replace(tzinfo=None)} if waited else {}))


def publisher_for(env: api.Environment, repository: str) -> tuple[Product, Publisher] | None:
    matches: list[tuple[Product, Publisher]] = []
    for product in records(env, Product).search([]):
        source = RequestStore.description(product).publishing_source
        if source and source.repository == repository:
            matches.append((product, source))
    return matches[0] if len(matches) == 1 else None


def keep_wake(env: api.Environment, hint: WakeHint) -> bool:
    match = publisher_for(env, hint.repository)
    if not match or (hint.workflow is not None and match[1].workflow != hint.workflow):
        return False
    lock_wake(env, hint.repository)
    model = records(env, SourceWake)
    row = model.search([("repository", "=", hint.repository)], limit=1)
    values = {"repository_number": str(hint.repository_id), "version": uuid4().hex, "reason": False}
    if row:
        row.follow(values)
    else:
        model.create(values | {"repository": hint.repository})
    return True


def lock_wake(env: api.Environment, repository: str) -> None:
    env.cr.execute("SELECT pg_advisory_xact_lock(3, hashtext(%s))", [repository])  # pyright: ignore[reportUnknownMemberType]


class Events(http.Controller):
    @http.route(EVENT_PATH, type="http", auth="public", methods=["POST"], csrf=False, save_session=False)
    def receive(self) -> http.Response:
        try:
            secret = SECRET.read_bytes().strip()
        except OSError:
            secret = None
        if not secret:
            return json_response(
                {"did": "Nothing accepted", "waiting": "Signing secret", "next_actor": "Control administrator"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
        incoming = current.httprequest
        if incoming.content_length is None or incoming.content_length > BODY_LIMIT:
            return json_response(
                {"did": "Nothing accepted", "waiting": "Bounded delivery", "next_actor": "Git host"},
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
        raw = incoming.get_data()
        if not signed_body(raw, incoming.headers.get("X-Hub-Signature-256", ""), secret):
            return json_response(
                {"did": "Nothing accepted", "waiting": "Signed delivery", "next_actor": "Git host"}, HTTPStatus.UNAUTHORIZED
            )
        try:
            hint = wake_hint(raw, incoming.headers.get("X-GitHub-Event", ""))
        except ValueError:
            return json_response(
                {"did": "Nothing accepted", "waiting": "Valid delivery", "next_actor": "Git host"}, HTTPStatus.BAD_REQUEST
            )
        if hint is None or not keep_wake(current.env(su=True), hint):
            return json_response({"did": "Ignored", "waiting": None, "next_actor": None})
        return json_response({"did": "Wake kept", "waiting": "Current source", "next_actor": "Launchplane"}, HTTPStatus.ACCEPTED)


@dataclass(frozen=True)
class Wake:
    repository: str
    repository_id: int
    version: str


def pending_wakes(registry: Registry) -> list[Wake]:
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, {})
        retry_before = datetime.now(UTC).replace(tzinfo=None) - WAKE_RETRY
        due = records(env, SourceWake).search(
            [("reason", "!=", SLEEPING_PREVIEW), "|", ("reason", "=", False), ("write_date", "<=", retry_before)],
            order="create_date, id",
        )
        return [Wake(str(row.repository), int(row.repository_number), str(row.version)) for row in due]


def wake_reason(env: api.Environment, repository: str) -> str:
    return str(records(env(su=True), SourceWake).search([("repository", "=", repository)], limit=1).reason or "")


# A sleeping preview or an approved change waits for something else. Anything else waits for Launchplane.
def stuck_since(env: api.Environment) -> str:
    before = datetime.now(UTC).replace(tzinfo=None) - STUCK_AFTER
    waiting = fields.Domain("since", "<", before) & fields.Domain("reason", "not in", (SLEEPING_PREVIEW, APPROVED_CHANGE))
    found = records(env, SourceWake).sudo().search(waiting, order="since, id", limit=1)
    return cast(datetime, found.since).replace(tzinfo=UTC).isoformat() if found else ""


def finish_wake(registry: Registry, wake: Wake, reason: str) -> None:
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, {})
        lock_wake(env, wake.repository)
        row = records(env, SourceWake).search([("repository", "=", wake.repository), ("version", "=", wake.version)], limit=1)
        if row:
            if reason:
                row.follow({"reason": reason})
            else:
                row.unlink()


def revisit_preview_source(request: MoveRequest) -> None:
    if not PREVIEW.fullmatch(str(request.lane)) or not (product := request["product_id"]):
        return
    try:
        source = RequestStore.description(product).publishing_source
    except ProductError:
        _logger.info("Could not read the publisher after waking %s/%s.", request.product, request.lane)
        return
    if not source:
        return
    lock_wake(request.env, source.repository)
    wake = records(request.env, SourceWake).search([("repository", "=", source.repository)], limit=1)
    if wake:
        wake.follow({"version": uuid4().hex, "reason": False})


def admit_event(
    registry: Registry, product: str, product_id: int, source: Publisher, lane: str, publication: Published | None
) -> None:
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, {})
        target = lane_host(env, product, lane)
    if target is None:
        raise Refused(f"No server is chosen for {lane}.")
    host = target.connect(process_secrets)
    with closing(host.client):
        host.read_secrets()
        proxy = TraefikProxy(host, attached_address=None if target.is_default else target.address)
        store = RequestStore(registry, Gate(host), host_id=target.id, default=target.is_default)
        asked = Asked(
            product=product, lane=lane, work=Work.MOVE if publication else Work.RETIRE, run=publication.run if publication else None
        )

        def read_lane() -> LaneReading:
            return Reading(datetime.now(UTC), proxy.read(), host.read_for_move((product, lane))).lane(product, lane)

        store.keep(
            asked,
            SUPERUSER_ID,
            None,
            publication.build if publication else None,
            source,
            product_id,
            event=EventAdmission(publication, read_lane),
            commit=publication.commit if publication else None,
        )


def open_preview_publication(
    registry: Registry, product: str, product_id: int, git: EventSource, change: PreviewChange, waiting: list[str]
) -> Publication | None:
    lane = f"preview-{change.number}"
    try:
        with registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            reopen_preview(env, product, product_id, git.source, lane)
        return git.publication(change.head, change.number)
    except GitHostError, GitHubException, Refused, ValueError:
        waiting.append(f"Waiting for current publishing evidence for {lane}.")
        return None


# A preview can outlive its record, so every server is asked which changes it holds a preview of.
def previews_on_servers(registry: Registry, product: str) -> dict[int, list[int]]:
    holders: dict[int, list[int]] = {}
    with registry.cursor() as cr:
        targets = waiting_hosts(api.Environment(cr, SUPERUSER_ID, {}), set(), set())
    for target in targets:
        try:
            host = target.connect(process_secrets, reading=True)
            with closing(host.client):
                for number in host.previews_of(product):
                    holders.setdefault(number, []).append(cast(int, target.id))
        except ContainerHostError as error:
            _logger.warning("Could not look for forgotten previews of %s on %s: %s", product, target.name, error)
    return holders


# A lane is retired on the server its record names, so the record visits each server that holds the preview in turn.
# While work there has not ended it stays, and the retirement is asked for where it is.
def follow_preview(env: api.Environment, product: int, lane: str, server: int | None) -> None:
    if server is None:
        return
    lanes = records(env, LaneRegistration)
    known = lanes.search([("product_id", "=", product), ("name", "=", lane)])
    if not known:
        lanes.create([{"product_id": product, "name": lane, "host_id": server}])
    elif known["host_id"].id != server and not pending_preview_move(env, product, lane):
        known.write({"host_id": server})


def reconcile(registry: Registry, wake: Wake, stopped: Event) -> str:
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, {})
        match = publisher_for(env, wake.repository)
        if match is None:
            return ""
        record, source = match
        product, product_id = str(record.name), record.ids[0]
        registered = {int(number[1]) for lane in reserved_previews(env, product_id) if (number := PREVIEW.fullmatch(lane))}
        bot = RequestStore.is_bot(record)
    holders = {} if bot else previews_on_servers(registry, product)
    with git_host.reader(source.repository, events=True) as client:
        git = EventSource(client, source, wake.repository_id)
        return reconcile_publications(registry, git, product, product_id, registered, stopped, previews=not bot, holders=holders)


def listed_previews(git: EventSource, registered: set[int], waiting: list[str]) -> PreviewChanges:
    try:
        return git.previews(registered)
    except GitHostError, GitHubException, ValueError:
        waiting.append("Waiting to confirm the open previews.")
        return PreviewChanges([], set(), set())


def reconcile_publications(
    registry: Registry,
    git: EventSource,
    product: str,
    product_id: int,
    registered: set[int],
    stopped: Event,
    *,
    previews: bool = True,
    holders: Mapping[int, list[int]] = MappingProxyType({}),
) -> str:
    waiting: list[str] = []
    changes = listed_previews(git, registered.union(holders), waiting) if previews else PreviewChanges([], set(), set())
    waiting.extend(f"Waiting to confirm whether preview-{number} closed." for number in sorted(changes.unconfirmed))
    sleeping = False

    def deliver(lane: str, publication: Publication | None) -> None:
        nonlocal sleeping
        if stopped.is_set():
            raise Refused("Waiting for the lane worker to restart.")
        try:
            admit_event(registry, product, product_id, git.source, lane, publication)
        except PreviewPaused as paused:
            sleeping |= paused.newer_build
        except EventUnchanged:
            return
        except (ContainerHostError, DockerException, ProxyError, OSError, Refused) as error:
            waiting.append(str(error) if isinstance(error, Refused) else f"Waiting for a readable host for {lane}.")

    for number in sorted(changes.closed):
        for server in holders.get(number, [None]):
            with registry.cursor() as cr:
                follow_preview(api.Environment(cr, SUPERUSER_ID, {}), product_id, f"preview-{number}", server)
            deliver(f"preview-{number}", None)
    for change in (row for row in changes.opened if row.same_repository):
        if build := open_preview_publication(registry, product, product_id, git, change, waiting):
            deliver(f"preview-{change.number}", build)
    return next(iter(waiting), SLEEPING_PREVIEW if sleeping else "")


def waits_to_merge(registry: Registry, wake: Wake, stopped: Event) -> bool:
    from .approved_merges import merge_approved_changes

    return merge_approved_changes(registry, wake.repository, wake.repository_id, stopped)


def run_wakes(registry: Registry, stopped: Event) -> None:
    while not stopped.is_set():
        try:
            for wake in pending_wakes(registry):
                if stopped.is_set():
                    return
                try:
                    reason = reconcile(registry, wake, stopped)
                except GitHostError, GitHubException, ProductError, RecordError:
                    reason = "Waiting for current publishing evidence."
                except ContainerHostError, DockerException, ProxyError, OSError, CarriesASecret:
                    reason = "Waiting for a readable product host and admission check."
                except Refused as error:
                    reason = str(error)
                except (ValueError, ValidationError, IntegrityError) as error:
                    _logger.error("Source event processing failed (%s). The lane worker will continue.", type(error).__name__)
                    reason = "Waiting for the source event to be checked."
                if waits_to_merge(registry, wake, stopped) and reason in ("", SLEEPING_PREVIEW):
                    reason = APPROVED_CHANGE
                finish_wake(registry, wake, reason)
        except OperationalError:
            _logger.warning("Could not read pending source events. The lane worker will retry.")
        stopped.wait(WAKE_INTERVAL)


def follow_main(registry: Registry, number: int) -> None:
    with registry.cursor() as cr:
        product = records(api.Environment(cr, SUPERUSER_ID, {}), Product).browse(number).exists()
        if not product:
            return
        name, source = str(product.name), RequestStore.description(product).publishing_source
    if source is None:
        return
    if not git_host.has_reader():
        raise Refused("Launchplane has no GitHub App here.")
    newest = git_host.newest_update(source, None)
    if newest is None:
        return
    with suppress(EventUnchanged):
        admit_event(registry, name, number, source, "testing", newest)


# The live site gets no events, and one sent while Launchplane was closed never arrives. So a change of what the git host
# shows wakes the previews too. What was seen is kept once the wake is, so a failed look asks again.
def wake_previews(registry: Registry, number: int, seen: dict[int, PreviewSigns]) -> None:
    with registry.cursor() as cr:
        product = records(api.Environment(cr, SUPERUSER_ID, {}), Product).browse(number).exists()
        if not product:
            return
        source = RequestStore.description(product).publishing_source
    if source is None or not git_host.has_reader():
        return
    signs = git_host.preview_signs(source)
    if seen.get(number) == signs:
        return
    with git_host.explain_failed_reads(), git_host.reader(source.repository) as client:
        repository = git_host.repository_id(client, source.repository)
    with registry.cursor() as cr:
        woken = keep_wake(api.Environment(cr, SUPERUSER_ID, {}), WakeHint(source.repository, repository, None))
    if woken:
        seen[number] = signs


def check_newest(registry: Registry, number: int) -> None:
    with registry.cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, {})
        product = records(env, Product).browse(number).exists()
        if not product or not build_due_for_check(product, RequestStore.description(product)):
            return
        name = str(product.name)
        target = lane_host(env, name, "testing")
    if target is not None:
        store = RequestStore(registry, Gate(process_secrets), host_id=target.id, default=target.is_default)
        store.check_newest(name, number)


def keep_refusal(registry: Registry, number: int, reason: str) -> None:
    with registry.cursor() as cr:
        product = records(api.Environment(cr, SUPERUSER_ID, {}), Product).browse(number).exists()
        if product and (product.testing_refused or "") != reason:
            product.testing_refused = reason
            if reason:
                _logger.warning("Product %s did not get its newest build on Testing. %s", number, reason)


# A newer version can give way when its preview goes to sleep, so a preview that woke or stayed awake is looked at again.
def has_changed_sleep(env: api.Environment, product: int) -> bool:
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=2 * TESTING_INTERVAL)
    changed = [
        ("lane", "=like", "preview-%"),
        ("work", "in", [Work.BEGIN_MAINTENANCE, Work.END_MAINTENANCE]),
        ("ended_at", ">", since),
    ]
    return bool(records(env, MoveRequest).search_count([("product_id", "=", product), *changed], limit=1))


# Launchplane does not follow an archived site, so one that was just edited may have come back.
def was_just_edited(product: Product) -> bool:
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=2 * TESTING_INTERVAL)
    return bool(product.search_count([("id", "in", product.ids), ("write_date", ">", since)], limit=1))


def keep_testing_newest(registry: Registry, stopped: Event, seen: dict[int, PreviewSigns]) -> None:
    with registry.cursor() as cr:
        products = records(api.Environment(cr, SUPERUSER_ID, {}), Product).search([]).ids
    for number in products:
        if stopped.is_set():
            return
        reason = ""
        try:
            follow_main(registry, number)
        except (GitHostError, ProductError, Refused) as error:
            reason = str(error)
        except (ContainerHostError, DockerException, ProxyError, OSError, RecordError, CarriesASecret) as error:
            reason = f"The testing host or Launchplane's record could not be read ({type(error).__name__})."
        except (ValueError, ValidationError, IntegrityError) as error:
            reason = f"The newest build could not be checked ({type(error).__name__})."
        keep_refusal(registry, number, reason)
        try:
            check_newest(registry, number)
        except (ContainerHostError, ProductError, RecordError, Refused) as error:
            _logger.warning("Could not ask for a check of the version on Testing of product %s. %s", number, error)
        try:
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {})
                if has_changed_sleep(env, number) or was_just_edited(records(env, Product).browse(number)):
                    seen.pop(number, None)
            wake_previews(registry, number, seen)
        except (GitHostError, IntegrityError, ProductError) as error:
            _logger.warning("Could not look at the previews of product %s. %s", number, error)


def run_testing_updates(registry: Registry, stopped: Event) -> None:
    seen: dict[int, PreviewSigns] = {}
    for look in count():
        if stopped.is_set():
            return
        if look % LOOKS_PER_PREVIEW_WAKE == 0:
            seen.clear()
        try:
            keep_testing_newest(registry, stopped, seen)
        except OperationalError:
            _logger.warning("Could not read the products to keep Testing on main. The lane worker will retry.")
        stopped.wait(TESTING_INTERVAL)


def run_housekeeping(registry: Registry, stopped: Event) -> None:
    from .client_asks import continue_asks
    from .client_email import OTHER_SENDERS, send_waiting_emails
    from .failed_releases import report_failed_releases
    from .home import report_check_gaps
    from .image_retention import remove_old_images
    from .late_releases import set_aside_late_releases
    from .preview_idle import CommentReceipts, refresh_idle_previews
    from .proxy_updates import update_proxies
    from .release_reviews import clear_recovered_rejections
    from .snapshot_retention import prune_snapshots

    finished: dict[int, str] = {}
    published: CommentReceipts = {}
    unprepared: set[int] = set()
    started = datetime.now(UTC)
    while not stopped.is_set():
        try:
            now = datetime.now(UTC)
            # First, because an update that was cut off may have left a server without a proxy.
            update_proxies(registry, stopped, now, unprepared)
            report_check_gaps(registry, stopped, started, now)
            set_aside_late_releases(registry, now)
            report_failed_releases(registry, stopped, now)
            for send in (send_waiting_emails, *OTHER_SENDERS):
                send(registry, stopped)
            refresh_idle_previews(registry, stopped, published)
            prune_snapshots(registry, stopped, finished)
            clear_recovered_rejections(registry, stopped)
            # These wait for GitHub and the preview's server, so they come after the other chores.
            continue_asks(registry, stopped)
            remove_old_images(registry, stopped)
        except OperationalError:
            _logger.warning("Could not read housekeeping records. The lane worker will retry.")
        stopped.wait(WAKE_INTERVAL)
