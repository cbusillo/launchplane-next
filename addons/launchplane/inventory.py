import json
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from time import monotonic
from typing import Any, cast

from cryptography import x509
from docker.errors import DockerException
from odoo import api
from odoo.http import request

from launchplane.act import INVENTORY_SECONDS, LaneDescription, Lanes, Status, Stopped
from launchplane.docker_answers import ContainerHostError, inventory_time_left
from launchplane.instance import InstanceState, OnHost, Reading
from launchplane.judge import Standing
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import Gate, RecordError
from launchplane.running import running_answer
from launchplane.secret_boundary import cleaned, cleaned_body

from .boundary import process_secrets
from .hosts import Host, HostRecord, attached_hosts, host_connection
from .people import visible_products
from .provenance import resolve
from .requests import MoveRequest, records
from .status import Owners, lane_owners, part_generations, part_owner
from .store import RequestStore


class InventoryUnavailable(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    body: bytes
    owners: Owners
    lanes: dict[tuple[str, str], int | None]
    serving_builds: dict[tuple[str, str], str]
    data_sets: dict[tuple[str, str | None, str], int | None]


@dataclass(frozen=True)
class Card:
    products: str
    condition: str
    checked: str
    expiry: str
    problem: str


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
    now = datetime.now(UTC)
    try:
        target = host_connection(row)
        certificate = x509.load_pem_x509_certificate((target.credentials / "cert.pem").read_bytes())
        expiry = relative_time(certificate.not_valid_after_utc, now)
    except ContainerHostError, OSError, ValueError:
        return Card("", "Stuck", "just now", "Unavailable", "Host credential unavailable. Control administrator acts next.")
    renewal = renewal_problem(target, now) if env.is_admin() else ""
    try:
        snapshot = read_from_host(env, visible_products(env), target)
    except InventoryUnavailable as failure:
        problem = " ".join([str(failure), renewal or "Control administrator acts next."])
        return Card("", "Stuck", "just now", expiry, problem)
    answer = json.loads(snapshot.body)
    owned = {lane for lane, owner in snapshot.lanes.items() if owner is not None}
    products = ", ".join(sorted({name for name, _ in owned}))
    checked = relative_time(datetime.fromisoformat(answer["read_at"]), datetime.now(UTC))
    problems = [problem for lane in answer["lanes"] if (lane["product"], lane["lane"]) in owned for problem in lane["problems"]]
    if renewal:
        problems.insert(0, renewal)
    inactive = any(
        check["answers"] is False and not check["shows_back_soon_page"] and (check["product"], check["lane"]) in owned
        for check in answer["web_addresses"]
    )
    condition = "Down" if inactive else "Stuck" if problems else "Healthy"
    return Card(products, condition, checked, expiry, "\n".join(problems))


def renewal_problem(target: Host, now: datetime) -> str:
    status = target.credentials.parent / "renewal.json"
    try:
        failure = json.loads(status.read_text())
        due = relative_time(datetime.fromisoformat(failure["due"]), now)
        return f"{failure['error']} Control administrator acts next. Action due {due}."
    except FileNotFoundError:
        return ""
    except OSError, ValueError, TypeError, KeyError:
        return "Renewal result unavailable. Control administrator acts next."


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
        readings[key] = read_hosts(env, products)
    return readings[key]


def read_hosts(env: api.Environment, products: set[int] | None) -> Snapshot:
    answers: list[Snapshot] = []
    failures: dict[str, str] = {}
    rows = attached_hosts(env, products)
    if legacy := Host.legacy():
        try:
            answers.append(read_from_host(env, products, legacy))
        except InventoryUnavailable as failure:
            failures[legacy.name] = str(failure)
    for row in rows:
        try:
            answers.append(read_from_host(env, products, host_connection(row)))
        except (ContainerHostError, InventoryUnavailable) as failure:
            failures[str(row.name)] = str(failure)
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
    )


def visible_generations(store: RequestStore, parts: OnHost, products: set[int]) -> set[str]:
    with store.transaction() as reader:
        rows = records(reader, MoveRequest).search(
            [("generation", "in", sorted(part_generations(parts))), ("product_id", "in", sorted(products))]
        )
        return {str(row.generation) for row in rows}


def read_from_host(env: api.Environment, products: set[int] | None, target: Host) -> Snapshot:
    deadline = monotonic() + INVENTORY_SECONDS
    owners: Owners = {}
    settings: dict[tuple[str, str], LaneDescription] = {}

    try:
        host = target.connect(process_secrets)
    except (ContainerHostError, DockerException, OSError) as error:
        raise InventoryUnavailable(
            "Opening the scratch connection failed. Check the host address and client certificates."
        ) from error
    with closing(host.client):
        try:
            host.inventory_deadline = deadline
            store = RequestStore(env.registry, Gate(host), env, inventory_deadline=deadline, host_id=target.id)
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
                TraefikProxy(host, attached_address=target.address if target.id else None),
                read_working=store.working,
                read_unfinished=store.unfinished,
                read_cancels=store.recent_cancels,
            )
            status = lanes.read_status(select=select, deadline=deadline, describe_lane=lambda product, lane: settings[product, lane])
            inventory_time_left(deadline, "preparing the inventory answer")
            body = running_answer(status).model_dump_json().encode()
        except RecordError as error:
            raise InventoryUnavailable("Launchplane cannot check which products you can see.") from error
        except (ContainerHostError, ProxyError, Stopped) as error:
            message = cleaned(str(error), host.secrets_seen()) if products is None else "Could not read your products from the host."
            raise InventoryUnavailable(message) from error
        return Snapshot(
            cleaned_body(body, "application/json", host.secrets_seen()),
            owners,
            lane_owners(status.reading, owners),
            serving_builds(status, host.secrets_seen()),
            {(d.product, d.lane, d.data_set): part_owner(owners, d) for d in status.reading.parts.data_sets},
        )
