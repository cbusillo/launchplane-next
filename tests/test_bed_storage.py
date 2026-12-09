import json
import shlex
from uuid import uuid4

import pytest

from tests.bed import (
    ask_and_wait,
    describe_bed_product,
    needs_test_bed,
    odoo_shell,
    on_scratch,
    read_running,
)
from tests.bed_data import on_fixture_lane, remove_fixture_lane
from tests.test_bed_data_set import BUILD_A, BUILD_B, build_pretend_product, request

pytestmark = [needs_test_bed, pytest.mark.usefixtures("storage_worker")]


@pytest.fixture(scope="module", autouse=True)
def ledger_builds() -> None:
    for build, version in ((BUILD_A, "a"), (BUILD_B, "b")):
        build_pretend_product(build, version)


def test_a_move_keeps_the_unique_write_on_a_standalone_copy() -> None:
    product = f"storage-keep-{uuid4().hex[:10]}"
    base = f"/lanes/{product}/testing"
    describe_bed_product(product, {"database": {"image": "postgres:18-alpine"}})
    try:
        assert ask_and_wait(f"{base}/move", {"build": BUILD_A})[0] == 200
        status, result = ask_and_wait(f"{base}/copy", {})
        assert (status, result["outcome"]) == (200, "copied"), result
        clone = result["copied_to"]
        [pair] = [pair for pair in read_running()["data_sets"] if pair["product"] == product and pair["data_set"] == clone]
        [volume] = pair["volumes"]

        def query(sql: str) -> str:
            on_scratch(f"docker volume inspect {volume} >/dev/null")
            return on_scratch(
                f"docker run --rm -i --network none -v {volume}:/var/lib/postgresql postgres:18-alpine sh -se",
                given="su postgres -c 'pg_ctl -ws -l /tmp/log start'\n"
                "trap \"su postgres -c 'pg_ctl -ws -m fast stop'\" EXIT\n"
                f"psql -XqAt -v ON_ERROR_STOP=1 -U postgres -d app -c {shlex.quote(sql)}\n",
            ).strip()

        query("INSERT INTO entries(body,build) VALUES ('standalone only','copy')")
        moved_status, moved = ask_and_wait(f"{base}/move", {"build": BUILD_B})
        assert (moved_status, moved["outcome"], moved["data_set"]) == (200, "switched", result["data_set"]), moved
        assert query("SELECT body FROM entries") == "standalone only"
        assert json.loads(request("testing", "GET", "/rows", product=product)[1]) == []
        deleted = on_fixture_lane(product, "testing", f"print(lanes.retire(name, lane, {clone!r}, witness).deleted_data_set)")
        assert deleted.strip().endswith(clone)
        assert all(pair["data_set"] != clone for pair in read_running()["data_sets"])
    finally:
        remove_fixture_lane(product, "testing")
        odoo_shell(f'env["launchplane.product"].search([("name", "=", {product!r})]).unlink()\nenv.cr.commit()')
