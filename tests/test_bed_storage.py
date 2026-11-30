import json
import shlex
from pathlib import Path
from uuid import uuid4

from launchplane.instance import new_generation
from tests.bed import ODOO_COMPOSE, UnexpectedAnswer, ask_and_wait, describe_bed_product, needs_test_bed, on_control, request_loop
from tests.bed_data import odoo_shell, on_fixture_lane
from tests.test_bed_data_set import BUILD_A, BUILD_B, build_pretend_product, request

pytestmark = needs_test_bed


def test_a_site_can_use_a_docker_mounted_clone_after_its_storage_helper_exits_and_its_ancestor_is_pruned() -> None:
    product = f"storage-watch-{uuid4().hex[:10]}"
    generations = [new_generation() for _ in range(3)]
    proof = Path(__file__).with_name("bed_storage.py").read_text()
    move = f"/lanes/{product}/testing/move"

    def storage(action: str) -> str:
        arguments = shlex.join([action, product, *generations])
        return on_control(f"{ODOO_COMPOSE} exec -T worker python - {arguments}", given=proof).strip()

    def serving_child() -> str:
        status, body = request("testing", "GET", "/rows", product=product)
        if status != 200:
            raise UnexpectedAnswer(f"The routed child answered {status} while reading its rows.")
        return body

    for build, version in ((BUILD_A, "a"), (BUILD_B, "b")):
        build_pretend_product(build, version)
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
