import http.client
import json
import os
import shlex
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

LAUNCHPLANE_URL = os.environ.get("LAUNCHPLANE_URL", "")
SCRATCH_SHELL = shlex.split(os.environ.get("LAUNCHPLANE_SCRATCH_SHELL", "lp-scratch"))
SCRATCH_ADDRESS = os.environ.get("LAUNCHPLANE_SCRATCH_ADDRESS", "docker-lp-scratch.shiny")
SCRATCH_PORT = int(os.environ.get("LAUNCHPLANE_SCRATCH_PORT", "80"))
CONTROL_SHELL = shlex.split(os.environ.get("LAUNCHPLANE_CONTROL_SHELL", "lp-control"))
CONTROL = urlsplit(LAUNCHPLANE_URL)
CONTROL_ADDRESS, CONTROL_PORT = CONTROL.hostname or "", CONTROL.port or 80

PAUSE_THAT_KEEPS_CLIENT_PORTS_FREE = 0.02

needs_test_bed = pytest.mark.skipif(
    not LAUNCHPLANE_URL, reason="needs the test bed: set LAUNCHPLANE_URL, e.g. http://launchplane.shiny:8700"
)


def on_scratch(command: str, given: str | None = None) -> str:
    if engine := os.environ.get("LAUNCHPLANE_TEST_ENGINE"):
        command = shlex.join(["docker", "exec", "-i", "-e", "DOCKER_HOST=unix:///var/run/docker.sock", engine, "sh", "-ec", command])
    return subprocess.run([*SCRATCH_SHELL, command], input=given, capture_output=True, text=True, check=True).stdout  # noqa: S603


def on_control(command: str, given: str | None = None) -> str:
    return subprocess.run([*CONTROL_SHELL, command], input=given, capture_output=True, text=True, check=True).stdout  # noqa: S603


def on_scratch_with_bytes(command: str, given: bytes) -> str:
    return subprocess.run([*SCRATCH_SHELL, command], input=given, capture_output=True, check=True).stdout.decode()  # noqa: S603


def ask(
    path: str, body: dict[str, Any] | None = None, timeout: float = 60, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json"} | (headers or {})
    if bearer := os.environ.get("LAUNCHPLANE_TEST_BEARER"):
        headers["Authorization"] = f"Bearer {bearer}"
    request = urllib.request.Request(f"{LAUNCHPLANE_URL}{path}", data=data, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


# A call that changes a lane is kept as a request. The tests wait for it to end, and so read the answer it ended with.
def ask_and_wait(path: str, body: dict[str, Any], timeout: float = 120) -> tuple[int, dict[str, Any]]:
    if not os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        return ask(f"{path}?wait={timeout - 10:g}", body, timeout)
    key = {"Idempotency-Key": str(uuid4())}
    deadline = time.monotonic() + timeout
    status, admitted = ask(path, body, headers=key)
    while status == 503 and time.monotonic() < deadline:
        time.sleep(0.1)
        status, admitted = ask(path, body, headers=key)
    if status != 202:
        return status, admitted
    result = request_ended(admitted["id"], seconds=timeout)
    if result["stands"] == "done":
        return 200, result["answer"]
    return (422, result["answer"]) if result["answer"] is not None else (503, {"error": result["error"]})


def remove_product_copies(product: str) -> None:
    on_scratch(f"docker rm --force $(docker ps --all --quiet --filter label=launchplane.product={product}) 2>/dev/null || true")


def move_lane(product: str, lane: str, build: str) -> tuple[int, dict[str, Any]]:
    return ask_and_wait(f"/lanes/{product}/{lane}/move", {"build": build})


def retire(product: str, lane: str, delete_data_set: str | None = None) -> tuple[int, dict[str, Any]]:
    return ask_and_wait(f"/lanes/{product}/{lane}/retire", {"delete_data_set": delete_data_set})


def wait_for(condition: Callable[[], bool], seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"waited {seconds} s for {condition.__name__}"
        time.sleep(0.1)


def odoo_directory() -> str:
    return os.environ.get("LAUNCHPLANE_ODOO_DEPLOY", "/opt/launchplane-odoo/deploy/odoo")


def odoo_compose() -> str:
    return f"cd {shlex.quote(odoo_directory())} && docker compose"


def describe_bed_product(product: str, description: dict[str, Any]) -> None:
    if not os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        file = shlex.quote(f"/var/lib/launchplane/products/{product}.json")
        on_control(
            f"install -d -o launchplane /var/lib/launchplane/products && cat > {file} && chmod 644 {file}",
            given=json.dumps(description),
        )
        return
    code = f"""product = env["launchplane.product"].search([("name", "=", {product!r})], limit=1)
if not product:
    admin = env.ref("base.user_admin")
    env["launchplane.product"].create({{"name": {product!r}, "description": {description!r}, "client_id": admin.partner_id.id, "responsible_id": admin.id}})
elif (product.description or {{}}) != {description!r}:
    product.description = {description!r}
env.cr.commit()
"""
    shell = "export PGPASSWORD=$(cat /run/secrets/odoo_password); exec odoo shell -c /etc/odoo.conf --log-level=error"
    on_control(f"{odoo_compose()} exec -T odoo sh -ec {shlex.quote(shell)}", given=code)


def register_bed_website(product: str) -> None:
    if os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        describe_bed_product(product, {})


TEST_WEBSITE = os.getenv("LAUNCHPLANE_TEST_WEBSITE", "executor-proof")


def launchplane_answers() -> bool:
    if os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        try:
            expected = 200 if os.getenv("LAUNCHPLANE_TEST_BEARER") else 401
            return ask("/requests", timeout=2)[0] == expected
        except OSError:
            return False
    try:
        with urllib.request.urlopen(f"{LAUNCHPLANE_URL}/", timeout=2) as page:  # noqa: S310 the configured test bed
            return page.status == 200
    except OSError, ValueError:
        return False


def odoo_pid(service: Literal["odoo", "worker"]) -> int:
    name = os.getenv("LAUNCHPLANE_CONTROL_CONTAINER" if service == "odoo" else "LAUNCHPLANE_WORKER_CONTAINER")
    if name:
        return int(on_control(f'docker inspect --format "{{{{.State.Pid}}}}" {shlex.quote(name)}').strip())
    candidates = f"{odoo_compose()} ps -aq {service}"
    if web := os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        project = shlex.quote('{{index .Config.Labels "com.docker.compose.project"}}')
        candidates = (
            f"project=$(docker inspect --format {project} {shlex.quote(web)}) && "
            f'docker ps -aq --filter "label=com.docker.compose.project=$project" --filter label=com.docker.compose.service={service}'
        )
    service_pid = '{{if eq (index .Config.Labels "com.docker.compose.oneoff") "False"}}{{.State.Pid}}{{end}}'
    [pid] = on_control(f"{candidates} | xargs -r docker inspect --format {shlex.quote(service_pid)}").split()
    return int(pid)


def crash_odoo_service(service: Literal["odoo", "worker"]) -> None:
    peer = "worker" if service == "odoo" else "odoo"
    before, survivor = odoo_pid(service), odoo_pid(peer)
    assert min(before, survivor) > 1
    on_control(f"kill -KILL {before:d}")
    wait_for(lambda: odoo_pid(service) not in (0, before), seconds=30)
    assert odoo_pid(peer) == survivor
    if service == "odoo":
        wait_for(launchplane_answers, seconds=60)


# What docs/requests.md gives to put back a Launchplane systemd has stopped restarting. It forgets the starts counted so far.
START_AGAIN = "systemctl reset-failed launchplane && systemctl start launchplane"
FORGET_STARTS = "systemctl reset-failed launchplane"


# The starts before it are forgotten first, so no test is refused a restart for the kills of the tests before it.
def kill_launchplane() -> None:
    if os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        crash_odoo_service("worker")
        return
    on_control(f"{FORGET_STARTS}; systemctl kill --signal=KILL launchplane")
    wait_for(launchplane_answers, seconds=30)


# noinspection SqlResolve
END_THE_REQUEST = """
update attempt set ended_at = now(), ended = 'interrupted' where ended is null and request = :request;
update request set stands = 'failed', ended_at = now(), error = 'Ended by a test, as a request that failed halfway.'
where stands in ('waiting', 'working') and id = :request;
"""


# After a kill Launchplane takes its request up again by itself. A test of what a request that failed halfway leaves behind
# ends that one request in the record while Launchplane is down, so the lane stays as the kill left it.
def kill_launchplane_and_end(request: int) -> None:
    on_control(
        "systemctl kill --signal=KILL launchplane; systemctl stop launchplane; "
        f"runuser -u postgres -- psql --quiet --set ON_ERROR_STOP=1 --set request={request:d} --dbname launchplane; ended=$?; "
        f"{START_AGAIN}; exit $ended",
        given=END_THE_REQUEST,
    )
    wait_for(launchplane_answers, seconds=30)


def unfinished_requests() -> list[dict[str, Any]]:
    status, body = ask("/requests")
    assert status == 200, body
    return body["unfinished"]


def kill_launchplane_and_end_the_request_working_on(product: str, lane: str) -> None:
    [working] = [each["id"] for each in unfinished_requests() if (each["product"], each["lane"]) == (product, lane)]
    kill_launchplane_and_end(working)


def request_ended(request: int, *, seconds: float = 120) -> dict[str, Any]:
    result: dict[str, Any] = {}

    def has_ended() -> bool:
        nonlocal result
        status, result = ask(f"/requests/{request}")
        if status == 503:
            return False
        assert status == 200, result
        return result["stands"] in ("done", "failed", "cancelled", "replaced")

    wait_for(has_ended, seconds=seconds)
    return result


def kill_once(call: Callable[[], object], seen: Callable[[], bool], kill: Callable[[], None] = kill_launchplane) -> None:
    cut_short: list[OSError] = []

    def call_until_the_kill() -> None:
        try:
            call()
        except OSError as error:
            cut_short.append(error)

    def point_is_seen() -> bool:
        if seen():
            return True
        assert caller.is_alive(), f"the call ended before its point was seen: {cut_short or 'it was answered'}"
        return False

    caller = threading.Thread(target=call_until_the_kill)
    caller.start()
    wait_for(point_is_seen, seconds=90)
    kill()
    caller.join()


class UnexpectedAnswer(Exception):
    pass


def read_running() -> dict[str, Any]:
    status, body = ask("/running")
    assert status == 200, body
    return body


@cache
def visitor_address() -> tuple[str, int]:
    visitor = os.getenv("LAUNCHPLANE_VISITOR_URL")
    if visitor:
        url = urlsplit(visitor)
        return socket.gethostbyname(url.hostname or SCRATCH_ADDRESS), url.port or 80
    if visitor := os.getenv("LAUNCHPLANE_VISITOR_URL"):
        url = urlsplit(visitor)
        return url.hostname or SCRATCH_ADDRESS, url.port or 80
    return socket.gethostbyname(SCRATCH_ADDRESS), SCRATCH_PORT


def scratch_connection(timeout: float = 5) -> http.client.HTTPConnection:
    return http.client.HTTPConnection(*visitor_address(), timeout=timeout)


# The Server header of a whole answer of success to one visit of the web address.
def server_answering(web_address: str) -> str:
    connection = scratch_connection()
    try:
        connection.request("GET", "/", headers={"Host": web_address})
        response = connection.getresponse()
        response.read()
        if response.status != 200:
            raise UnexpectedAnswer(f"status {response.status}")
        return response.getheader("Server", "")
    finally:
        connection.close()


@dataclass
class RequestLoop:
    request_once: Callable[[], str]
    answers: list[str] = field(default_factory=list[str])
    failures: list[str] = field(default_factory=list[str])
    running: bool = True

    def run(self) -> None:
        while self.running:
            try:
                self.answers.append(self.request_once())
            # Every answer that is not whole counts: one cut off mid-body is no OSError.
            except (OSError, http.client.HTTPException, UnexpectedAnswer) as error:
                self.failures.append(f"{datetime.now(UTC):%H:%M:%S.%f} {error!r}")
            time.sleep(PAUSE_THAT_KEEPS_CLIENT_PORTS_FREE)

    def answers_in_order(self) -> list[str]:
        return [answer for index, answer in enumerate(self.answers) if index == 0 or self.answers[index - 1] != answer]


@contextmanager
def request_loop(request_once: Callable[[], str]) -> Generator[RequestLoop]:
    loop = RequestLoop(request_once)
    thread = threading.Thread(target=loop.run)
    thread.start()
    time.sleep(1)
    try:
        yield loop
    finally:
        time.sleep(1)
        loop.running = False
        thread.join()


HOLDS_PORT = 8701


def holds_url_beside(launchplane_url: str) -> str:
    control = urlsplit(launchplane_url)
    return f"{control.scheme}://{control.hostname}:{HOLDS_PORT}"


HOLDS_URL = os.environ.get("LAUNCHPLANE_HOLDS_URL", holds_url_beside(LAUNCHPLANE_URL))
HELD_UNIT = "/opt/launchplane/tests/launchplane-held.service"


def odoo_holds(method: str, requested: str) -> dict[str, list[str]]:
    from launchplane.proxy import PROXY_NAME, ROUTES_FOLDER

    folder = shlex.quote(f"{odoo_directory()}/holds/lifecycle")
    point = urlsplit(requested)
    name = point.path
    assert not name or all(part.isidentifier() for part in name.replace("-", ".").split("."))
    marker = f"{folder}/{shlex.quote(name)}"
    delivery = ROUTES_FOLDER / "lifecycle-held.toml"
    if method == "PUT":
        match = parse_qs(point.query).get("only", [""])[0]
        on_control(f"cat > {marker}", given=match)
        if name == "proxy-delivery":
            on_scratch(f"""docker exec {PROXY_NAME} sh -c "printf '[' > {delivery}" """)
    if method == "DELETE":
        if name in ("", "proxy-delivery") and on_control(f"test ! -f {folder}/proxy-delivery || echo held"):
            on_scratch(f"docker exec {PROXY_NAME} rm -f {delivery}")
        on_control(f"rm -f {marker}" if name else f"rm -f {folder}/*")
    state = on_control(
        f'for path in {folder}/*; do test -f "$path" || continue; '
        'if flock -n -x "$path" true; then echo held; else echo stopped; fi; basename "$path"; done'
    ).splitlines()
    pairs = list(zip(state[::2], state[1::2], strict=True))
    return {"held": [name for _, name in pairs], "stopped_at": [name for status, name in pairs if status == "stopped"]}


# The holds of tests/held_launchplane.py, which runs Launchplane on the control container with its calls able to be held.
def holds(method: str = "GET", point: str = "") -> dict[str, list[str]]:
    if os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        return odoo_holds(method, point)
    request = urllib.request.Request(f"{HOLDS_URL}/holds{'/' if point else ''}{point}", method=method)  # noqa: S310
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return json.loads(response.read())


def hold(point: str) -> None:
    holds("PUT", point)


def let_go(point: str = "") -> None:
    holds("DELETE", point)


def wait_until_stopped_at(point: str, seconds: float = 60) -> None:
    def launchplane_is_stopped_at_the_hold() -> bool:
        return point.split("?")[0] in holds()["stopped_at"]

    wait_for(launchplane_is_stopped_at_the_hold, seconds)


def holds_answer() -> bool:
    try:
        return bool(holds()) and launchplane_answers()
    except OSError:
        return False


# As `kill -9`: no handler runs, and systemd starts Launchplane again.
def kill_held_launchplane() -> None:
    if os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        crash_odoo_service("worker")
        return
    with suppress(OSError):
        urllib.request.urlopen(urllib.request.Request(f"{HOLDS_URL}/kill", method="POST"), timeout=10)  # noqa: S310
    wait_for(holds_answer, seconds=30)


def plain_launchplane_answers() -> bool:
    try:
        holds()
    except OSError:
        return launchplane_answers()
    return False


# The one port serves either, so each is stopped before the other is started, and the bed is handed back only once the
# plain service answers and the held one is gone.
@contextmanager
def launchplane_held() -> Generator[None]:
    if os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        if not os.getenv("LAUNCHPLANE_EXECUTOR_PROOF"):
            pytest.skip("needs the Odoo executor interruption probe")
        on_control(f"{odoo_compose()} exec -T worker mkdir -p /run/launchplane-proof/lifecycle")
        try:
            let_go()
            yield
        finally:
            let_go()
        return
    on_control(
        f"install -m 644 {HELD_UNIT} /etc/systemd/system/ && systemctl daemon-reload && "
        "systemctl stop launchplane && systemctl start launchplane-held"
    )
    wait_for(holds_answer, seconds=30)
    let_go()
    try:
        yield
    finally:
        let_go()
        on_control(f"systemctl stop launchplane-held && {START_AGAIN}")
        wait_for(plain_launchplane_answers, seconds=30)
