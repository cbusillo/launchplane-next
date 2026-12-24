import json
import os
import shlex
import socket
import subprocess
import sys
import time
from collections.abc import Generator, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from functools import partial
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

import pytest
import requests

from tests.bed import (
    CONTROL_SHELL,
    LAUNCHPLANE_URL,
    SCRATCH_ADDRESS,
    SCRATCH_DOCKER_PORT,
    crash_odoo_service,
    describe_bed_product,
    executor_container,
    hold,
    launchplane_held,
    let_go,
    odoo_compose,
    odoo_directory,
    odoo_pid,
    on_control,
    on_scratch,
    read_running,
    register_bed_website,
    request_ended,
    request_loop,
    server_answering,
    wait_for,
    wait_for_checkpoint,
    wait_until_stopped_at,
)
from tests.bed_odoo import publisher_directory, serve_recorded_git_host, stop_recorded_git_host
from tests.recorded_git_host import REPOSITORY, WORKFLOW
from tests.website_builds import WEBSITE_A, WEBSITE_B

pytestmark = [
    pytest.mark.usefixtures("website_builds"),
    pytest.mark.skipif(not os.getenv("LAUNCHPLANE_EXECUTOR_PROOF"), reason="needs the isolated Odoo executor probe"),
]
PRODUCT = "executor-proof"
LEFT, RIGHT = "matrix-left", "matrix-right"
A, B = WEBSITE_A, WEBSITE_B
SERVERS = {A: "nginx/1.30.6", B: "nginx/1.31.8"}
DELAY, ARRIVED, RETURNED = (f"/tmp/launchplane-proof-{name}" for name in ("delay", "arrived", "returned"))  # noqa: S108


def web(lane: str) -> str:
    return f"{lane}.{PRODUCT}.test"


def call(
    path: str, body: Mapping[str, str | int] | None = None, key: str | None = None, *, timeout: float = 30
) -> requests.Response:
    headers = {"Authorization": f"Bearer {os.environ['LAUNCHPLANE_TEST_BEARER']}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    return requests.request(
        "GET" if body is None else "POST", f"{LAUNCHPLANE_URL}{path}", headers=headers, json=body, timeout=timeout
    )


def move(lane: str, build: str, key: str | None = None, *, timeout: float = 30) -> requests.Response:
    return call(f"/lanes/{PRODUCT}/{lane}/move", {"build": build}, key, timeout=timeout)


def location(reply: requests.Response) -> str:
    assert reply.status_code == 202, reply.text
    path = reply.headers["Location"]
    assert path == f"/requests/{reply.json()['id']}"
    return path


def terminal(path: str) -> dict[str, Any]:
    return request_ended(int(path.rsplit("/", 1)[1]))


def sql(query: str, **variables: str) -> str:
    args = " ".join(f"-v {shlex.quote(f'{name}={value}')}" for name, value in variables.items())
    command = (
        "export PGPASSWORD=$(cat /run/secrets/postgres_password); "
        f"exec psql -XAt -v ON_ERROR_STOP=1 -U postgres -d launchplane_odoo {args}"
    )
    return on_control(f"{odoo_compose()} exec -T db sh -ec {shlex.quote(command)}", given=query).strip()


def request_ids(lane: str) -> set[int]:
    rows = sql("SELECT id FROM launchplane_request WHERE product = :'product' AND lane = :'lane';", product=PRODUCT, lane=lane)
    return {int(value) for value in rows.splitlines()}


@contextmanager
def armed_for_address(point: str, address: str) -> Generator[None]:
    path = shlex.quote(f"{odoo_directory()}/holds/{point}")
    on_control(f"printf %s {shlex.quote(address)} > {path}")
    try:
        yield
    finally:
        on_control(f"rm -f {path} {path}.reached")


def armed(point: str, lane: str) -> AbstractContextManager[None]:
    return armed_for_address(point, web(lane))


def point_reached(point: str) -> bool:
    path = shlex.quote(f"{odoo_directory()}/holds/{point}.reached")
    return on_control(f"test -f {path} && echo reached || true").strip() == "reached"


def reached(point: str, seconds: float = 60, *, request: int | None = None) -> None:
    wait_for_checkpoint(point, lambda: point_reached(point), seconds, request=request)


@contextmanager
def route_monitor(watch: str = "routes:y") -> Generator[str]:
    monitor = f"executor-renames-{uuid4().hex[:12]}"
    on_scratch(
        f"docker run -d --name {monitor} --network none -v launchplane-proxy-routes:/watch:ro busybox:1.37 "
        f"inotifyd - {shlex.quote(f'/watch/{watch}')}"
    )
    try:
        wait_for(
            lambda: on_scratch(f"""docker exec {monitor} sh -c 'grep -l "^inotify" /proc/1/fdinfo/* || true'""").strip() != "",
            seconds=10,
        )
        yield monitor
    finally:
        on_scratch(f"docker rm -f {monitor}")


def renames(monitor: str, lane: str) -> int:
    return sum(line.split()[-1:] == [f"{web(lane)}.yml"] for line in on_scratch(f"docker logs {monitor}").splitlines())


@pytest.fixture(scope="module", autouse=True)
def serving_lanes() -> Iterator[None]:
    register_bed_website(PRODUCT)
    for lane in (LEFT, RIGHT):
        assert terminal(location(move(lane, A)))["stands"] == "done"
        assert server_answering(web(lane)) == SERVERS[A]
    yield


def admission_location(posted: Future[requests.Response], admitted: set[int], web_interrupted: bool) -> str:
    try:
        reply = posted.result()
        if reply.status_code not in (502, 503, 504):
            return location(reply)
    except requests.ConnectionError:
        pass
    assert web_interrupted
    return f"/requests/{next(iter(admitted))}" if admitted else ""


@pytest.mark.parametrize("point", ["before-commit", "after-commit", "before-switch", "after-switch-reply"])
@pytest.mark.parametrize("service", ["odoo", "worker"])
def test_killing_one_process_preserves_the_admission_and_the_single_host_switch(
    point: str, service: Literal["odoo", "worker"]
) -> None:
    original = server_answering(web(LEFT))
    build = B if original == SERVERS[A] else A
    rollback = (service, point) == ("odoo", "before-commit")
    before = request_ids(LEFT)
    with (
        route_monitor() as monitor,
        request_loop(partial(server_answering, web(LEFT))) as moving,
        request_loop(partial(server_answering, web(RIGHT))) as peer,
    ):
        with ThreadPoolExecutor(max_workers=1) as pool:
            with armed(point, LEFT):
                posted = pool.submit(move, LEFT, build, str(uuid4()))
                reached(point)
                at_boundary = request_ids(LEFT) - before
                assert len(at_boundary) == int(point != "before-commit")
                if point in ("before-commit", "before-switch"):
                    assert renames(monitor, LEFT) == 0
                if point == "after-switch-reply":
                    assert renames(monitor, LEFT) == 1
                crash_odoo_service(service)
            path = admission_location(posted, at_boundary, service == "odoo" and point in ("before-commit", "after-commit"))
        if rollback:
            assert request_ids(LEFT) == before
            assert server_answering(web(LEFT)) == original
        else:
            result = terminal(path)
            assert (result["stands"], result["release_verdict"]) == ("done", "committed"), result
            assert request_ids(LEFT) - before == {result["id"]}
            wait_for(lambda: server_answering(web(LEFT)) == SERVERS[build], seconds=10)
        count = renames(monitor, LEFT)
        assert (count, renames(monitor, RIGHT)) == (int(not rollback), 0)
    assert not moving.failures and not peer.failures
    assert moving.answers_in_order() == ([original] if rollback else [original, SERVERS[build]])
    assert peer.answers_in_order() == [SERVERS[A]]
    sys.stdout.write(
        f"{service} killed at {point}. {count} route renames, {len(moving.answers)} moving-lane visits, "
        f"{len(peer.answers)} peer visits.\n"
    )


@contextmanager
def block_gate_reply(pid: int, address: str, port: int) -> Generator[str]:
    table = f"reply_watch_{uuid4().hex[:12]}"
    namespace = f"nsenter -t {pid} -n"
    peer = f"ip saddr {address} tcp sport {SCRATCH_DOCKER_PORT} tcp dport {port}"
    # An owner table disappears even if the watch dies while Docker is replying.
    command = [*CONTROL_SHELL, f"exec {namespace} timeout 45 stdbuf -oL nft -i -e"]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as owner:  # noqa: S603
        assert owner.stdin is not None and owner.stdout is not None
        owner.stdin.write(
            f"create table ip {table} {{ flags owner; counter reply {{ }}; "
            f"chain input {{ type filter hook input priority filter; {peer} tcp flags & psh == psh counter name reply; "
            f"{peer} drop; }}; }}\n"
        )
        owner.stdin.flush()
        assert table in owner.stdout.readline()
        yield table


def blocked_replies(pid: int, table: str) -> int:
    rules = json.loads(on_control(f"nsenter -t {pid} -n nft -j list counter ip {table} reply"))
    return int(next(item["counter"]["packets"] for item in rules["nftables"] if "counter" in item))


def switch_port() -> int:
    marker = shlex.quote(f"{odoo_directory()}/holds/delay-switch.reached")
    port = 0

    def recorded() -> bool:
        nonlocal port
        value = on_control(f"cat {marker} 2>/dev/null || true").strip()
        port = int(value) if value.isdecimal() else 0
        return 0 < port < 65536

    wait_for(recorded, seconds=15)
    return port


def drop_switch_reply(pid: int, path: str, monitor: str, build: str) -> None:
    proxy = "docker exec launchplane-proxy"
    address = socket.gethostbyname(SCRATCH_ADDRESS)
    wait_for(lambda: on_scratch(f"{proxy} test -f {ARRIVED} && echo yes || true").strip() == "yes", seconds=45)
    assert renames(monitor, LEFT) == 0
    port = switch_port()
    with block_gate_reply(pid, address, port) as table:
        before = blocked_replies(pid, table)
        on_scratch(f"{proxy} rm {DELAY}")
        wait_for(lambda: on_scratch(f"{proxy} test -f {RETURNED} && echo yes || true").strip() == "yes", seconds=15)
        assert renames(monitor, LEFT) == 1 and call(path).json()["stands"] == "working"
        wait_for(lambda: blocked_replies(pid, table) > before, seconds=8)
        wait_for(lambda: server_answering(web(LEFT)) == SERVERS[build], seconds=10)
        assert server_answering(web(RIGHT)) == SERVERS[A]
        match = f"'( dst {address} and dport = :{SCRATCH_DOCKER_PORT} and sport = :{port} )'"
        reset = on_control(f"nsenter -t {pid} -n ss -HntK state established {match}")
        assert f":{port} " in reset and f"{address}:{SCRATCH_DOCKER_PORT}" in reset, reset
        sys.stdout.write(f"{path}: gate returned on scratch, one rename, worker {pid} reply blocked; reset {reset.strip()}\n")


def test_a_switch_reply_lost_in_transit_is_reconciled_by_the_same_odoo_worker() -> None:
    original = server_answering(web(LEFT))
    build = B if original == SERVERS[A] else A
    before, pid = request_ids(LEFT), odoo_pid("worker")
    assert pid > 1
    proxy = "docker exec launchplane-proxy"
    with (
        route_monitor() as monitor,
        request_loop(partial(server_answering, web(LEFT))) as moving,
        request_loop(partial(server_answering, web(RIGHT))) as peer,
        armed("delay-switch", LEFT),
    ):
        on_scratch(f"{proxy} sh -ec 'set -C; : > {DELAY}; rm -f {ARRIVED} {RETURNED}'")
        try:
            path = location(move(LEFT, build, str(uuid4())))
            drop_switch_reply(pid, path, monitor, build)
            result = terminal(path)
            assert (result["stands"], result["release_verdict"]) == ("done", "committed"), result
            assert path == f"/requests/{result['id']}" and request_ids(LEFT) - before == {result["id"]}
            [switch] = [event for event in result["events"] if event["did"].startswith(f"switch {web(LEFT)} to ")]
            assert switch["outcome"]["made"] is None and switch["outcome"]["read_back_at"], switch
            assert (odoo_pid("worker"), renames(monitor, LEFT), renames(monitor, RIGHT)) == (pid, 1, 0)
        finally:
            on_scratch(f"{proxy} rm -f {DELAY} {ARRIVED} {RETURNED}")
    assert not moving.failures and not peer.failures
    assert moving.answers_in_order() == [original, SERVERS[build]] and peer.answers_in_order() == [SERVERS[A]]
    sys.stdout.write(
        f"{path} finished committed, worker {pid}, no switch reply recorded, read back at {switch['outcome']['read_back_at']}. "
        f"One rename, {len(moving.answers)} moving-lane and {len(peer.answers)} peer visits, zero failures.\n"
    )


@pytest.mark.parametrize("point", ["before-switch", "after-switch-reply"])
def test_cancel_before_switch_or_after_its_reply_agrees_with_the_host_rename(point: str) -> None:
    original = server_answering(web(LEFT))
    build = B if original == SERVERS[A] else A
    committed = point == "after-switch-reply"
    with route_monitor() as monitor, request_loop(partial(server_answering, web(LEFT))) as visitors:
        with armed(point, LEFT):
            path = location(call(f"/lanes/{PRODUCT}/{LEFT}/move", {"build": build}))
            reached(point)
            assert renames(monitor, LEFT) == int(committed)
            if not committed:
                web_container = shlex.quote(os.environ["LAUNCHPLANE_CONTROL_CONTAINER"])
                wave = 2 * int(on_control(f"docker exec {web_container} nproc")) + 2
                with ThreadPoolExecutor(max_workers=wave) as callers:
                    replays = [callers.submit(call, f"/lanes/{PRODUCT}/{LEFT}/move", {"build": build}) for _ in range(wave)]
                    assert all(location(reply.result(timeout=10)) == path for reply in replays)
                assert call(path).json()["stands"] == "working"
                sys.stdout.write(f"{wave} callers received the location while the switch was held.\n")
            began = time.monotonic()
            reply = call(f"{path}/cancel", {})
            took = time.monotonic() - began
            assert reply.status_code == (409 if committed else 202), reply.text
            assert took < 10, took
            if not committed:
                assert reply.headers["Location"] == path
        result = terminal(path)
        assert (result["stands"], result["release_verdict"]) == (("done", "committed") if committed else ("cancelled", "abandoned"))
        assert renames(monitor, LEFT) == int(committed)
    assert not visitors.failures and visitors.answers_in_order() == ([original, SERVERS[build]] if committed else [original])
    sys.stdout.write(f"Cancel at {point} answered {reply.status_code} in {took:.3f} s, with {int(committed)} renames.\n")


def test_odoo_replays_a_serialization_failure_after_the_move_ended_without_admitting_again() -> None:
    original = server_answering(web(LEFT))
    build = B if original == SERVERS[A] else A
    before = request_ids(LEFT)
    with route_monitor() as monitor, ThreadPoolExecutor(max_workers=1) as pool:
        with armed("retry", LEFT):
            posted = pool.submit(move, LEFT, build, timeout=180)
            reached("retry")
            [number] = request_ids(LEFT) - before
            assert terminal(f"/requests/{number}")["stands"] == "done"
        assert location(posted.result()) == f"/requests/{number}"
        assert request_ids(LEFT) - before == {number}
        assert renames(monitor, LEFT) == 1
        sys.stdout.write(f"Odoo replayed the unkeyed HTTP call after request {number} finished. One admission and one rename.\n")


def test_a_lane_still_checking_its_build_does_not_hold_another_lanes_switch() -> None:
    old_left, old_right = (server_answering(web(lane)) for lane in (LEFT, RIGHT))
    left_build, right_build = (B if old == SERVERS[A] else A for old in (old_left, old_right))
    with (
        route_monitor() as monitor,
        request_loop(partial(server_answering, web(LEFT))) as left,
        request_loop(partial(server_answering, web(RIGHT))) as right,
    ):
        with armed("before-switch", LEFT):
            left_path = location(move(LEFT, left_build))
            reached("before-switch")
            with armed("before-Switch", RIGHT):
                right_path = location(move(RIGHT, right_build))
                reached("before-Switch")
                assert {
                    lane["lane"] for lane in read_running()["lanes"] if lane["product"] == PRODUCT and lane["work"] == "moving"
                } == {LEFT, RIGHT}
            right_result = terminal(right_path)
            assert (right_result["stands"], right_result["answer"]["outcome"], right_result["release_verdict"]) == (
                "done",
                "switched",
                "committed",
            )
            assert call(left_path).json()["stands"] == "working"
            assert (renames(monitor, LEFT), renames(monitor, RIGHT)) == (0, 1)
        left_result = terminal(left_path)
        assert (left_result["stands"], left_result["answer"]["outcome"], left_result["release_verdict"]) == (
            "done",
            "switched",
            "committed",
        )
        assert (renames(monitor, LEFT), renames(monitor, RIGHT)) == (1, 1)
    assert sorted((copy["lane"], copy["build"]) for copy in read_running()["instances"] if copy["product"] == PRODUCT) == sorted(
        [(LEFT, left_build), (RIGHT, right_build)]
    )
    assert not left.failures and not right.failures
    assert left.answers_in_order() == [old_left, SERVERS[left_build]]
    assert right.answers_in_order() == [old_right, SERVERS[right_build]]
    sys.stdout.write(f"Independent switches. {len(left.answers)} and {len(right.answers)} successful outside visits.\n")


def test_a_switch_already_on_scratch_cannot_change_a_later_release_after_its_lock_connection_dies() -> None:
    old = server_answering(web(LEFT))
    original, candidate = (A, B) if old == SERVERS[A] else (B, A)
    proxy = "docker exec launchplane-proxy"
    second = f"executor-recovery-{uuid4().hex[:10]}"
    delayed, arrived, returned = DELAY, ARRIVED, RETURNED
    on_scratch(f"{proxy} rm -f {arrived} {returned}")
    on_scratch(f"{proxy} touch {delayed}")
    with route_monitor() as monitor, request_loop(partial(server_answering, web(LEFT))) as visitors:
        try:
            with armed("delay-switch", LEFT):
                path = location(move(LEFT, candidate))
                wait_for(lambda: on_scratch(f"{proxy} test -f {arrived} && echo arrived || true").strip() == "arrived", seconds=60)
                assert renames(monitor, LEFT) == 0
                killed = sql(
                    """
                    SELECT pg_terminate_backend(pid) FROM pg_locks
                    WHERE locktype = 'advisory' AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                      AND objsubid = 1 AND granted AND classid = (hashtextextended(:'lane', 0) >> 32)::oid
                      AND objid = (hashtextextended(:'lane', 0) & 4294967295)::oid;
                    """,
                    lane=f"{PRODUCT}/{LEFT}",
                )
                assert killed == "t", killed
                image = on_control(f"docker inspect -f '{{{{.Image}}}}' {shlex.quote(executor_container())}").strip()
                on_control(f"{odoo_compose(image=image)} run --no-deps --pull never -d --name {second} worker")
                recovered = terminal(path)
                assert recovered["release_verdict"] == "committed" and len(recovered["attempts"]) > 1, recovered
                assert terminal(location(move(LEFT, original)))["release_verdict"] == "committed"
                before = renames(monitor, LEFT)
                on_scratch(f"{proxy} rm -f {delayed}")
                wait_for(lambda: on_scratch(f"{proxy} test -f {returned} && echo done || true").strip() == "done", seconds=15)
                after = renames(monitor, LEFT)
                assert (before, after, server_answering(web(LEFT))) == (2, 2, old)
        finally:
            on_scratch(f"{proxy} rm -f {delayed} {arrived} {returned}")
            on_control(f"docker rm -f {second} >/dev/null 2>&1 || true")
    assert not visitors.failures
    assert visitors.answers_in_order() == [old, SERVERS[candidate], old]
    sys.stdout.write(
        f"Terminated the lock session. Late switch returned after two releases. {after} renames, {len(visitors.answers)} visits.\n"
    )


def test_interrupted_preview_creation_uses_the_provider_candidate_and_unblocks_the_newer_run() -> None:
    product = f"preview-proof-{uuid4().hex[:8]}"
    lane = "preview-37"
    address = f"{lane}.{product}.test"
    image = product
    path = f"/lanes/{product}/{lane}/move"
    builds = {}
    for run, tagged in enumerate((A, B), 1):
        digest = on_scratch(f"docker image inspect -f '{{{{.Id}}}}' {tagged}").strip()
        on_scratch(f"docker tag {tagged} {image}:{run}")
        builds[run] = f"{image}@{digest}"
    describe_bed_product(product, {"publisher": {"repository": REPOSITORY, "workflow": WORKFLOW, "image": image}})
    folder = shlex.quote(publisher_directory())
    on_control(f"mkdir -p {folder} && cat > {folder}/builds.json", given=json.dumps(builds))
    serve_recorded_git_host()
    try:
        with launchplane_held():
            hold(f"after.host.create?only={quote(product)}")
            first = call(path, {"run": 1})
            first_path = location(first)
            generation = first.json()["generation"]
            wait_until_stopped_at("after.host.create")
            container = on_scratch(
                f"docker ps -a --format '{{{{.Names}}}}' --filter label=launchplane.generation={generation}"
            ).strip()
            assert container and not call(first_path).json()["answer"]
            hold(f"fail.host.read?only={lane}")
            crash_odoo_service("worker")
            let_go("after.host.create")
            waiting: dict[str, Any] = {}

            def is_waiting_between_retries() -> bool:
                waiting.update(call(first_path).json())
                return bool(waiting["retry_at"])

            wait_for(is_waiting_between_retries, seconds=30)
            assert "host.read" in waiting["wait_reason"] and waiting["next_actor"] == "Lane worker"
            assert waiting["expected_by"] and not waiting["answer"]
            newer = location(call(path, {"run": 2}))
            assert call(newer).json()["blocked_by_id"] == first.json()["id"]
            peer = B if server_answering(web(RIGHT)) == SERVERS[A] else A
            assert terminal(location(move(RIGHT, peer)))["stands"] == "done"
            expected_by = waiting["expected_by"]
            wait_for(is_waiting_between_retries, seconds=30)
            assert waiting["expected_by"] == expected_by
            assert call(newer).json()["attempts"] == []
            let_go("fail.host.read")

            finished = terminal(first_path)
            assert finished["stands"] == "done"
            first_container = finished["answer"]["container_receiving_visitors"]
            assert first_container == container
            assert sum(event["did"] == f"make {first_container}" for event in finished["events"]) == 1
            result = terminal(newer)
            assert result["stands"] == "done" and result["answer"]["build"] == builds[2]
            assert server_answering(address) == SERVERS[B]
    finally:
        stop_recorded_git_host()
        on_control(f"rm -f {folder}/builds.json")
