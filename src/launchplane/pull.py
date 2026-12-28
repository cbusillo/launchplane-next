import json
import signal
import sys
from collections.abc import Iterable
from http import HTTPStatus
from typing import Final

from docker import APIClient
from docker.errors import APIError, DockerException
from docker.tls import TLSConfig
from requests import RequestException

NOT_OFFERED: Final = 3
FINAL_ANSWERS: Final = (HTTPStatus.BAD_REQUEST, HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND)


# Docker answers 404 for an image its registry does not have. Its containerd store reports a registry's denial as 500.
def is_registry_refusal(failure: APIError) -> bool:
    return failure.status_code in FINAL_ANSWERS or "error from registry: denied" in str(failure)


def pull() -> None:
    options = json.load(sys.stdin)
    signal.setitimer(signal.ITIMER_REAL, options["seconds"])
    tls = TLSConfig(client_cert=options["cert"], verify=options["verify"]) if options["cert"] else False
    with APIClient(base_url=options["address"], version=options["version"], tls=tls) as client:
        check_pull(client.pull(options["image"], stream=True, decode=True, auth_config=options["login"]))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]


def check_pull(events: Iterable[dict[str, str]]) -> None:
    for event in events:
        if error := event.get("error"):
            raise DockerException(error)


if __name__ == "__main__":
    try:
        pull()
    except APIError as failure:
        sys.stderr.write(str(failure))
        sys.exit(NOT_OFFERED if is_registry_refusal(failure) else 1)
    except (DockerException, RequestException, OSError, ValueError) as failure:
        sys.exit(str(failure))
