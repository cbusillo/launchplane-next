from collections.abc import Generator, Iterator
from contextlib import suppress
from threading import Event, Timer
from typing import Any, Final, cast, override

import docker
from docker import APIClient
from docker.errors import DockerException
from docker.tls import TLSConfig
from docker.types import CancellableStream
from docker.utils.socket import consume_socket_output
from requests import Response

ANSWER_TIMEOUT_SECONDS: Final = 5
# How long the host waits for what is run once. A command that must end sooner ends itself.
RUN_ONCE_DEADLINE_SECONDS: Final = 900


# docker-py takes its own limit away from an answer that comes in pieces, and never has one for what a command prints.
class LimitedAnswers(APIClient):
    command_seconds: float = RUN_ONCE_DEADLINE_SECONDS

    @override
    def wait(self, container: Any, timeout: int | None = None, condition: Any = None) -> Any:
        return super().wait(container, timeout or ANSWER_TIMEOUT_SECONDS, condition)

    def _disable_socket_timeout(self, socket: object) -> None:
        pass

    def _read_from_socket(self, response: Response, stream: bool, tty: bool = True, demux: bool = False) -> object:
        pieces = cast("Iterator[Any]", super()._read_from_socket(response, True, tty, demux))  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
        limited = self.until_the_limit(pieces, response)
        if stream:
            return limited
        return consume_socket_output(limited, demux=demux)

    def until_the_limit(self, pieces: Iterator[Any], response: Response) -> Generator[Any]:
        is_late = Event()

        def give_up() -> None:
            is_late.set()
            with suppress(OSError):
                CancellableStream(pieces, response).close()

        limit = Timer(self.command_seconds, give_up)
        limit.daemon = True
        limit.start()
        try:
            yield from pieces
        except OSError:
            if not is_late.is_set():
                raise
        finally:
            limit.cancel()
            response.close()
        if is_late.is_set():
            late = f"Docker did not finish the answer of a command within {self.command_seconds:g} s."
            raise DockerException(late)


def docker_client(address: str, version: str, tls: TLSConfig | bool = False) -> docker.DockerClient:
    client = docker.DockerClient(base_url=address, version=version, tls=tls, timeout=ANSWER_TIMEOUT_SECONDS)
    client.api = LimitedAnswers(base_url=address, version=version, tls=tls, timeout=ANSWER_TIMEOUT_SECONDS)
    return client


def answer_within(client: docker.DockerClient, seconds: int) -> None:
    client.api.timeout = seconds
    client.api.command_seconds = seconds  # pyright: ignore[reportAttributeAccessIssue]
