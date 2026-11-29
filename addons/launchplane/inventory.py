import json
import os
from contextlib import closing

from docker.errors import DockerException

from launchplane.act import EVERY_LANE, Lanes
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.judge import web_addresses_judged
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.running import host_inventory
from launchplane.secret_boundary import cleaned, cleaned_body


class HostUnreadable(Exception):
    pass


def read_running() -> bytes:
    if not os.environ.get("LAUNCHPLANE_CONTAINER_HOST"):
        raise HostUnreadable("Reading the scratch host failed because no host is configured.")
    try:
        host = ContainerHost.from_environment()
    except (DockerException, OSError) as error:
        raise HostUnreadable("Opening the scratch connection failed. Check the host address and client certificates.") from error
    with closing(host.client):
        try:
            host.read_secrets()
            reading = Lanes(host, TraefikProxy(host)).read(EVERY_LANE)
            facts = host_inventory(reading, web_addresses_judged(reading)).model_dump(mode="json")
            facts["lanes"] = [{"product": product, "lane": lane} for product, lane in reading.lanes()]
            body = json.dumps(facts).encode()
        except (ContainerHostError, ProxyError) as error:
            raise HostUnreadable(cleaned(str(error), host.secrets_seen())) from error
        return cleaned_body(body, "application/json", host.secrets_seen())
