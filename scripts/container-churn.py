"""Do nothing but start and stop containers on one server, or stop doing so. See docs/container-churn.md."""

import argparse
import signal
import subprocess
import sys
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import TextIO

import docker
import requests
from docker.errors import APIError, DockerException, NotFound
from docker.models.containers import Container
from docker.models.networks import Network
from docker.types import IPAMConfig, IPAMPool

MARK = "launchplane-container-churn"
RUN = f"{MARK}-run"
PULLED = f"{MARK}-pulled"
IMAGE = "busybox:1.37"
WRITE_AND_END = ["dd", "if=/dev/zero", "of=/written", "bs=1M", "count=1"]
REFRESH_PER_MINUTE = 53
ANSWER_SECONDS = 30
AT_ONCE = 8


class Interrupted:
    def __init__(self) -> None:
        self.asked = False
        for each in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(each, self.ask)

    def ask(self, *_: object) -> None:
        self.asked = True

    def wait_until(self, moment: float) -> None:
        while not self.asked and (left := moment - monotonic()) > 0:
            sleep(min(left, 0.2))


class Lines:
    def __init__(self, file: TextIO) -> None:
        self.file = file

    def write(self, line: str) -> None:
        stamped = f"{datetime.now(UTC).astimezone().isoformat(sep=' ', timespec='milliseconds')} {line}"
        for output in (self.file, sys.stdout):
            print(stamped, file=output, flush=True)


@contextmanager
def docker_address(server: str) -> Generator[str]:
    if server.startswith("unix://"):
        yield server
        return
    with TemporaryDirectory() as folder:
        near = Path(folder) / "docker.sock"
        options = ("-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-L", f"{near}:/var/run/docker.sock")
        # The far `cat` ends with this process, however it ends, and takes the connection with it.
        with subprocess.Popen(["ssh", *options, server, "cat"], stdin=subprocess.PIPE, start_new_session=True) as tunnel:  # noqa: S603, S607
            try:
                while not near.exists():
                    if tunnel.poll() is not None:
                        sys.exit(f"Could not reach Docker on {server} over ssh. Nothing was started.")
                    sleep(0.1)
                yield f"unix://{near}"
            finally:
                tunnel.terminate()


# Docker has few private networks to give, and real work on the server needs them. These addresses are reserved for benchmarks.
def create_network(client: docker.DockerClient, name: str, block: int) -> Network:
    addresses = IPAMConfig(pool_configs=[IPAMPool(subnet=f"198.18.{block}.0/29")])
    return client.networks.create(name, labels={MARK: ""}, ipam=addresses)


def marked_networks(client: docker.DockerClient) -> list[Network]:
    return client.networks.list(filters={"label": MARK})  # pyright: ignore[reportUnknownMemberType]


def may_go_on(client: docker.DockerClient, run: Network) -> bool:
    return any(network.id == run.id for network in marked_networks(client))


# A run that is still going removes its own things at the same moment, so Docker may refuse one and then no longer have it.
def remove_all[Made: (Container, Network)](find: Callable[[], Sequence[Made]], remove: Callable[[Made], None]) -> None:
    ends = monotonic() + ANSWER_SECONDS
    while made := find():
        for each in made:
            try:
                remove(each)
            except NotFound:
                continue
            except APIError:
                if monotonic() > ends:
                    raise
                sleep(0.2)


def remove_everything_made(client: docker.DockerClient) -> None:
    # A run that is still going ends when it misses this network.
    with suppress(NotFound):
        client.networks.get(RUN).remove()
    remove_all(
        lambda: client.containers.list(all=True, filters={"label": MARK}, ignore_removed=True),
        lambda container: container.remove(force=True),
    )
    if any(network.name == PULLED for network in marked_networks(client)):
        # Docker keeps an image that something else uses by now.
        with suppress(APIError):
            client.images.remove(IMAGE)
    remove_all(lambda: marked_networks(client), lambda network: network.remove())


def prepare(client: docker.DockerClient, lines: Lines) -> Network:
    lines.write("remove what an earlier run left")
    remove_everything_made(client)
    lines.write(f"look for {IMAGE}")
    if not client.images.list(name=IMAGE):
        lines.write(f"create network {PULLED}")
        create_network(client, PULLED, 1)
        lines.write(f"pull {IMAGE}")
        client.images.pull(IMAGE, auth_config={})
    lines.write(f"create network {RUN}")
    return create_network(client, RUN, 0)


def start_and_stop_one(client: docker.DockerClient, lines: Lines, number: int) -> None:
    name = f"{MARK}-{number}"
    lines.write(f"create network {name}")
    network = create_network(client, name, 2 + number % 254)
    lines.write(f"create container {name}")
    container = client.containers.create(IMAGE, WRITE_AND_END, name=name, network=name, labels={MARK: ""})
    lines.write(f"start container {name}")
    container.start()
    lines.write(f"wait for the end of container {name}")
    container.wait(timeout=ANSWER_SECONDS)
    lines.write(f"remove container {name}")
    container.remove()
    lines.write(f"remove network {name}")
    network.remove()


def finish(running: set[Future[None]], *, until_below: int) -> set[Future[None]]:
    while True:
        ended = {each for each in running if each.done()}
        for each in ended:
            each.result()
        running = running - ended
        if len(running) < until_below:
            return running
        wait(running, return_when=FIRST_COMPLETED)


def repeat(
    client: docker.DockerClient, lines: Lines, run: Network, interrupted: Interrupted, minutes: float, per_minute: float
) -> str:
    began = monotonic()
    ends = began + minutes * 60
    made = 0
    running: set[Future[None]] = set()
    reason = "the time is up"
    with ThreadPoolExecutor(AT_ONCE) as pool:
        while (due := began + made * 60 / per_minute) < ends and monotonic() < ends:
            interrupted.wait_until(due)
            running = finish(running, until_below=AT_ONCE)
            if interrupted.asked:
                reason = "interrupted"
                break
            if not may_go_on(client, run):
                reason = "asked to stop"
                break
            made += 1
            running.add(pool.submit(start_and_stop_one, client, lines, made))
        finish(running, until_below=1)
    return f"{reason}: {made} containers in {monotonic() - began:.0f} s, {made * 60 / (monotonic() - began):.0f} a minute"


def start(client: docker.DockerClient, lines: Lines, minutes: float, per_minute: float) -> None:
    interrupted = Interrupted()
    lines.write(f"start: {per_minute:g} containers a minute for {minutes:g} minutes")
    run = None
    try:
        run = prepare(client, lines)
        outcome = repeat(client, lines, run, interrupted, minutes, per_minute)
    except APIError as error:
        stopped = run is not None and not may_go_on(client, run)
        outcome = "asked to stop" if stopped else f"Docker refused a step: {error.explanation}"
    lines.write(f"remove everything this run made, {outcome}")
    remove_everything_made(client)
    lines.write("nothing is left")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    starting = commands.add_parser("start")
    stopping = commands.add_parser("stop")
    for each in (starting, stopping):
        each.add_argument("server", help="user@host for ssh, or unix:///path/to/docker.sock on this computer")
    starting.add_argument("lines", type=Path, help="file on this computer that gets one line before each step")
    starting.add_argument("--minutes", type=float, default=10)
    starting.add_argument("--per-minute", type=float, default=REFRESH_PER_MINUTE)
    asked = parser.parse_args()
    try:
        with docker_address(asked.server) as address:
            client = docker.DockerClient(base_url=address, timeout=ANSWER_SECONDS)
            if asked.command == "stop":
                remove_everything_made(client)
                return
            with asked.lines.open("a") as file:
                start(client, Lines(file), asked.minutes, asked.per_minute)
    except (DockerException, requests.RequestException) as error:
        sys.exit(f"{asked.server} did not finish the last step: {error}\nRun stop when it answers again.")


if __name__ == "__main__":
    main()
