import os
from contextlib import closing

from docker.errors import DockerException

from launchplane.act import Lanes, Stopped
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.proxy import ProxyError, TraefikProxy
from launchplane.running import running_answer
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
            status = Lanes(host, TraefikProxy(host)).read_status()
            body = running_answer(status).model_dump_json().encode()
        except (ContainerHostError, ProxyError, Stopped) as error:
            raise HostUnreadable(cleaned(str(error), host.secrets_seen())) from error
        return cleaned_body(body, "application/json", host.secrets_seen())
