import json
import signal
import sys
from collections.abc import Iterator
from typing import cast

from docker import APIClient
from docker.errors import DockerException
from docker.tls import TLSConfig
from requests import RequestException


def pull() -> None:
    options = json.load(sys.stdin)
    signal.setitimer(signal.ITIMER_REAL, options["seconds"])
    tls = TLSConfig(client_cert=options["cert"], verify=options["verify"]) if options["cert"] else False
    with APIClient(base_url=options["address"], version=options["version"], tls=tls) as client:
        stream = client.pull(options["image"], stream=True, decode=True, auth_config=options["login"])  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        for event in cast(Iterator[dict[str, str]], stream):
            if error := event.get("error"):
                raise DockerException(error)


if __name__ == "__main__":
    try:
        pull()
    except (DockerException, RequestException, OSError, ValueError) as failure:
        sys.exit(str(failure))
