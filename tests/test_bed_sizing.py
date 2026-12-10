import json
import shlex
from collections.abc import Callable, Iterator
from uuid import uuid4

import pytest

from launchplane.sizing import MIB, Size
from tests.bed import (
    ask,
    ask_and_wait,
    describe_bed_product,
    move_lane,
    needs_test_bed,
    odoo_shell,
    on_control,
    on_scratch,
    request_ended,
    retire,
    stopped_executor,
)
from tests.bed_odoo import data_set_of, publisher_directory, pull_builds, serve_recorded_git_host, stop_recorded_git_host
from tests.odoo_product import first_start_product
from tests.recorded_git_host import RUN, build_of
from tests.website_builds import WEBSITE_A

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]
LANE = "testing"
GUEST_LOAD = """\
import json
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from statistics import quantiles
from time import monotonic
from ssl import _create_unverified_context
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

odoo, neighbor = sys.argv[1:]
deadline = monotonic() + 12

def drive(target):
    product, path = target
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=_create_unverified_context()))
    times = []
    while monotonic() < deadline:
        started = monotonic()
        request = Request("https://127.0.0.1" + path, headers={"Host": product + ".test"})
        with opener.open(request, timeout=15) as response:
            assert response.status == 200, response.status
            response.read()
        times.append(monotonic() - started)
    return times

with ThreadPoolExecutor(max_workers=8) as clients:
    calls = list(clients.map(drive, [(odoo, "/web/login"), (neighbor, "/")] * 4))

result = {"guest": socket.gethostname()}
for index, label in enumerate(("odoo", "neighbor")):
    times = [time for batch in calls[index::2] for time in batch]
    result[label + "_requests"] = len(times)
    result[label + "_p95_seconds"] = quantiles(times, n=20)[18]
print(json.dumps(result))
"""


@pytest.fixture
def site() -> Iterator[str]:
    product = f"sizing-{uuid4().hex[:10]}"
    try:
        yield product
    finally:
        _, inventory = ask("/running")
        data = [row["data_set"] for row in inventory.get("data_sets", []) if row["product"] == product]
        for name in data or [None]:
            status, result = retire(product, LANE, name)
            assert status == 200, result


def save_size(product: str, size: Size | None) -> None:
    status, result = ask(f"/lanes/{product}/{LANE}/settings", {"sizing": size.model_dump() if size else None})
    assert status == 200, result


def sizing_line(product: str) -> str:
    return odoo_shell(
        "from odoo.addons.launchplane.sizing_status import read_sizing\n"
        f"product = env['launchplane.product'].search([('name', '=', {product!r})])\n"
        "print(read_sizing(env, product.id))\n",
        executor=True,
    ).strip()


def limits_read_from_guest(container: str) -> str:
    inspect = shlex.join(
        ["docker", "inspect", "--format", "{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}} {{.HostConfig.MemorySwap}}", container]
    )
    files = [f"/sys/fs/cgroup/{name}" for name in ("cpu.max", "memory.max", "memory.swap.max")]
    kernel = shlex.join(["docker", "exec", container, "cat", *files])
    return on_scratch(f"{inspect} && {kernel}").strip()


def test_a_saved_size_becomes_enforced_and_an_oversize_redeploy_leaves_the_site_up(
    site: str, record_property: Callable[[str, str | float], None]
) -> None:
    describe_bed_product(site, {})
    first, running = move_lane(site, LANE, WEBSITE_A)
    assert first == 200, running
    size = Size(cpu_millis=500, memory_mib=256)
    save_size(site, size)
    assert f"Next deploy {size.label}" in sizing_line(site)
    status, switched = move_lane(site, LANE, WEBSITE_A)
    assert status == 200, switched
    assert switched["container_receiving_visitors"] != running["container_receiving_visitors"]
    assert sizing_line(site).endswith(f"{LANE} · {size.label}")
    serving = str(switched["container_receiving_visitors"])
    record_property("website_limits", limits_read_from_guest(serving))
    save_size(site, Size(cpu_millis=1_000_000, memory_mib=256))
    with stopped_executor():
        status, queued = ask(f"/lanes/{site}/{LANE}/move", {"build": WEBSITE_A})
        assert status == 202, queued
        odoo_shell(
            "from odoo.addons.launchplane.store import RequestStore\n"
            "from launchplane.record import Gate\n"
            "from odoo.addons.launchplane.boundary import process_secrets\n"
            f"assert RequestStore(env.registry, Gate(process_secrets)).take_up({int(queued['id'])})\n",
            executor=False,
        )
    refused = request_ended(queued["id"])
    assert refused["stands"] == "failed" and "Deployment needs" in str(refused["error"]), refused
    record_property("refusal", str(refused))
    _, inventory = ask("/running")
    assert any(row.get("container") == serving for row in inventory["instances"])
    after_refusal = sample_product(site, "/")
    assert after_refusal > 0
    record_property("response_after_refusal_seconds", after_refusal)


def publish_without_websocket_worker(product: str) -> tuple[int, str]:
    image = f"{product}-websocket-failure"
    tag = f"{image}:proof"
    wrapper = (
        "#!/bin/sh",
        'case "${1:-}" in --workers=*) set -- "$@" --gevent-workers=0;; esac',
        'exec /odoo/odoo-original "$@"',
    )
    dockerfile = (
        f"FROM {build_of(RUN)}\nUSER root\n"
        f"RUN mv /odoo/odoo-bin /odoo/odoo-original && printf '%s\\n' {shlex.join(wrapper)} "
        "> /odoo/odoo-bin && chmod 755 /odoo/odoo-bin\n"
    )
    on_scratch(shlex.join(["docker", "build", "-q", "--network", "none", "-t", tag, "-"]), given=dockerfile)
    digest = on_scratch(shlex.join(["docker", "image", "inspect", "--format", "{{.Id}}", tag])).strip()
    run = 1
    file = shlex.quote(f"{publisher_directory()}/builds.json")
    on_control(f"cat > {file}", given=json.dumps({run: f"{image}@{digest}"}))
    serve_recorded_git_host()
    return run, image


def sample_product(product: str, path: str) -> float:
    request = shlex.join(
        [
            "curl",
            "--insecure",
            "--fail",
            "--silent",
            "--show-error",
            "--max-time",
            "20",
            "--output",
            "/dev/null",
            "--write-out",
            "%{time_total}",
            "--header",
            f"Host: {LANE}.{product}.test",
            f"https://127.0.0.1{path}",
        ]
    )
    return float(on_scratch(request))


def test_a_sized_odoo_and_its_neighbor_serve_under_measured_load(
    site: str,
    record_property: Callable[[str, str | float], None],
) -> None:
    pull_builds()
    serve_recorded_git_host()
    neighbor = f"{site}-neighbor"
    try:
        neighbor_size = Size(cpu_millis=500, memory_mib=256)
        describe_bed_product(neighbor, {"sizing": neighbor_size.model_dump()})
        status, website = move_lane(neighbor, LANE, WEBSITE_A)
        assert status == 200, website
        size = Size(cpu_millis=2000, memory_mib=4096)
        description = first_start_product().with_lane_size({"sizing": size.model_dump()})
        describe_bed_product(site, description.model_dump(mode="json"))
        status, release = ask_and_wait(f"/lanes/{site}/{LANE}/move", {"run": RUN}, timeout=900)
        assert status == 200, release
        assert sizing_line(site).endswith(f"{LANE} · {size.label}")
        assert sample_product(site, "/websocket/health") > 0
        web = release["container_receiving_visitors"]
        db = f"{site}-{LANE}-database-{data_set_of(site, LANE)}"
        command = shlex.join(["python3", "-", f"{LANE}.{site}", f"{LANE}.{neighbor}"])
        record_property("guest_load", on_scratch(command, given=GUEST_LOAD).strip())
        for container in (web, db):
            totals = on_scratch(
                shlex.join(["docker", "exec", container, "cat", "/sys/fs/cgroup/memory.peak", "/sys/fs/cgroup/cpu.stat"])
            )
            record_property(f"{container}_peak", totals.strip())
            record_property(f"{container}_limits", limits_read_from_guest(container))
        sql = (
            "SELECT current_setting('max_connections'), pg_size_bytes(current_setting('shared_buffers')), "
            "count(*) FROM pg_stat_activity"
        )
        config = on_scratch(shlex.join(["docker", "exec", db, "psql", "-U", "postgres", "-d", "app", "-Atc", sql]))
        expected = description.database_limit
        assert expected
        connections, buffers, used = config.strip().split("|")
        assert int(connections) == expected.connections
        assert int(buffers) == expected.memory // (4 * MIB) * MIB
        record_property("database_load", json.dumps({"max_connections": connections, "shared_buffers": buffers, "in_use": used}))
        run, image = publish_without_websocket_worker(site)
        changed = description.model_dump(mode="json")
        changed["odoo"]["image"] = image
        describe_bed_product(site, changed)
        status, failed = ask_and_wait(f"/lanes/{site}/{LANE}/move", {"run": run}, timeout=150)
        assert status == 422 and failed["outcome"] == "check failed" and "/websocket/health" in failed["error"], failed
        assert failed["container_receiving_visitors"] == web
        assert sample_product(site, "/websocket/health") > 0
        record_property("websocket_refusal", failed["error"])
        save_size(site, None)
        describe_bed_product(site, description.model_dump(mode="json"))
        status, cleared = ask_and_wait(f"/lanes/{site}/{LANE}/move", {"run": RUN})
        assert status == 200 and cleared["container_receiving_visitors"] != web, cleared
        mixed = sizing_line(site)
        assert "Web Uncapped" in mixed and f"PostgreSQL {expected.label}" in mixed, mixed
        record_property("reused_database_sizing", mixed)
    finally:
        retire(neighbor, LANE)
        stop_recorded_git_host()
        on_control(f"rm -f {shlex.quote(f'{publisher_directory()}/builds.json')}")
