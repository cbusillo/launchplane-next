import os
from contextlib import closing
from functools import partial
from time import monotonic
from typing import cast

from docker.errors import DockerException
from odoo import api
from odoo.http import request

from launchplane.act import INVENTORY_SECONDS, Lanes, Stopped
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import Gate, RecordError
from launchplane.running import running_answer
from launchplane.secret_boundary import cleaned, cleaned_body

from .people import visible_products
from .status import select_products
from .store import RequestStore


class HostUnreadable(Exception):
    pass


def read_running(env: api.Environment) -> bytes:
    env["launchplane.product"].check_access("read")
    products = visible_products(env)
    if not request:
        return read_from_host(env, products)
    # noinspection PyUnnecessaryCast
    readings = cast(
        dict[tuple[api.Environment, frozenset[str] | None], bytes],
        request.httprequest.environ.setdefault("launchplane.readings", {}),  # pyright: ignore[reportUnknownMemberType]
    )
    key = (env, frozenset(products) if products is not None else None)
    if key not in readings:
        readings[key] = read_from_host(env, products)
    return readings[key]


def read_from_host(env: api.Environment, products: set[str] | None) -> bytes:
    deadline = monotonic() + INVENTORY_SECONDS
    select = partial(select_products, products=products) if products is not None else None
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
            lanes = Lanes(host, TraefikProxy(host), store.product, read_unfinished=store.unfinished, read_ended=store.ended_lately)
            status = lanes.read_status(select=select, deadline=deadline)
            if status.record_error:
                raise HostUnreadable("Launchplane cannot read the request record. Try again when its database is available.")
            body = running_answer(status, product_scoped=products is not None).model_dump_json().encode()
        except RecordError as error:
            raise HostUnreadable("Launchplane cannot check which products you can see.") from error
        except (ContainerHostError, ProxyError, Stopped) as error:
            message = cleaned(str(error), host.secrets_seen()) if select is None else "Could not read your products from the host."
            raise HostUnreadable(message) from error
        return cleaned_body(body, "application/json", host.secrets_seen())
