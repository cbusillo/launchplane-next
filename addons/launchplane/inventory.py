import os
from contextlib import closing
from dataclasses import dataclass
from time import monotonic
from typing import cast

from docker.errors import DockerException
from odoo import api, fields
from odoo.http import request

from launchplane.act import INVENTORY_SECONDS, Lanes, Status, Stopped
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import InstanceState, Reading
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import Gate, RecordError
from launchplane.running import running_answer
from launchplane.secret_boundary import cleaned, cleaned_body

from .people import visible_products
from .requests import MoveRequest, records
from .status import Owners, host_generations, lane_owners, part_owner, select_products
from .store import RequestStore


class HostUnreadable(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    body: bytes
    owners: Owners
    lanes: dict[tuple[str, str], int | None]
    serving_builds: dict[tuple[str, str], str]
    data_sets: dict[tuple[str, str | None, str], int | None]


def serving_builds(status: Status, secrets: frozenset[str]) -> dict[tuple[str, str], str]:
    answering = {address.web_address for address in status.web_addresses if address.answers}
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


def registration_owners(store: RequestStore, reading: Reading, products: set[int] | None) -> Owners:
    stamps = host_generations(reading)
    registered = (
        fields.Domain("product_id", "!=", False) if products is None else fields.Domain("product_id", "in", sorted(products))
    )
    with store.transaction() as env:
        requests = records(env, MoveRequest).search(
            fields.Domain.AND([registered, fields.Domain("generation", "in", sorted(stamps))])  # pyright: ignore[reportUnknownMemberType]
        )
        return {(str(row.product), str(row.lane), str(row.generation)): row["product_id"].id for row in requests}


def read_from_host(env: api.Environment, products: set[int] | None) -> Snapshot:
    deadline = monotonic() + INVENTORY_SECONDS
    owners: Owners = {}

    if not os.environ.get("LAUNCHPLANE_CONTAINER_HOST"):
        raise HostUnreadable("Reading the scratch host failed because no host is configured.")
    try:
        host = ContainerHost.from_environment()
    except (DockerException, OSError) as error:
        raise HostUnreadable("Opening the scratch connection failed. Check the host address and client certificates.") from error
    with closing(host.client):
        try:
            host.read_secrets()
            store = RequestStore(env.registry, Gate(host), env)

            def select(reading: Reading) -> Reading:
                owners.update(registration_owners(store, reading, products))
                return reading if products is None else select_products(reading, owners)

            lanes = Lanes(host, TraefikProxy(host), store.product, read_unfinished=store.unfinished, read_ended=store.ended_lately)
            status = lanes.read_status(select=select, deadline=deadline)
            if status.record_error:
                raise HostUnreadable("Launchplane cannot read the request record. Try again when its database is available.")
            body = running_answer(status, product_scoped=products is not None).model_dump_json().encode()
        except RecordError as error:
            raise HostUnreadable("Launchplane cannot check which products you can see.") from error
        except (ContainerHostError, ProxyError, Stopped) as error:
            message = cleaned(str(error), host.secrets_seen()) if products is None else "Could not read your products from the host."
            raise HostUnreadable(message) from error
        return Snapshot(
            cleaned_body(body, "application/json", host.secrets_seen()),
            owners,
            lane_owners(status.reading, owners),
            serving_builds(status, host.secrets_seen()),
            {(d.product, d.lane, d.data_set): part_owner(owners, d) for d in status.reading.parts.data_sets},
        )
