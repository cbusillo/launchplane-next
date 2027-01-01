"""Do nothing but start and stop containers on one server, or stop doing so. See docs/container-churn.md."""

import argparse
import signal
import subprocess
import sys
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import UTC, datetime
from math import inf
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
from typing import TextIO
from uuid import uuid4

import docker
from docker.errors import APIError, DockerException, NotFound
from docker.models.containers import Container
from docker.models.networks import Network
from docker.types import IPAMConfig, IPAMPool

MARK = "launchplane-container-churn"
MARKED: dict[str, str | list[str] | bool] = {"label": MARK}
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
        self.one_at_a_time = Lock()

    def write(self, line: str) -> None:
        with self.one_at_a_time:
            self.file.write(f"{datetime.now(UTC).astimezone().isoformat(sep=' ', timespec='milliseconds')} {line}\n")
            self.file.flush()


@contextmanager
def docker_address(server: str) -> Generator[str]:
    if server.startswith("unix://"):
        yield server
        return
    with TemporaryDirectory() as folder:
        near = Path(folder) / "docker.sock"
        settings = ("BatchMode=yes", "ExitOnForwardFailure=yes", "ConnectTimeout=10", "ServerAliveInterval=10")
        options = [part for setting in settings for part in ("-o", setting)]
        # The far `cat` ends with this process, however it ends, and takes the connection with it.
        command = ["ssh", *options, "-L", f"{near}:/var/run/docker.sock", server, "cat"]
        with subprocess.Popen(command, stdin=subprocess.PIPE, start_new_session=True) as tunnel:  # noqa: S603
            try:
                ends = monotonic() + ANSWER_SECONDS
                while not near.exists():
                    if tunnel.poll() is not None or monotonic() > ends:
                        sys.exit(f"Could not reach Docker on {server} over ssh. Nothing was started.")
                    sleep(0.1)
                yield f"unix://{near}"
            finally:
                tunnel.terminate()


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


def networks(client: docker.DockerClient) -> list[Network]:
    return client.networks.list(filters=MARKED)  # pyright: ignore[reportUnknownMemberType]


def remove_runs(client: docker.DockerClient, chosen: Callable[[str], bool]) -> None:
    def chosen_networks() -> list[Network]:
        return [network for network in networks(client) if chosen(network.attrs["Labels"][MARK])]

    def chosen_containers() -> list[Container]:
        marked = client.containers.list(all=True, filters=MARKED, ignore_removed=True)
        return [container for container in marked if chosen(container.labels[MARK])]

    # A run that is still going ends when it misses the network with its own name, so that one goes first.
    remove_all(
        lambda: [each for each in chosen_networks() if each.name == each.attrs["Labels"][MARK]], lambda network: network.remove()
    )
    remove_all(chosen_containers, lambda container: container.remove(force=True))
    remove_all(chosen_networks, lambda network: network.remove())


class Run:
    def __init__(self, client: docker.DockerClient, lines: Lines) -> None:
        self.client = client
        self.lines = lines
        self.name = f"{MARK}-{uuid4().hex[:8]}"
        self.labels = {MARK: self.name}
        self.finished = 0

    # Docker has few private networks to give, and real work on the server needs them. These addresses are reserved for benchmarks.
    def create_network(self, name: str, block: str) -> Network:
        addresses = IPAMConfig(pool_configs=[IPAMPool(subnet=f"{block}.0/29")])
        return self.client.networks.create(name, labels=self.labels, ipam=addresses)

    def may_go_on(self) -> bool:
        self.lines.write(f"look whether network {self.name} is still there")
        return any(network.name == self.name for network in networks(self.client))

    def start_and_stop_one(self, number: int) -> None:
        name = f"{self.name}-{number}"
        self.lines.write(f"create network {name}")
        network = self.create_network(name, f"198.18.{number % 256}")
        self.lines.write(f"create container {name}")
        container = self.client.containers.create(
            IMAGE, WRITE_AND_END, name=name, network=name, labels=self.labels, use_config_proxy=False
        )
        self.lines.write(f"start container {name}")
        container.start()
        self.lines.write(f"wait for the end of container {name}")
        if status := container.wait(timeout=ANSWER_SECONDS)["StatusCode"]:
            reason = f"Container {name} could not write its file and ended with {status}."
            raise DockerException(reason)
        self.lines.write(f"remove container {name}")
        container.remove()
        self.lines.write(f"remove network {name}")
        network.remove()
        self.lines.write(f"done with {name}")
        self.finished += 1

    def why_end(self, interrupted: Interrupted, ends: float) -> str | None:
        if interrupted.asked:
            return "interrupted"
        if monotonic() >= ends:
            return "the time is up"
        return None if self.may_go_on() else "asked to stop"

    def repeat(self, interrupted: Interrupted, ends: float, apart: float) -> str:
        running: set[Future[None]] = set()
        number = 0
        due = monotonic()
        with ThreadPoolExecutor(AT_ONCE) as pool:
            while (outcome := self.why_end(interrupted, ends)) is None:
                number += 1
                due = max(due + apart, monotonic())
                running.add(pool.submit(self.start_and_stop_one, number))
                running = finish(running, until_below=AT_ONCE)
                interrupted.wait_until(min(due, ends))
            finish(running, until_below=1)
        return outcome

    def repeat_until_stopped(self, interrupted: Interrupted, ends: float, apart: float) -> str:
        try:
            return self.repeat(interrupted, ends, apart)
        except DockerException as error:
            if self.may_go_on():
                raise
            return f"asked to stop in the middle of a step ({error})"

    def go(self, interrupted: Interrupted, minutes: float, apart: float) -> str:
        self.lines.write(f"start: a container every {apart:.2f} s for {minutes:g} minutes")
        began = monotonic()
        try:
            self.lines.write(f"create network {self.name}")
            self.create_network(self.name, f"198.19.{uuid4().int % 256}")
            self.lines.write("end and remove any earlier run")
            remove_runs(self.client, lambda name: name != self.name)
            outcome = self.repeat_until_stopped(interrupted, began + minutes * 60, apart)
            took = monotonic() - began
        finally:
            try:
                self.lines.write("remove everything this run made")
            finally:
                remove_runs(self.client, lambda name: name == self.name)
        summary = f"{outcome}: {self.finished} containers in {took:.0f} s, {self.finished * 60 / took:.0f} a minute, nothing is left"
        self.lines.write(summary)
        return summary


def finish(running: set[Future[None]], *, until_below: int) -> set[Future[None]]:
    while True:
        ended = {each for each in running if each.done()}
        for each in ended:
            each.result()
        running -= ended
        if len(running) < until_below:
            return running
        wait(running, return_when=FIRST_COMPLETED)


def above_zero(given: str) -> float:
    if not 0 < (number := float(given)) < inf:
        reason = "Give a number above zero."
        raise argparse.ArgumentTypeError(reason)
    return number


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    starting = commands.add_parser("start")
    stopping = commands.add_parser("stop")
    for each in (starting, stopping):
        each.add_argument("server", help="user@host for ssh, or unix:///path/to/docker.sock on this computer")
    starting.add_argument("lines", type=Path, help="file on this computer that gets one line before each step")
    starting.add_argument("--minutes", type=above_zero, default=10)
    starting.add_argument("--per-minute", type=above_zero, default=REFRESH_PER_MINUTE)
    asked = parser.parse_args()
    try:
        with docker_address(asked.server) as address:
            client = docker.DockerClient(base_url=address, timeout=ANSWER_SECONDS)
            if asked.command == "stop":
                remove_runs(client, lambda _name: True)
                print("Nothing is left.")  # noqa: T201
                return
            with asked.lines.open("a") as file:
                print(Run(client, Lines(file)).go(Interrupted(), asked.minutes, 60 / asked.per_minute))  # noqa: T201
    except (DockerException, OSError) as error:
        sys.exit(f"A step on {asked.server} failed: {error}\nIf anything is left there, stop removes it.")


if __name__ == "__main__":
    main()
