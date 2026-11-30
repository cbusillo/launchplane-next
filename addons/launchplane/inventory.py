import json
import os
from contextlib import closing
from time import monotonic

from docker.errors import DockerException
from odoo import api

from launchplane.act import EVERY_LANE, INVENTORY_SECONDS, Lanes, Stopped
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.judge import web_addresses_judged
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.record import Gate, Kept, RecordError
from launchplane.running import host_inventory, running_answer
from launchplane.secret_boundary import cleaned, cleaned_body

from .store import RequestStore


class HostUnreadable(Exception):
    pass


def record_unavailable() -> list[Kept]:
    raise RecordError("Launchplane's record could not be reached while reading requests.")


def inventory_without_history(lanes: Lanes, deadline: float) -> bytes:
    reading = lanes.read(EVERY_LANE, deadline)
    facts = host_inventory(reading, web_addresses_judged(reading)).model_dump(mode="json")
    facts["lanes"] = [{"product": product, "lane": lane} for product, lane in reading.lanes()]
    facts["record_error"] = "Sign in as the administrator to read this bed's request history."
    return json.dumps(facts).encode()


def read_running(env: api.Environment | None) -> bytes:
    deadline = monotonic() + INVENTORY_SECONDS
    if not os.environ.get("LAUNCHPLANE_CONTAINER_HOST"):
        raise HostUnreadable("Reading the scratch host failed because no host is configured.")
    try:
        host = ContainerHost.from_environment()
    except (DockerException, OSError) as error:
        raise HostUnreadable("Opening the scratch connection failed. Check the host address and client certificates.") from error
    with closing(host.client):
        try:
            host.read_secrets()
            lanes = Lanes(host, TraefikProxy(host))
            if env is None:
                lanes.read_unfinished = record_unavailable
            elif not env.uid or not env.is_admin():
                return cleaned_body(inventory_without_history(lanes, deadline), "application/json", host.secrets_seen())
            else:
                store = RequestStore(env.registry, Gate(host))
                lanes.read_product = store.product
                lanes.read_unfinished = store.unfinished
                lanes.read_ended = store.ended_lately
            status = lanes.read_status(deadline=deadline)
            body = running_answer(status).model_dump_json().encode()
        except (ContainerHostError, ProxyError, Stopped) as error:
            raise HostUnreadable(cleaned(str(error), host.secrets_seen())) from error
        return cleaned_body(body, "application/json", host.secrets_seen())
