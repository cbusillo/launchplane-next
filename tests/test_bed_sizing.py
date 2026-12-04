import json
import shlex
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from statistics import quantiles
from uuid import uuid4

import pytest

from launchplane.sizing import MIB, Size
from tests.bed import ask, ask_and_wait, describe_bed_product, move_lane, needs_test_bed, odoo_shell, on_scratch, retire
from tests.bed_odoo import data_set_of, pull_builds, serve_recorded_git_host, stop_recorded_git_host
from tests.odoo_product import first_start_product
from tests.recorded_git_host import RUN
from tests.website_builds import WEBSITE_A

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]
LANE = "testing"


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


def save_size(product: str, size: Size) -> None:
    status, result = ask(f"/lanes/{product}/{LANE}/settings", {"sizing": size.model_dump()})
    assert status == 200, result


def sizing_line(product: str) -> str:
    return odoo_shell(
        "from odoo.addons.launchplane.sizing_status import read_sizing\n"
        f"product = env['launchplane.product'].search([('name', '=', {product!r})])\n"
        "print(read_sizing(env, product.id))\n",
        executor=True,
    ).strip()


def test_a_saved_size_becomes_enforced_and_an_oversize_redeploy_leaves_the_site_up(site: str) -> None:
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
    save_size(site, Size(cpu_millis=1_000_000, memory_mib=256))
    status, refused = move_lane(site, LANE, WEBSITE_A)
    assert status != 200 and "Deployment needs" in str(refused), refused
    _, inventory = ask("/running")
    assert any(row.get("container") == switched["container_receiving_visitors"] for row in inventory["instances"])
    assert sample_product(site, "/") > 0


def sample_product(product: str, path: str) -> float:
    request = shlex.join(
        [
            "curl",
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
            f"http://127.0.0.1{path}",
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
        describe_bed_product(neighbor, {})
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
        with ThreadPoolExecutor(max_workers=8) as clients:
            paired = [
                (clients.submit(sample_product, site, "/web/login"), clients.submit(sample_product, neighbor, "/"))
                for _ in range(16)
            ]
            for index, label in enumerate(("odoo", "neighbor")):
                times = [pair[index].result() for pair in paired]
                record_property(f"{label}_p95_seconds", quantiles(times, n=20)[18])
        for container in (web, db):
            totals = on_scratch(
                shlex.join(["docker", "exec", container, "cat", "/sys/fs/cgroup/memory.peak", "/sys/fs/cgroup/cpu.stat"])
            )
            record_property(f"{container}_peak", totals.strip())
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
    finally:
        retire(neighbor, LANE)
        stop_recorded_git_host()
