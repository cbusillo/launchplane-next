import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

# noinspection PyPackageRequirements
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic
from typing import Any, cast
from zoneinfo import ZoneInfo

from cryptography import x509
from docker.errors import DockerException
from odoo import api
from odoo.http import request
from psycopg2 import OperationalError
from pydantic import BaseModel, ValidationError

from launchplane.act import INVENTORY_SECONDS, LaneDescription, Lanes, Status, Stopped
from launchplane.docker_answers import ContainerHostError, attempting, inventory_time_left
from launchplane.down_alert import EASTERN
from launchplane.host_tls import RENEW_BEFORE, RENEWAL_STALE, server_certificate
from launchplane.instance import TEST_COPY_ONLY, InstanceState, LaneReading, OnHost, Reading, Unread, is_test_copy
from launchplane.judge import Condition, Kind, Standing, serving_data_set
from launchplane.product import Product as ProductSpec
from launchplane.proxy import PROXY_NAME, ProxyError, TraefikProxy
from launchplane.proxy_swap import proxy_version
from launchplane.record import Gate, RecordError
from launchplane.running import InstanceAnswer, LaneAnswer, RunningAnswer, WebAddressJudged, running_answer
from launchplane.secret_boundary import JsonValue, cleaned, cleaned_body

from .boundary import process_secrets
from .executor import executor_running
from .hosts import Host, HostRecord, attached_hosts, default_host_record, host_connection
from .operations import OperationsUnavailable, call_operation, is_reader
from .people import can_read_host, visible_products
from .provenance import resolve
from .reports import PRELAUNCH, Product
from .requests import PREVIEW, MoveRequest, records
from .status import Owners, lane_owners, part_generations, part_owner
from .store import RequestStore


class InventoryUnavailable(Exception):
    pass


INVENTORY_ATTEMPTS = 3
SERVER_WARNING_BEFORE = timedelta(days=3)
type CopyAges = dict[tuple[str, str], datetime | None]


@dataclass(frozen=True)
class Snapshot:
    body: bytes
    owners: Owners
    lanes: dict[tuple[str, str], int | None]
    serving_builds: dict[tuple[str, str], str]
    data_sets: dict[tuple[str, str | None, str], int | None]
    testing: dict[int, TestingObservation]
    lane_read_at: dict[tuple[str, str], datetime] = field(default_factory=dict[tuple[str, str], datetime])
    production_subjects: dict[int, str] = field(default_factory=dict[int, str])
    copy_ages: CopyAges = field(default_factory=dict[tuple[str, str], datetime | None])


class TestingObservation(BaseModel):
    data_sets: dict[str, str | Unread]
    owners: dict[str, int]
    proxy_runs: bool
    proxy_version: str = ""


class LaneInventory(BaseModel):
    read_at: datetime
    lanes: list[LaneAnswer]
    instances: list[InstanceAnswer]
    web_addresses: list[WebAddressJudged]
    host_errors: dict[str, str] = {}


class InventoryAnswer(BaseModel):
    body: str
    owners: list[tuple[tuple[str, str, str], int]]
    lanes: list[tuple[tuple[str, str], int | None]]
    builds: list[tuple[tuple[str, str], str]]
    data_sets: list[tuple[tuple[str, str | None, str], int | None]]
    testing: dict[int, TestingObservation]
    lane_read_at: list[tuple[tuple[str, str], datetime]] = []
    production_subjects: dict[int, str] = {}
    copy_ages: list[tuple[tuple[str, str], datetime | None]] = []

    def snapshot(self) -> Snapshot:
        return Snapshot(
            self.body.encode(),
            dict(self.owners),
            dict(self.lanes),
            dict(self.builds),
            dict(self.data_sets),
            self.testing,
            dict(self.lane_read_at),
            self.production_subjects,
            dict(self.copy_ages),
        )

    @classmethod
    def from_snapshot(cls, snapshot: Snapshot) -> InventoryAnswer:
        return cls(
            body=snapshot.body.decode(),
            owners=list(snapshot.owners.items()),
            lanes=list(snapshot.lanes.items()),
            builds=list(snapshot.serving_builds.items()),
            data_sets=list(snapshot.data_sets.items()),
            testing=snapshot.testing,
            lane_read_at=list(snapshot.lane_read_at.items()),
            production_subjects=snapshot.production_subjects,
            copy_ages=list(snapshot.copy_ages.items()),
        )


@dataclass(frozen=True)
class Card:
    products: str
    condition: str
    checked: str
    expiry: str
    problem: str
    issuer_expiry: str = "Unavailable"
    proxy: str = ""


@dataclass(frozen=True)
class Certificates:
    problem: str
    expiry: str = "Unavailable"
    issuer_expiry: str = "Unavailable"


def relative_time(value: datetime, now: datetime) -> str:
    seconds = int((value - now).total_seconds())
    minutes = abs(seconds) // 60
    if minutes == 0:
        return "in less than a minute" if seconds > 0 else "just now"
    if minutes < 60:
        duration = f"{minutes} min"
    elif minutes < 1440:
        hours = minutes // 60
        duration = f"{hours} hour{'s' if hours != 1 else ''}"
    else:
        days = minutes // 1440
        duration = f"{days} day{'s' if days != 1 else ''}"
    return f"in {duration}" if seconds > 0 else f"{duration} ago"


def describe_host(env: api.Environment, row: HostRecord) -> Card:
    if is_test_copy():
        return Card("", "Not checked", "", "", TEST_COPY_ONLY, "")
    now = datetime.now(UTC)
    try:
        target = host_connection(row)
    except ContainerHostError as failure:
        return Card("", "Stuck", "just now", "Unavailable", str(failure))
    certificates = read_certificates(target, now, details=can_read_host(env))
    if certificates.expiry == "Unavailable":
        return Card("", "Stuck", "just now", certificates.expiry, certificates.problem)
    try:
        snapshot = read_from_host(env, visible_products(env), target)
    except InventoryUnavailable as failure:
        problem = " ".join([str(failure), certificates.problem or "Needs an agent."])
        return Card("", "Stuck", "just now", certificates.expiry, problem, certificates.issuer_expiry)
    card = summarize_host(snapshot, certificates.problem, certificates.expiry, certificates.issuer_expiry)
    return card if can_read_host(env) else replace(card, proxy="")


def certificate_warning(env: api.Environment, row: HostRecord) -> str:
    if not can_read_host(env):
        return ""
    try:
        return read_certificates(host_connection(row), datetime.now(UTC)).problem
    except ContainerHostError as failure:
        return str(failure)


def read_certificates(target: Host, now: datetime, *, details: bool = True) -> Certificates:
    renewal = renewal_problem(target, now)
    if renewal and not details:
        renewal = "Certificate renewal needs an agent."
    try:
        credentials = target.credentials.resolve(strict=True)
        clients = [x509.load_pem_x509_certificate((credentials / name).read_bytes()) for name in ("cert.pem", "executor.pem")]
    except OSError, ValueError:
        return Certificates(renewal or "Certificate couldn't be checked. Needs an agent.")
    try:
        serving = server_certificate(target.address, credentials)
        issuer = x509.load_der_x509_certificate(serving.issuer).not_valid_after_utc
    except OSError, ValueError:
        return Certificates(renewal or "Server certificate couldn't be checked. Needs an agent.")
    client_expiry = min(client.not_valid_after_utc for client in clients)
    server_expiry = min(serving.expires, issuer)
    expiry = relative_time(min(client_expiry, server_expiry), now)
    if not renewal:
        due: list[datetime] = [
            end for end, lead in ((client_expiry, RENEW_BEFORE), (server_expiry, SERVER_WARNING_BEFORE)) if end <= now + lead
        ]
        if due:
            earliest = min(due)
            verb = "expires" if earliest > now else "expired"
            renewal = f"Certificate {verb} {relative_time(earliest, now)}. Needs an agent."
    return Certificates(renewal, expiry, relative_time(issuer, now))


def summarize_host(snapshot: Snapshot, renewal: str, expiry: str, issuer_expiry: str) -> Card:
    answer = json.loads(snapshot.body)
    owned = {lane for lane, owner in snapshot.lanes.items() if owner is not None}
    registered = {name for name, _ in owned}
    discovered = {name for name, _ in snapshot.lanes} - registered
    products = ", ".join(sorted(registered | {f"{name} (unregistered)" for name in discovered}))
    checked = relative_time(datetime.fromisoformat(answer["read_at"]), datetime.now(UTC))
    problems = [line for lane in answer["lanes"] for line in card_problems(lane)]
    if not executor_running():
        problems.insert(0, "Launchplane's worker is stopped. Needs an agent.")
    if renewal:
        problems.insert(0, renewal)
    inactive = any(
        check["answers"] is False and not check["shows_back_soon_page"] and (check["product"], check["lane"]) in owned
        for check in answer["web_addresses"]
    )
    condition = "Down" if inactive else "Stuck" if problems else "Healthy"
    versions = [f"Traefik {seen.proxy_version}" for seen in snapshot.testing.values() if seen.proxy_version]
    return Card(products, condition, checked, expiry, "\n".join(problems), issuer_expiry, ", ".join(versions))


def card_problems(lane: dict[str, Any]) -> list[str]:
    findings = list(dict.fromkeys([*lane["problems"], *lane["left_unfinished"]]))
    if not findings and lane["condition"] != Condition.GOOD:
        findings.append(str(lane["condition"]).capitalize())
    return [f"{lane['product']} · {lane['lane']}: {finding}" for finding in findings]


def renewal_problem(target: Host, now: datetime) -> str:
    root = target.credentials.parent
    try:
        status = json.loads((root / "renewal.json").read_text())
        if failure := status.get("error"):
            due = relative_time(datetime.fromisoformat(status["due"]), now)
            return f"{failure} Needs an agent. Due {due}."
        if now - datetime.fromisoformat(status["checked"]) > RENEWAL_STALE:
            return "Certificate renewal is late. Needs an agent."
    except OSError, ValueError, TypeError, KeyError, AttributeError:
        return "Certificate renewal unknown. Needs an agent."
    return ""


def serving_builds(status: Status, secrets: frozenset[str]) -> dict[tuple[str, str], str]:
    answering = {address.web_address for address in status.web_addresses if address.standing is Standing.GOOD}
    builds: dict[tuple[str, str], str] = {}
    for judged in status.lanes:
        lane = judged.lane
        active = lane.active
        if (
            active
            and active.state == InstanceState.RUNNING
            and not active.is_update
            and active.build
            and lane.web_address in answering
        ):
            builds[lane.product, lane.lane] = cleaned(active.build, secrets)
    return builds


def read_running(env: api.Environment) -> bytes:
    return read_snapshot(env).body


def read_snapshot(env: api.Environment) -> Snapshot:
    env["launchplane.product"].check_access("read")
    products = visible_products(env)
    if not request:
        return read_hosts(env, products)
    # noinspection PyUnnecessaryCast
    readings = cast(
        dict[tuple[api.Environment, frozenset[int] | None], Snapshot],
        request.httprequest.environ.setdefault("launchplane.readings", {}),  # pyright: ignore[reportUnknownMemberType]
    )
    key = (env, frozenset(products) if products is not None else None)
    if key not in readings:
        try:
            readings[key] = read_hosts(env, products)
        except InventoryUnavailable:
            if site_being_read(env, products) is None:
                raise
            # A site's page still offers what Launchplane's own records allow while its servers don't answer.
            readings[key] = read_hosts(env, set())
    return readings[key]


def read_hosts(env: api.Environment, products: set[int] | None) -> Snapshot:
    answers: list[Snapshot] = []
    failures: dict[str, str] = {}
    rows = inventory_hosts(env, products)
    if products is not None and not rows:
        empty = (
            RunningAnswer(
                read_at=datetime.now(UTC),
                instances=[],
                background_services=[],
                data_sets=[],
                networks=[],
                web_addresses=[],
                lanes=[],
                requests=[],
                cancels=[],
            )
            .model_dump_json()
            .encode()
        )
        return Snapshot(empty, {}, {}, {}, {}, {})
    targets: dict[str, Host] = {}
    for row in rows:
        try:
            targets[str(row.name)] = host_connection(row)
        except ContainerHostError as failure:
            failures[str(row.name)] = str(failure)
    with ThreadPoolExecutor(max_workers=len(rows) or 1) as readers:
        # Each reader thread needs the caller's request, which carries their sign-in to the control host reader.
        reads = {
            name: readers.submit(copy_context().run, partial(read_from_host, env, products, host)) for name, host in targets.items()
        }
    for name, read in reads.items():
        try:
            answers.append(read.result())
        except (ContainerHostError, InventoryUnavailable) as failure:
            failures[name] = str(failure)
    if not answers:
        raise InventoryUnavailable(next(iter(failures.values()), "Launchplane has no configured host."))
    if len(answers) == 1 and not failures:
        return answers[0]
    bodies = [json.loads(answer.body) for answer in answers]
    body: dict[str, Any] = {
        key: min(other[key] for other in bodies) if key == "read_at" else [item for other in bodies for item in other[key]]
        for key in bodies[0]
    }
    if failures:
        body["host_errors"] = failures
    lanes: dict[tuple[str, str], int | None] = {}
    data_sets: dict[tuple[str, str | None, str], int | None] = {}
    for answer in answers:
        lanes.update((key, value) for key, value in answer.lanes.items() if value is not None)
        data_sets.update((key, value) for key, value in answer.data_sets.items() if value is not None)
    return Snapshot(
        json.dumps(body).encode(),
        {key: value for answer in answers for key, value in answer.owners.items()},
        lanes,
        {key: value for answer in answers for key, value in answer.serving_builds.items()},
        data_sets,
        {key: value for answer in answers for key, value in answer.testing.items()},
        {key: at for answer in answers for key, at in answer.lane_read_at.items() if answer.lanes.get(key) is not None},
        {key: subject for answer in answers for key, subject in answer.production_subjects.items()},
        {key: at for answer in answers for key, at in answer.copy_ages.items() if lanes.get(key) == answer.lanes.get(key)},
    )


def inventory_hosts(env: api.Environment, products: set[int] | None) -> list[HostRecord]:
    hosts = with_unrecorded_host(env, attached_hosts(env, products), products)
    if (site := site_being_read(env, products)) is None:
        return hosts
    everything = env(su=True)
    placed = records(everything, Product).browse(site)["host_id"]
    placed |= records(everything, MoveRequest).search([("product_id", "=", site)])["host_id"]
    own = with_unrecorded_host(env, [*attached_hosts(env, {site}), *placed], {site})
    return [host for host in hosts if host in own]


def site_being_read(env: api.Environment, products: set[int] | None) -> int | None:
    site = cast(dict[str, object], env.context).get("site_reading")  # pyright: ignore[reportUnknownMemberType]
    return site if isinstance(site, int) and (products is None or site in products) else None


def with_unrecorded_host(env: api.Environment, hosts: list[HostRecord], products: set[int] | None) -> list[HostRecord]:
    if not products:
        return hosts
    legacy = records(env(su=True), MoveRequest).search_count(
        [
            ("product_id", "in", sorted(products)),
            ("host_id", "=", False),
            "|",
            ("lane_id", "=", False),
            ("lane_id.host_id", "=", False),
        ],
        limit=1,
    )
    default = default_host_record(env) if legacy else None
    return [*hosts, default] if default and default not in hosts else hosts


def visible_generations(store: RequestStore, parts: OnHost, products: set[int]) -> set[str]:
    with store.transaction() as reader:
        rows = records(reader(su=True), MoveRequest).search(
            [("generation", "in", sorted(part_generations(parts))), ("product_id", "in", sorted(products))]
        )
        return {str(row.generation) for row in rows}


def read_from_host(env: api.Environment, products: set[int] | None, target: Host) -> Snapshot:
    if is_reader():
        return read_inventory(env, products, target)
    try:
        answer = call_operation(env, "inventory", {"host": target.id}, seconds=INVENTORY_SECONDS + 1)
        if answer.status != 200:
            problem = answer.body.get("error") if isinstance(answer.body, dict) else None
            raise InventoryUnavailable(problem if isinstance(problem, str) else "Launchplane could not read the assigned host.")
        return InventoryAnswer.model_validate(answer.body).snapshot()
    except (OperationsUnavailable, ValidationError) as error:
        raise InventoryUnavailable("The control host reader could not check the assigned host.") from error


def read_for_actor(env: api.Environment, host_id: JsonValue) -> JsonValue:
    env["launchplane.product"].check_access("read")
    products = visible_products(env)
    rows = inventory_hosts(env, products)
    for row in rows:
        if row.id == host_id:
            snapshot = read_inventory(env, products, host_connection(row))
            return InventoryAnswer.from_snapshot(snapshot).model_dump(mode="json")
    raise InventoryUnavailable("The requested host is unavailable.")


def read_inventory(env: api.Environment, products: set[int] | None, target: Host) -> Snapshot:
    for attempt in range(INVENTORY_ATTEMPTS):
        try:
            return inventory_once(env, products, target)
        except InventoryUnavailable as error:
            origin = error.__cause__
            if not isinstance(origin, RecordError) or not isinstance(origin.__cause__, OperationalError):
                raise
            if attempt == INVENTORY_ATTEMPTS - 1:
                raise
    raise InventoryUnavailable("Launchplane could not read the assigned host.")


def inventory_once(env: api.Environment, products: set[int] | None, target: Host) -> Snapshot:
    deadline = monotonic() + INVENTORY_SECONDS
    owners: Owners = {}
    settings: dict[tuple[str, str], LaneDescription] = {}

    try:
        host = target.connect(process_secrets, reading=True)
    except (ContainerHostError, DockerException, OSError) as error:
        raise InventoryUnavailable(
            "Opening the scratch connection failed. Check the host address and client certificates."
        ) from error
    with closing(host.client):
        try:
            host.inventory_deadline = deadline
            store = RequestStore(
                env.registry, Gate(host), env, inventory_deadline=deadline, host_id=target.id, default=target.is_default
            )
            if products is not None:
                host.inventory_generations = partial(visible_generations, store, products=products)

            def select(reading: Reading) -> Reading:
                with store.transaction() as reader:
                    resolved = resolve(reader, reading, products)
                owners.update(resolved.owners)
                settings.update(resolved.settings)
                return resolved.reading

            lanes = Lanes(
                host,
                TraefikProxy(host, attached_address=None if target.is_default else target.address),
                read_working=store.working,
                read_unfinished=store.unfinished,
                read_cancels=store.recent_cancels,
            )
            status = lanes.read_status(select=select, deadline=deadline, describe_lane=lambda product, lane: settings[product, lane])
            with attempting("Reading the proxy's version", host.address):
                proxy = host.find_container(PROXY_NAME)
            version = proxy_version(proxy.attrs["Config"]["Image"]) if proxy and proxy.status == "running" else ""
            inventory_time_left(deadline, "preparing the inventory answer")
            registrations = lane_owners(status.reading, owners)
            body = site_inventory(status, registrations, store).model_dump_json().encode()
        except RecordError as error:
            raise InventoryUnavailable("Launchplane cannot check which products you can see.") from error
        except (ContainerHostError, ProxyError, Stopped) as error:
            message = cleaned(str(error), host.secrets_seen()) if products is None else "Could not read your products from the host."
            raise InventoryUnavailable(message) from error
        builds = serving_builds(status, host.secrets_seen())
        testing_data_sets: dict[str, str | Unread] = {}
        testing_owners: dict[str, int] = {}
        for judged in status.lanes:
            testing = judged.lane
            if testing.lane != "testing":
                continue
            if (data_set := serving_data_set(testing)) is not None:
                testing_data_sets[testing.product] = data_set
            owner = registrations.get((testing.product, testing.lane))
            if owner is not None:
                testing_owners[testing.product] = owner
        return Snapshot(
            cleaned_body(body, "application/json", host.secrets_seen()),
            owners,
            registrations,
            builds,
            {(d.product, d.lane, d.data_set): part_owner(owners, d) for d in status.reading.parts.data_sets},
            {
                target.id: TestingObservation(
                    data_sets=testing_data_sets,
                    owners=testing_owners,
                    proxy_runs=status.reading.proxy.runs,
                    proxy_version=version,
                )
            }
            if target.id is not None
            else {},
            dict.fromkeys(registrations, status.reading.read_at),
            production_subjects(status, registrations, target.storage_root) if products is None else {},
            serving_copy_ages(status, registrations, owners, settings),
        )


def offline_rehearsals(status: Status, owners: dict[tuple[str, str], int | None]) -> dict[int, LaneReading]:
    candidates: dict[int, LaneReading] = {}
    for check in status.lanes:
        lane = check.lane
        if lane.lane != "production" or not lane.data_sets:
            continue
        if any(finding.kind != Kind.NO_VISITORS for finding in check.findings):
            continue
        owner = owners.get((lane.product, lane.lane))
        if owner and lane.is_unopened() and all(data.writers_stopped for data in lane.data_sets):
            candidates[owner] = lane
    return candidates


def site_inventory(status: Status, owners: dict[tuple[str, str], int | None], store: RequestStore) -> RunningAnswer:
    answer = running_answer(status)
    candidates = offline_rehearsals(status, owners)
    if not candidates or not store.host_id:
        return answer
    with store.transaction() as env:
        products = records(env(su=True), Product).search([("id", "in", list(candidates)), ("production_use", "=", PRELAUNCH)])
        for number in products.ids:
            lane = candidates[number]
            answer.lanes = [row for row in answer.lanes if (row.product, row.lane) != (lane.product, lane.lane)]
            answer.web_addresses = [row for row in answer.web_addresses if row.web_address != lane.web_address]
    return answer


def serving_copy_ages(
    status: Status, lanes: dict[tuple[str, str], int | None], owners: Owners, settings: dict[tuple[str, str], LaneDescription]
) -> CopyAges:
    data = {(row.product, row.lane, row.data_set): row for row in status.reading.parts.data_sets}
    ages: CopyAges = {}
    for judged in status.lanes:
        lane = judged.lane
        key = lane.product, lane.lane
        if (owner := lanes.get(key)) is None or (lane.lane != "testing" and not PREVIEW.fullmatch(lane.lane)):
            continue
        product = settings[key].product
        if isinstance(product, ProductSpec) and product.guest_backup_only:
            continue
        selected = serving_data_set(lane)
        if selected is None or (lane.route.file is None and lane.route.loaded is None):
            continue
        pair = data.get((*key, selected)) if isinstance(selected, str) else None
        ages[key] = pair.live_backup_at if pair is not None and part_owner(owners, pair) == owner else None
    return ages


def copy_age_line(ages: CopyAges, key: tuple[str, str], now: datetime) -> str:
    if key not in ages:
        return ""
    captured = ages[key]
    if captured is None or captured.utcoffset() is None or captured > now:
        return "Data age unknown"
    eastern = ZoneInfo(EASTERN)
    days = (now.astimezone(eastern).date() - captured.astimezone(eastern).date()).days
    return "Data from today" if days == 0 else "Data 1 day old" if days == 1 else f"Data {days} days old"


def production_subjects(status: Status, owners: dict[tuple[str, str], int | None], root: str) -> dict[int, str]:
    if not root:
        return {}
    subjects: dict[int, str] = {}
    for each in status.lanes:
        if each.lane.lane != "production":
            continue
        owner = owners.get((each.lane.product, each.lane.lane))
        if owner is None:
            continue
        data_set = serving_data_set(each.lane)
        if isinstance(data_set, str):
            subjects[owner] = f"{root}/{data_set}"
    return subjects
