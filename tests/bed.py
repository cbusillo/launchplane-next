import errno
import http.client
import json
import logging
import os
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from typing import Any, Concatenate, Literal, TypeGuard
from urllib.parse import parse_qs, urlsplit, urlunsplit
from uuid import uuid4

import pytest

from launchplane.judge import Shown, Standing
from launchplane.proxy import PRODUCT_HTTPS_PORT
from launchplane.record import ENDED, Stands
from launchplane.secret_boundary import cleaned
from tests.backup_fixture import Bed
from tests.watch import control_data_command

_logger = logging.getLogger(__name__)

LAUNCHPLANE_URL = os.environ.get("LAUNCHPLANE_URL", "")
SCRATCH_SHELL = shlex.split(os.environ.get("LAUNCHPLANE_SCRATCH_SHELL", "lp-scratch"))
SCRATCH_ADDRESS = os.environ.get("LAUNCHPLANE_SCRATCH_ADDRESS", "docker-lp-scratch.shiny")
SCRATCH_PORT = int(os.environ.get("LAUNCHPLANE_SCRATCH_PORT", str(PRODUCT_HTTPS_PORT)))
CONTROL_SHELL = shlex.split(os.environ.get("LAUNCHPLANE_CONTROL_SHELL", "lp-control"))
CONTROL = urlsplit(LAUNCHPLANE_URL)
CONTROL_ADDRESS, CONTROL_PORT = CONTROL.hostname or "", CONTROL.port or 80

PAUSE_THAT_KEEPS_CLIENT_PORTS_FREE = 0.02
SCRATCH_DOCKER_PORT = int(os.getenv("LAUNCHPLANE_TEST_DOCKER_PORT", "2396"))
REQUEST_WAIT_SECONDS = 240
REQUEST_LIMIT_SECONDS = 900
ADMISSION_WAIT_SECONDS = 120

needs_test_bed = pytest.mark.skipif(
    not LAUNCHPLANE_URL, reason="needs the test bed: set LAUNCHPLANE_URL, e.g. http://launchplane.shiny:8701"
)


def optional_bed_fixture(missing: bool, *, reason: str) -> pytest.MarkDecorator:
    return pytest.mark.skipif.with_args(missing, reason=reason, optional_bed_fixture=True)


def on_scratch(command: str, given: str | None = None) -> str:
    if engine := os.environ.get("LAUNCHPLANE_TEST_ENGINE"):
        command = shlex.join(["docker", "exec", "-i", "-e", "DOCKER_HOST=unix:///var/run/docker.sock", engine, "sh", "-ec", command])
    return subprocess.run([*SCRATCH_SHELL, command], input=given, capture_output=True, text=True, check=True).stdout  # noqa: S603


def on_control(command: str, given: str | None = None, *, timeout: float | None = None) -> str:
    try:
        return subprocess.run(  # noqa: S603
            [*CONTROL_SHELL, command], input=given, capture_output=True, text=True, check=True, timeout=timeout
        ).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        if stderr := error.stderr:
            diagnostic = stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr
            secrets = (os.getenv("LAUNCHPLANE_TEST_BEARER", ""), os.getenv("LAUNCHPLANE_REGISTRY_PASSWORD", ""))
            error.add_note(cleaned(diagnostic.rstrip(), secrets))
        raise


def on_scratch_with_bytes(command: str, given: bytes) -> str:
    result = subprocess.run([*SCRATCH_SHELL, command], input=given, capture_output=True, check=False)  # noqa: S603
    if result.returncode:
        sys.stderr.write(result.stderr.decode(errors="replace"))
        result.check_returncode()
    return result.stdout.decode()


@cache
def verified_addresses(bed: Bed) -> dict[str, str]:
    return bed.verify()


def bed_addresses() -> dict[str, str]:
    if (urlsplit(os.getenv("LAUNCHPLANE_URL", "")).hostname or "").startswith("lp-tb"):
        return verified_addresses(Bed.from_env(dict(os.environ)))
    return {}


def bed_lookup[**P, T](
    lookup: Callable[Concatenate[str | bytes | None, P], T], address_of: Callable[[str], str | None]
) -> Callable[Concatenate[str | bytes | None, P], T]:
    def resolve(host: str | bytes | None, *args: P.args, **kwargs: P.kwargs) -> T:
        address = (address_of(host.lower().removesuffix(".")) or host) if isinstance(host, str) else host
        return lookup(address, *args, **kwargs)

    return resolve


def configured_bed_address(host: str) -> str | None:
    control = urlsplit(os.getenv("LAUNCHPLANE_URL", "")).hostname or ""
    if not control.startswith("lp-tb") or host not in {control, os.getenv("LAUNCHPLANE_SCRATCH_ADDRESS")}:
        return None
    return bed_addresses()[host]


@contextmanager
def resolve_bed_clients(addresses: Mapping[str, str] | None = None) -> Generator[None]:
    if addresses is not None and not addresses:
        yield
        return

    address_of = configured_bed_address if addresses is None else addresses.get
    address_for_name = socket.gethostbyname

    def gethostbyname(host: str) -> str:
        return address_of(host.lower().removesuffix(".")) or address_for_name(host)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "getaddrinfo", bed_lookup(socket.getaddrinfo, address_of))
        patch.setattr(socket, "gethostbyname", gethostbyname)
        yield


class BedResponseError(ValueError):
    pass


def response_details(request: urllib.request.Request, response: http.client.HTTPResponse | urllib.error.HTTPError) -> str:
    path = urlsplit(request.full_url).path or "/"
    media = response.headers.get_content_type() if response.headers and response.headers.get("Content-Type") else "missing"
    return f"{request.get_method()} {path!r} returned HTTP {response.status} (media type {media!r})"


def is_json_object(value: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


def read_bed_json(
    request: urllib.request.Request, response: http.client.HTTPResponse | urllib.error.HTTPError
) -> tuple[str, dict[str, Any]]:
    detail = response_details(request, response)
    try:
        payload = response.read()
    except http.client.HTTPException as error:
        error.add_note(detail)
        raise
    try:
        answer = json.loads(payload)
    except json.JSONDecodeError:
        raise BedResponseError(f"{detail}: could not read a JSON response.") from None
    except UnicodeDecodeError:
        raise ValueError(f"{detail}: could not decode JSON text.") from None
    if not is_json_object(answer):
        raise UnexpectedAnswer(f"{detail}: expected a JSON object.")
    return detail, answer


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
            detail, answer = read_bed_json(request, response)
            if response.status == 202:
                assert "id" in answer and response.headers.get("Location") == f"/requests/{answer['id']}", detail
            return response.status, answer
    except urllib.error.HTTPError as error:
        with error:
            try:
                _, answer = read_bed_json(request, error)
            except OSError as interrupted:
                error.add_note(f"Connection lost reading the HTTP error body: {interrupted}")
                raise error from interrupted
            return error.code, answer


def ask_for_admission(
    path: str, body: dict[str, Any], *, timeout: float, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    key = {"Idempotency-Key": str(uuid4())} | (headers or {})
    deadline = time.monotonic() + timeout
    remaining = timeout
    while True:
        status, admitted = ask(path, body, timeout=min(60, remaining), headers=key)
        remaining = deadline - time.monotonic()
        if status != 503 or remaining <= 0:
            return status, admitted
        time.sleep(min(0.1, remaining))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return status, admitted


# A call that changes a lane is kept as a request. The tests wait for it to end, and so read the answer it ended with.
def ask_and_wait(
    path: str, body: dict[str, Any], timeout: float | None = None, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    status, admitted = ask_for_admission(path, body, timeout=ADMISSION_WAIT_SECONDS if timeout is None else timeout, headers=headers)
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


class CheckpointTimeout(AssertionError):
    pass


def request_timeline(number: int | None) -> str:
    status, body = ask(f"/requests/{number}" if number is not None else "/requests", timeout=5)
    if status != 200:
        return f"Request history returned HTTP {status}."
    if number is None:
        pending: list[dict[str, Any]] = body.get("unfinished", [])
        if len(pending) == 1:
            return request_timeline(int(pending[0]["id"]))
        states = [(row["id"], row["stands"]) for row in pending]
        return f"Unfinished requests: {states}"
    return event_timeline(body)


def event_timeline(body: dict[str, Any]) -> str:
    answer: dict[str, Any] = body.get("answer") or {}
    lines = [
        f"Request {body['id']} is {body['stands']}, asked at {body.get('asked_at')}, "
        f"ended at {body.get('ended_at')}, outcome {answer.get('outcome')}.",
        f"Wait: {body.get('wait_reason')}. Error: {body.get('error')}.",
        f"Attempts: {json.dumps(body.get('attempts', []))}",
    ]
    asked = datetime.fromisoformat(body["asked_at"])
    events: list[dict[str, Any]] = body.get("events", [])
    for event in events:
        at = datetime.fromisoformat(event["at"])
        outcome: dict[str, Any] = event.get("outcome") or {}
        reply = outcome.get("at")
        answered = f"; reply +{(datetime.fromisoformat(reply) - asked).total_seconds():.2f}s" if reply else ""
        error = f"; {event['error']}" if event.get("error") else ""
        lines.append(f"+{(at - asked).total_seconds():.2f}s attempt {event['attempt']}: {event['did']}{answered}{error}")
    return "\n".join(lines)


def checkpoint_failure(error: AssertionError, number: int | None, since: datetime) -> None:
    try:
        error.add_note(request_timeline(number))
    except CHECKPOINT_READ_ERRORS as unavailable:
        error.add_note(f"Could not read the request timeline: {type(unavailable).__name__}")
    logs = ""
    try:
        worker = shlex.quote(executor_container(timeout=5))
        stamp = shlex.quote(since.isoformat())
        logs = on_control(f"timeout 8 docker logs --timestamps --since {stamp} --tail 160 {worker} 2>&1", timeout=10)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as unavailable:
        partial = unavailable.stdout or ""
        logs = partial.decode(errors="replace") if isinstance(partial, bytes) else partial
        error.add_note(f"Partial worker log: {type(unavailable).__name__}")
    except (OSError, ValueError) as unavailable:
        error.add_note(f"Could not read the worker log: {type(unavailable).__name__}")
    if logs:
        if bearer := os.getenv("LAUNCHPLANE_TEST_BEARER"):
            logs = logs.replace(bearer, "[test bearer removed]")
        error.add_note(f"Worker log since {since.isoformat()}:\n{logs}")


def wait_for_checkpoint(point: str, reached: Callable[[], bool], seconds: float, *, request: int | None = None) -> None:
    since = datetime.now(UTC)
    start = time.monotonic()
    try:
        wait_for(reached, seconds)
    except AssertionError as timeout:
        error = CheckpointTimeout(f"{point} not reached after {time.monotonic() - start:.2f}s (limit {seconds}s).")
        checkpoint_failure(error, request, since)
        raise error from timeout
    print(f"Checkpoint {point} reached after {time.monotonic() - start:.2f}s.")  # noqa: T201


def odoo_directory() -> str:
    return os.environ.get("LAUNCHPLANE_ODOO_DEPLOY", "/opt/launchplane-odoo/deploy/odoo")


def odoo_compose(*, image: str = "") -> str:
    selected = f"LAUNCHPLANE_ODOO_IMAGE={shlex.quote(image)} " if image else ""
    return f"cd {shlex.quote(odoo_directory())} && {selected}docker compose"


def odoo_exec(service: Literal["odoo", "worker"], *args: str, given: str | None = None) -> str:
    variable = "LAUNCHPLANE_CONTROL_CONTAINER" if service == "odoo" else "LAUNCHPLANE_WORKER_CONTAINER"
    if name := os.getenv(variable):
        return on_control(shlex.join(["docker", "exec", "-i", name, *args]), given=given)
    return on_control(f"{odoo_compose()} exec -T {service} {shlex.join(args)}", given=given)


def odoo_shell(source: str, *, executor: bool = False) -> str:
    shell = "export PGPASSWORD=$(cat /run/secrets/odoo_password); exec odoo shell -c /etc/odoo.conf --no-http --log-level=error"
    role = os.getenv("LAUNCHPLANE_WORKER_CONTAINER" if executor else "LAUNCHPLANE_CONTROL_CONTAINER")
    command = ("docker", "exec", "-i", role) if role else ("docker", "compose", "exec", "-T", "worker" if executor else "odoo")
    return on_control(control_data_command(odoo_directory(), *command, "sh", "-ec", shell), given=source)


def describe_bed_product(product: str, description: dict[str, Any]) -> None:
    code = f"""product = env["launchplane.product"].search([("name", "=", {product!r})], limit=1)
if not product:
    admin = env.ref("base.user_admin")
    env["launchplane.product"].create({{"name": {product!r}, "description": {description!r},
                                     "client_id": admin.partner_id.id, "responsible_id": admin.id}})
elif (product.description or {{}}) != {description!r}:
    product.description = {description!r}
env.cr.commit()
"""
    odoo_shell(code)


def register_bed_website(product: str) -> None:
    describe_bed_product(product, {})


TEST_WEBSITE = os.getenv("LAUNCHPLANE_TEST_WEBSITE", "executor-proof")


def launchplane_answers() -> bool:
    try:
        expected = 200 if os.getenv("LAUNCHPLANE_TEST_BEARER") else 401
        return ask("/requests", timeout=2)[0] == expected
    except OSError, BedResponseError:
        return False


def odoo_pid(service: Literal["odoo", "worker", "reader"]) -> int:
    names = {"odoo": "LAUNCHPLANE_CONTROL_CONTAINER", "worker": "LAUNCHPLANE_WORKER_CONTAINER"}
    name = os.getenv(names[service]) if service in names else None
    if name:
        return int(on_control(f'docker inspect --format "{{{{.State.Pid}}}}" {shlex.quote(name)}').strip())
    candidates = f"{odoo_compose()} ps -aq {service}"
    if service in ("worker", "reader") and (web := os.getenv("LAUNCHPLANE_CONTROL_CONTAINER")):
        project = shlex.quote('{{index .Config.Labels "com.docker.compose.project"}}')
        candidates = (
            f"project=$(docker inspect --format {project} {shlex.quote(web)}) && "
            f'docker ps -aq --filter "label=com.docker.compose.project=$project" --filter label=com.docker.compose.service={service}'
        )
    service_pid = '{{if eq (index .Config.Labels "com.docker.compose.oneoff") "False"}}{{.State.Pid}}{{end}}'
    [pid] = on_control(f"{candidates} | xargs -r docker inspect --format {shlex.quote(service_pid)}").split()
    return int(pid)


worker_was_crashed: bool = False


def executor_container(*, timeout: float | None = None) -> str:
    return os.getenv("LAUNCHPLANE_WORKER_CONTAINER") or on_control(f"{odoo_compose()} ps -aq worker", timeout=timeout).strip()


@contextmanager
def stopped_executor(*, grace: int = 10) -> Generator[str]:
    name = shlex.quote(executor_container())
    on_control(f"docker stop -t {grace:d} {name}")
    try:
        yield name
    finally:
        on_control(f"docker start {name}")


def clear_executor_restarts() -> None:
    with stopped_executor() as worker:
        template = '{{range .Mounts}}{{if eq .Destination "/volumes/data"}}{{.Source}}{{end}}{{end}}'
        directory = on_control(f"docker inspect -f {shlex.quote(template)} {worker}").strip()
        assert directory.startswith("/")
        witness = shlex.quote(f"{directory}/launchplane-executor-compose.json")
        on_control(f"unlink {witness} 2>/dev/null || test ! -e {witness}")
    wait_for(lambda: odoo_pid("worker") > 1, seconds=30)


# noinspection PyUnreachableCode
def reset_worker_restart_budget() -> None:
    global worker_was_crashed
    if not worker_was_crashed:
        return
    worker_was_crashed = False
    clear_executor_restarts()


def crash_odoo_service(service: Literal["odoo", "worker"]) -> None:
    global worker_was_crashed
    peer = "worker" if service == "odoo" else "odoo"
    before, survivor = odoo_pid(service), odoo_pid(peer)
    assert min(before, survivor) > 1
    on_control(f"kill -KILL {before:d}")
    wait_for(lambda: odoo_pid(service) not in (0, before), seconds=30)
    assert odoo_pid(peer) == survivor
    if service == "worker":
        worker_was_crashed = True
    else:
        wait_for(launchplane_answers, seconds=60)


def kill_launchplane() -> None:
    crash_odoo_service("worker")


def unfinished_requests() -> list[dict[str, Any]]:
    status, body = ask("/requests")
    assert status == 200, body
    return body["unfinished"]


def lost_progress_connection(error: OSError) -> bool:
    if isinstance(error, urllib.error.HTTPError):
        return False
    reason: object = error.reason if isinstance(error, urllib.error.URLError) else error
    return (
        isinstance(reason, (ConnectionError, TimeoutError))
        or (isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_AGAIN)
        or (
            isinstance(reason, OSError)
            and reason.errno in (errno.ENETDOWN, errno.ENETRESET, errno.ENETUNREACH, errno.EHOSTDOWN, errno.EHOSTUNREACH)
        )
    )


def request_progress(result: dict[str, Any]) -> int:
    events: list[dict[str, Any]] = result.get("events", [])
    replies = (event["outcome"] for event in events if event.get("outcome"))
    answered = sum(1 for reply in replies for stamp in ("at", "read_back_at") if reply.get(stamp))
    return len(result.get("attempts", [])) + len(events) + answered


def request_ended(request: int, *, seconds: float | None = None, with_answer: bool = False) -> dict[str, Any]:
    started = time.monotonic()
    limit = started + (REQUEST_LIMIT_SECONDS if seconds is None else min(seconds, REQUEST_LIMIT_SECONDS))
    deadline = min(limit, started + REQUEST_WAIT_SECONDS)
    progress = 0
    disconnected: OSError | None = None
    result: dict[str, Any] = {}
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            status, result = ask(f"/requests/{request}", timeout=min(60, remaining))
        except OSError as error:
            if not lost_progress_connection(error):
                raise
            disconnected = error
        else:
            assert status == 200, (status, result)
            stands = Stands(result["stands"])
            disconnected = None
            if stands in ENDED:
                if stands is not Stands.DONE or not with_answer or isinstance(result["answer"], dict):
                    return result
                assert result["answer"] is None, result
            if deadline < limit and (current := request_progress(result)) > progress:
                progress = current
                deadline = min(limit, time.monotonic() + REQUEST_WAIT_SECONDS)
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    reason = "total time limit" if deadline == limit else f"no progress for {REQUEST_WAIT_SECONDS} s"
    message = f"Waited {deadline - started:g} s for request {request} to end ({reason})."
    if result:
        events = result.get("events", [])
        step = events[-1]["did"] if events else "none recorded"
        message += f" Last standing: {result['stands']}. Last step: {step}.\n{event_timeline(result)}"
    if disconnected is not None:
        disconnected.add_note(message)
        raise disconnected
    raise AssertionError(message)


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


CHECKPOINT_READ_ERRORS = (OSError, ValueError, KeyError, http.client.HTTPException, UnexpectedAnswer)


def report_unread_inventory(body: dict[str, Any], seconds: float) -> str | None:
    findings = {
        f"{lane['product']}/{lane['lane']}": lane["findings"]
        for lane in body.get("lanes", ())
        if any(finding["shown"] == Shown.UNREAD for finding in lane["findings"])
    }
    routes = {
        route["web_address"]: route["error"] for route in body.get("web_addresses", ()) if route["standing"] == Standing.UNREAD
    }
    hosts = body.get("host_errors")
    if not (findings or routes or hosts):
        return None
    details = f"Lane findings: {findings}. Unread routes: {routes}. Host errors: {hosts}."
    _logger.warning("Bed inventory read at %s took %.3f s. %s", body.get("read_at"), seconds, details)
    return details


def read_running(*, complete: bool = False, complete_parts: bool = False, seconds: float = 60) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    problem = "The read deadline expired."
    last_unread: str | None = None
    while (started := time.monotonic()) < deadline:
        try:
            status, body = ask("/running", timeout=min(25, deadline - started))
        except (TimeoutError, urllib.error.URLError, BedResponseError) as error:
            problem = str(error)
        else:
            if status == 200:
                unread = report_unread_inventory(body, time.monotonic() - started)
                incomplete = (complete and unread is not None) or (complete_parts and bool(body.get("host_errors")))
                if not incomplete:
                    return body
                assert unread is not None
                last_unread = problem = unread
            else:
                assert status == 503, body
                problem = str(body)
        _logger.warning("Bed inventory attempt took %.3f s: %s", time.monotonic() - started, problem)
        time.sleep(0.1)
    if last_unread is not None and last_unread != problem:
        problem = f"{problem}. Last unread inventory: {last_unread}"
    raise AssertionError(f"Could not read the bed inventory: {problem}")


def read_product_running(product: str) -> dict[str, Any]:
    return json.loads(
        odoo_shell(
            f"""
import os
from odoo.addons.launchplane.inventory import read_hosts

os.environ["LAUNCHPLANE_HOST_OPERATIONS"] = "1"
product = env["launchplane.product"].search([("name", "=", {product!r})]).ensure_one()
print(read_hosts(env, {{product.id}}).body.decode())
""",
            executor=True,
        )
    )


def cancel_fixture_request(request: int) -> None:
    status, row = ask(f"/requests/{request}")
    assert status == 200, row
    if row["stands"] not in {"done", "failed", "cancelled", "replaced"}:
        status, cancellation = ask(f"/requests/{request}/cancel", {})
        assert status in (200, 202, 409), cancellation
        request_ended(request, seconds=90)


def settle_fixture_lane(product: str, lane: str) -> None:
    for pending in unfinished_requests():
        if (pending["product"], pending["lane"]) == (product, lane):
            cancel_fixture_request(pending["id"])


@cache
def visitor_origin() -> str:
    value = os.getenv("LAUNCHPLANE_VISITOR_URL") or urlunsplit(("https", f"{SCRATCH_ADDRESS}:{SCRATCH_PORT}", "", "", ""))
    origin = urlsplit(value)
    if origin.scheme not in ("http", "https") or origin.hostname is None:
        raise ValueError("Supply an HTTP or HTTPS address for the disposable bed.")
    return value


def visitor_url(path: str = "/") -> str:
    return visitor_origin().rstrip("/") + path


def bed_tls() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def scratch_connection(timeout: float = 5, *, origin: str | None = None) -> http.client.HTTPConnection:
    url = urlsplit(origin or visitor_origin())
    host = url.hostname
    if host is None:
        raise ValueError("Supply a hostname for the disposable bed.")
    if url.scheme == "https":
        return http.client.HTTPSConnection(host, url.port, timeout=timeout, context=bed_tls())
    return http.client.HTTPConnection(host, url.port, timeout=timeout)


def read_page(
    web_address: str,
    path: str = "/",
    *,
    origin: str | None = None,
    timeout: float = 10,
    headers: dict[str, str] | None = None,
) -> tuple[int, http.client.HTTPMessage, bytes]:
    connection = scratch_connection(timeout, origin=origin)
    try:
        connection.request("GET", path, headers={"Host": web_address} | (headers or {}))
        response = connection.getresponse()
        return response.status, response.headers, b"" if response.status == 101 else response.read()
    finally:
        connection.close()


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
    outage_since: float | None = None
    longest_outage: float = 0
    last_answer_at: float = 0
    last_sample_started_at: float = 0

    def run(self) -> None:
        while self.running:
            started = time.monotonic()
            try:
                self.answers.append(self.request_once())
                self.last_answer_at = time.monotonic()
                if self.outage_since is not None:
                    self.longest_outage = max(self.longest_outage, self.last_answer_at - self.outage_since)
                    self.outage_since = None
            # Every answer that is not whole counts: one cut off mid-body is no OSError.
            except (OSError, http.client.HTTPException, UnexpectedAnswer) as error:
                self.failures.append(f"{datetime.now(UTC):%H:%M:%S.%f} {error!r}")
                if self.outage_since is None:
                    self.outage_since = started
            self.last_sample_started_at = started
            time.sleep(PAUSE_THAT_KEEPS_CLIENT_PORTS_FREE)
        if self.outage_since is not None:
            self.longest_outage = max(self.longest_outage, time.monotonic() - self.outage_since)

    def answers_in_order(self) -> list[str]:
        return [answer for index, answer in enumerate(self.answers) if index == 0 or self.answers[index - 1] != answer]


@contextmanager
def request_loop(request_once: Callable[[], str]) -> Generator[RequestLoop]:
    loop = RequestLoop(request_once)
    thread = threading.Thread(target=loop.run)
    thread.start()
    try:
        wait_for(lambda: loop.last_sample_started_at > 0, seconds=30)
        yield loop
        finished = time.monotonic()
        wait_for(lambda: loop.last_sample_started_at >= finished, seconds=30)
    finally:
        loop.running = False
        thread.join()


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


def holds(method: str = "GET", point: str = "") -> dict[str, list[str]]:
    return odoo_holds(method, point)


def hold(point: str) -> None:
    holds("PUT", point)


def let_go(point: str = "") -> None:
    holds("DELETE", point)


def wait_until_stopped_at(point: str, seconds: float = 60, *, request: int | None = None) -> None:
    def launchplane_is_stopped_at_the_hold() -> bool:
        return point.split("?")[0] in holds()["stopped_at"]

    wait_for_checkpoint(point, launchplane_is_stopped_at_the_hold, seconds, request=request)


def kill_held_launchplane() -> None:
    crash_odoo_service("worker")


@contextmanager
def launchplane_held() -> Generator[None]:
    if not os.getenv("LAUNCHPLANE_EXECUTOR_PROOF"):
        pytest.fail("Install the Odoo executor interruption probe on the assigned bed.")
    on_control(f"{odoo_compose()} exec -T worker mkdir -p /run/launchplane-proof/lifecycle")
    try:
        let_go()
        yield
    finally:
        let_go()
