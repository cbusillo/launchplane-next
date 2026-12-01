import json
import shlex
from pathlib import Path
from uuid import uuid4

import pytest

from launchplane.instance import new_generation
from tests.bed import (
    UnexpectedAnswer,
    ask_and_wait,
    describe_bed_product,
    needs_test_bed,
    odoo_compose,
    odoo_shell,
    on_control,
    on_scratch,
    read_running,
    request_loop,
)
from tests.bed_data import on_fixture_lane, remove_fixture_lane
from tests.test_bed_data_set import BUILD_A, BUILD_B, build_pretend_product, request

pytestmark = [needs_test_bed, pytest.mark.usefixtures("storage_worker")]


@pytest.fixture(scope="module", autouse=True)
def ledger_builds() -> None:
    for build, version in ((BUILD_A, "a"), (BUILD_B, "b")):
        build_pretend_product(build, version)


def test_a_site_can_use_a_docker_mounted_clone_after_its_storage_helper_exits_and_its_ancestor_is_pruned() -> None:
    product = f"storage-watch-{uuid4().hex[:10]}"
    generations = [new_generation() for _ in range(3)]
    proof = Path(__file__).with_name("bed_storage.py").read_text()
    move = f"/lanes/{product}/testing/move"

    def storage(action: str) -> str:
        arguments = shlex.join([action, product, *generations])
        return on_control(f"{odoo_compose()} exec -T worker python - {arguments}", given=proof).strip()

    def serving_child() -> str:
        http_status, body = request("testing", "GET", "/rows", product=product)
        if http_status != 200:
            raise UnexpectedAnswer(f"The routed child answered {http_status} while reading its rows.")
        return body

    describe_bed_product(product, {"database": {"image": "postgres:18-alpine"}})
    try:
        child = storage("prepare")
        first_status, first = ask_and_wait(move, {"build": BUILD_A})
        assert (first_status, first["outcome"], first["data_set"]) == (200, "switched", child), first
        assert request("testing", "POST", "/rows", "child write", product=product)[0] == 201
        before = serving_child()
        assert [row["body"] for row in json.loads(before)] == ["child write"]
        storage("expose")
        with request_loop(serving_child) as visits:
            status, result = ask_and_wait(move, {"build": BUILD_B})
        assert (status, result["outcome"], result["data_set"]) == (200, "switched", child), result
        assert visits.failures == []
        assert visits.answers_in_order() == [before]
        storage("check")
        assert request("testing", "POST", "/rows", "after pruning", product=product)[0] == 201
        assert [row["body"] for row in json.loads(serving_child())] == ["child write", "after pruning"]
        print(f"{len(visits.answers)} routed HTTP reads returned the child's row across the switch and prune.")  # noqa: T201
    finally:
        on_fixture_lane(product, "testing", "lanes.retire(name, lane, witness=witness)")
        storage("clean")
        odoo_shell(f'env["launchplane.product"].search([("name", "=", {product!r})]).unlink()\nenv.cr.commit()')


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
