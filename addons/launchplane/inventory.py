import os
from contextlib import closing
from dataclasses import dataclass, field
from functools import partial
from time import monotonic
from typing import cast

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

from .boundary import container_host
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
    testing: dict[int, tuple[str, str]] = field(default_factory=dict[int, tuple[str, str]])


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


def serving_testing(
    status: Status, owners: dict[tuple[str, str], int | None], builds: dict[tuple[str, str], str]
) -> dict[int, tuple[str, str]]:
    testing: dict[int, tuple[str, str]] = {}
    for judged in status.lanes:
        lane = judged.lane
        key = lane.product, lane.lane
        active = lane.active
        if lane.lane == "testing" and active and active.build and active.data_set and key in builds and (product := owners.get(key)):
            testing[product] = active.build, active.data_set
    return testing


def read_running(env: api.Environment) -> bytes:
    return read_snapshot(env).body


def read_snapshot(env: api.Environment) -> Snapshot:
    env["launchplane.product"].check_access("read")
    products = visible_products(env)
    if not request:
        return read_from_host(env, products)
    # noinspection PyUnnecessaryCast
    readings = cast(
        dict[tuple[api.Environment, frozenset[int] | None], Snapshot],
        request.httprequest.environ.setdefault("launchplane.readings", {}),  # pyright: ignore[reportUnknownMemberType]
    )
    key = (env, frozenset(products) if products is not None else None)
    if key not in readings:
        readings[key] = read_from_host(env, products)
    return readings[key]


def visible_generations(store: RequestStore, parts: OnHost, products: set[int]) -> set[str]:
    with store.transaction() as reader:
        rows = records(reader, MoveRequest).search(
            [("generation", "in", sorted(part_generations(parts))), ("product_id", "in", sorted(products))]
        )
        return {str(row.generation) for row in rows}


def read_from_host(env: api.Environment, products: set[int] | None) -> Snapshot:
    deadline = monotonic() + INVENTORY_SECONDS
    owners: Owners = {}
    settings: dict[tuple[str, str], LaneDescription] = {}

    if not os.environ.get("LAUNCHPLANE_CONTAINER_HOST"):
        raise InventoryUnavailable("Reading the scratch host failed because no host is configured.")
    try:
        host = container_host()
    except (DockerException, OSError) as error:
        raise InventoryUnavailable(
            "Opening the scratch connection failed. Check the host address and client certificates."
        ) from error
    with closing(host.client):
        try:
            host.inventory_deadline = deadline
            store = RequestStore(env.registry, Gate(host), env, inventory_deadline=deadline)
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
                TraefikProxy(host),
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
        builds = serving_builds(status, host.secrets_seen())
        registrations = lane_owners(status.reading, owners)
        return Snapshot(
            cleaned_body(body, "application/json", host.secrets_seen()),
            owners,
            registrations,
            builds,
            {(d.product, d.lane, d.data_set): part_owner(owners, d) for d in status.reading.parts.data_sets},
            serving_testing(status, registrations, builds),
        )
