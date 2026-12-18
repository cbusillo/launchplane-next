import json
import os
import shlex
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import requests

from tests.bed import (
    LAUNCHPLANE_URL,
    TEST_WEBSITE,
    ask,
    ask_for_admission,
    clear_executor_restarts,
    executor_container,
    hold,
    launchplane_held,
    let_go,
    move_lane,
    needs_test_bed,
    odoo_compose,
    odoo_directory,
    odoo_exec,
    odoo_pid,
    odoo_shell,
    on_control,
    optional_bed_fixture,
    register_bed_website,
    request_ended,
    server_answering,
    wait_for,
    wait_until_stopped_at,
)
from tests.website_builds import WEBSITE_A, WEBSITE_B

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]

PRODUCT, LANE = TEST_WEBSITE, "website"
BUILD_A = WEBSITE_A
BUILD_B = WEBSITE_B


@pytest.fixture
def lane_on_a() -> Iterator[None]:
    register_bed_website(PRODUCT)
    original = builds_of_the_lane()
    assert move_lane(PRODUCT, LANE, BUILD_A)[0] == 200
    try:
        yield
    finally:
        assert move_lane(PRODUCT, LANE, original[0] if original else BUILD_A)[0] == 200


def builds_of_the_lane() -> list[str]:
    return [each["build"] for each in ask("/running")[1]["instances"] if (each["product"], each["lane"]) == (PRODUCT, LANE)]


def the_record_answers() -> bool:
    return ask("/requests")[0] == 200


@pytest.mark.usefixtures("lane_on_a")
def test_database_outage_refuses_a_move_and_preserves_the_serving_build() -> None:
    address = f"{LANE}.{PRODUCT}.test"
    serving = server_answering(address)
    path, body = f"/lanes/{PRODUCT}/{LANE}/move", {"build": BUILD_B}
    replay = {"Idempotency-Key": str(uuid4())}
    on_control(f"{odoo_compose()} stop db")
    try:
        refused: tuple[int, dict[str, Any]] = ask(path, body, headers=replay)
        for collection in ("/running", "/requests"):
            anonymous = requests.get(f"{LAUNCHPLANE_URL}{collection}", timeout=15, allow_redirects=False)
            assert anonymous.status_code == 503 and set(anonymous.json()) == {"error"}
            status, answer = ask(collection)
            assert status == 503 and set(answer) == {"error"}
        assert server_answering(address) == serving
    finally:
        on_control(f"{odoo_compose()} start --wait db")
    wait_for(the_record_answers, seconds=30)
    assert (refused[0], "could not be reached" in refused[1]["error"]) == (503, True), refused

    def restored_inventory() -> bool:
        result, inventory = ask("/running")
        if result == 503:
            return False
        assert result == 200, inventory
        assert [each["build"] for each in inventory["instances"] if (each["product"], each["lane"]) == (PRODUCT, LANE)] == [BUILD_A]
        return True

    wait_for(restored_inventory, seconds=30)
    status, admission = ask_for_admission(path, body, headers=replay, timeout=30)
    assert status == 202, admission
    number = admission["id"]
    moved = request_ended(number)
    assert (moved["stands"], moved["answer"]["outcome"]) == ("done", "switched"), moved
    status, admission = ask_for_admission(path, body, headers=replay, timeout=30)
    assert status == 202 and admission["id"] == number, admission


@pytest.mark.usefixtures("lane_on_a")
def test_a_frozen_control_database_never_returns_a_successful_inventory_or_queue() -> None:
    compose = odoo_compose()
    address = f"{LANE}.{PRODUCT}.test"
    original = server_answering(address)
    on_control(f"{compose} pause db")
    try:
        for path in ("/running", "/requests"):
            try:
                status, answer = ask(path, timeout=3)
            except TimeoutError:
                continue
            assert status == 503 and set(answer) == {"error"}
        assert server_answering(address) == original
    finally:
        on_control(f"{compose} unpause db")
    wait_for(the_record_answers, seconds=30)


@pytest.mark.usefixtures("lane_on_a")
def test_the_same_key_asked_twice_moves_the_lane_once_and_answers_with_the_one_request() -> None:
    key = {"Idempotency-Key": str(uuid4())}
    path = f"/lanes/{PRODUCT}/{LANE}/move"
    first_status, admitted = ask(path, {"build": BUILD_B}, headers=key)
    assert first_status == 202, admitted
    ended = request_ended(admitted["id"])
    again_status, again = ask(path, {"build": BUILD_B}, headers=key)
    other = ask(path, {"build": BUILD_A}, headers=key)
    assert (ended["stands"], ended["answer"]["outcome"]) == ("done", "switched")
    assert (again_status, again["id"]) == (202, admitted["id"])
    assert (other[0], builds_of_the_lane()) == (409, [BUILD_B]), other


@pytest.mark.skipif(not os.getenv("LAUNCHPLANE_EXECUTOR_PROOF"), reason="requires the Odoo worker probe")
@pytest.mark.usefixtures("lane_on_a")
def test_a_crash_loop_leaves_the_executor_stopped_and_the_request_explains_who_can_restart_it() -> None:
    register_bed_website(PRODUCT)
    clear_executor_restarts()
    worker = shlex.quote(executor_container())
    marker = f"{odoo_directory()}/holds/crash-worker"
    web = odoo_pid("odoo")
    try:
        with launchplane_held():
            hold("before.host.read_for_move")
            status, crashing = ask(f"/lanes/{PRODUCT}/{LANE}/move", {"build": BUILD_B})
            assert status == 202, crashing
            wait_until_stopped_at("before.host.read_for_move")
            on_control(f"touch {marker}")
            pid = odoo_pid("worker")
            assert pid > 1 and web > 1
            on_control(f"kill -KILL {pid:d}")

        def exhausted() -> bool:
            form = shlex.quote("{{.State.Status}} {{.State.ExitCode}}")
            state = on_control(f"docker inspect -f {form} {worker}").strip()
            return state == "exited 0"

        wait_for(exhausted, seconds=240)
        status, admitted = ask(f"/lanes/{PRODUCT}/{LANE}/move", {"build": BUILD_A})
        assert status == 202, admitted
        row = ask(f"/requests/{admitted['id']}")[1]
        assert row["stands"] == "waiting" and row["next_actor"] == "Control administrator"
        assert f"request {crashing['id']}" in row["wait_reason"] and row["expected_by"]
        status, given_up = ask(f"/requests/{crashing['id']}/give-up", {})
        assert (status, given_up["stands"]) == (200, "failed"), given_up
        assert ask(f"/requests/{crashing['id']}")[1]["attempts"][-1]["ended"] == "interrupted"
        assert odoo_pid("odoo") == web
    finally:
        on_control(f"rm -f {marker} && docker start {worker}")
    assert request_ended(admitted["id"])["stands"] == "done"


@pytest.mark.skipif(not os.getenv("LAUNCHPLANE_EXECUTOR_PROOF"), reason="requires the Odoo worker probe")
@pytest.mark.parametrize("action", ["cancel", "give-up"])
@pytest.mark.usefixtures("lane_on_a")
def test_a_deleted_preview_registration_does_not_wedge_a_request_that_never_changed_scratch(action: str) -> None:
    product = f"deleted-preview-{uuid4().hex[:8]}"
    register_bed_website(product)
    with launchplane_held():
        hold("before.host.read")
        status, kept = ask(f"/lanes/{product}/preview-9/move", {"build": BUILD_B})
        assert status == 202, kept
        wait_until_stopped_at("before.host.read")
        odoo_shell(f'env["launchplane.product"].search([("name", "=", {product!r})]).unlink()\nenv.cr.commit()')
        let_go()
        location = f"/requests/{kept['id']}"
        wait_for(lambda: "original product" in (ask(location)[1].get("wait_reason") or ""), seconds=30)
        assert ask(location)[1]["next_actor"] == "Control administrator"
        status, answer = ask(f"{location}/{action}", {})
        assert status == (202 if action == "cancel" else 200), answer
        assert request_ended(kept["id"])["stands"] == ("cancelled" if action == "cancel" else "failed")


def preview_restore_fixture(product: str, lane: str, generation: str, work: str) -> None:
    source = f"source-{generation}"
    data_set = f"preview-{generation}-1"
    script = f"""\
from launchplane.backup import BackupFacts
from launchplane.container_host import ContainerHost
from launchplane.instance import data_network_name, data_volume_name
from launchplane.steps import RestoreDataSet

host = ContainerHost.from_environment()
try:
    product, lane, generation = {product!r}, {lane!r}, {generation!r}
    source, data_set = {source!r}, {data_set!r}
    ordinary_pair = f"ordinary-{{generation}}"
    storage = host.lane_storage()
{work}
finally:
    host.client.close()
"""
    odoo_exec("worker", "/venv/bin/python", "-", given=script)


@pytest.mark.skipif(not os.getenv("LAUNCHPLANE_EXECUTOR_PROOF"), reason="requires the Odoo worker probe")
def test_a_deleted_preview_registration_cancels_and_removes_its_restored_pair() -> None:
    product = f"deleted-restore-{uuid4().hex[:8]}"
    lane = "preview-9"
    register_bed_website(product)
    with launchplane_held():
        hold("before.host.read")
        status, kept = ask(f"/lanes/{product}/{lane}/move", {"build": BUILD_B})
        assert status == 202, kept
        generation = kept["generation"]
        wait_until_stopped_at("before.host.read")
        try:
            preview_restore_fixture(
                product,
                lane,
                generation,
                """\
    for files in (False, True):
        host.create_data_set_volume(product, "testing", source, files, generation=generation)
    facts = BackupFacts(product=product, lane="testing", data_set=source, generation=generation,
                       build="fixture", settings_revision="fixture", files=True, registration=1)
    storage.save_preview(facts)
    snapshot = storage.testing_preview(product, 1, source)
    assert snapshot is not None
    host.restore_data_set(RestoreDataSet(snapshot, product, lane, data_set, generation))
    host.create_database(product, lane, data_set, data_network_name(data_set), data_volume_name(data_set, False),
                         "postgres:18-alpine")
    [copy] = host.read_for_move((product, lane)).data_sets
    assert copy.databases and copy.networks and copy.files
    assert storage.restore_attempts(product, lane, generation) == [data_set]
    host.create_data_set_volume(product, lane, ordinary_pair, False, generation=generation)
""",
            )
            odoo_shell(f'env["launchplane.product"].search([("name", "=", {product!r})]).unlink()\nenv.cr.commit()')
            let_go()
            location = f"/requests/{kept['id']}"
            wait_for(lambda: "original product" in (ask(location)[1].get("wait_reason") or ""), seconds=30)
            assert ask(f"{location}/cancel", {})[0] == 202
            cancelled = request_ended(kept["id"])
            assert cancelled["stands"] == "cancelled", cancelled
            assert cancelled["answer"]["data_sets_kept"] == [f"ordinary-{generation}"]
            assert any(f"preview-{generation}-" in step for step in cancelled["answer"]["put_back"])
            preview_restore_fixture(
                product,
                lane,
                generation,
                """\
    assert [pair.data_set for pair in host.read_for_move((product, lane)).data_sets] == [ordinary_pair]
    assert not storage.restore_attempts(product, lane, generation)
    assert any(pair.data_set == source for pair in host.read_for_move((product, "testing")).data_sets)
""",
            )
        finally:
            preview_restore_fixture(
                product,
                lane,
                generation,
                """\
    host.discard_restores(product, lane, generation)
    for pair in host.read_for_move((product, lane)).data_sets:
        if pair.data_set == ordinary_pair:
            host.delete_data_set(pair)
    for pair in host.read_for_move((product, "testing")).data_sets:
        if pair.data_set == source:
            host.delete_data_set(pair)
""",
            )


@pytest.mark.skipif(not os.getenv("LAUNCHPLANE_EXECUTOR_PROOF"), reason="requires the Odoo worker probe")
@pytest.mark.usefixtures("lane_on_a")
def test_give_up_fences_a_quiescent_move_but_leaves_a_lane_with_a_candidate_to_its_worker() -> None:
    path = f"/lanes/{PRODUCT}/{LANE}/move"
    address = f"{LANE}.{PRODUCT}.test"
    with launchplane_held():
        hold("fail.host.read_for_move")
        status, kept = ask(path, {"build": BUILD_B})
        assert status == 202, kept
        location = f"/requests/{kept['id']}"

        def waiting() -> bool:
            return bool(ask(location)[1].get("retry_at"))

        wait_for(waiting, seconds=30)
        before = server_answering(address)
        status, ended = ask(f"{location}/give-up", {})
        assert (status, ended["stands"]) == (200, "failed"), ended
        assert server_answering(address) == before
        let_go()

        hold("before.proxy.check_instance")
        status, kept = ask(path, {"build": BUILD_B})
        assert status == 202
        location = f"/requests/{kept['id']}"
        wait_until_stopped_at("before.proxy.check_instance")
        assert ask(f"{location}/give-up", {})[0] == 503
        assert server_answering(address) == before
        let_go()
        ended = request_ended(kept["id"])
        assert ended["stands"] == "done" and ended["release_verdict"] == "committed"
        assert ask(f"{location}/give-up", {})[0] == 409


@optional_bed_fixture(not os.getenv("LAUNCHPLANE_UPGRADE_IMAGE"), reason="requires a staged image and a pre-upgrade throwaway bed")
def test_the_offline_upgrade_retires_the_prototype_and_preserves_existing_request_and_ticket() -> None:
    candidate = os.environ["LAUNCHPLANE_UPGRADE_IMAGE"]
    assert on_control("systemctl is-active launchplane").strip() == "active"
    register_bed_website(PRODUCT)
    created = json.loads(
        odoo_shell(f"""import json
product = env["launchplane.product"].search([("name", "=", {PRODUCT!r})])
row = env["launchplane.request"].create({{"product": product.name, "product_id": product.id, "lane": "testing",
                                        "work": "moving", "build": "before", "asked_by": "old operator", "stands": "done"}})
ticket = env["helpdesk.ticket"].create({{"name": "Offline upgrade watch", "description": "Invented report",
    "team_id": product.team_id.id, "partner_id": product.client_id.id, "launchplane_request_id": row.id}})
attachment = env["ir.attachment"].create({{"name": "Upgrade witness.txt", "raw": b"offline pair witness",
                                          "res_model": "helpdesk.ticket", "res_id": ticket.id}})
env.cr.commit()
print(json.dumps([row.id, ticket.id, attachment.id, attachment.store_fname]))
""")
    )
    request, ticket, attachment, stored = created
    assert stored
    location = f"/requests/{request}"
    status, before = ask(location)
    assert status == 200
    deploy = shlex.quote(odoo_directory())
    command = shlex.join(["./upgrade-offline", candidate])
    upgrade = on_control(f"cd {deploy} && {command}")
    prefix = "Paired database and filestore backup: "
    archive = next(line.removeprefix(prefix) for line in upgrade.splitlines() if line.startswith(prefix))
    member = f"filestore/{stored}"
    check_archive = f"""from zipfile import ZipFile
with ZipFile({archive!r}) as paired:
    assert paired.read({member!r}) == b"offline pair witness"
    assert paired.getinfo("dump.sql").file_size
"""
    on_control("python3 -", given=check_archive)
    wait_for(the_record_answers, seconds=90)
    assert on_control("test ! -e /etc/systemd/system/launchplane.service && test ! -e /opt/launchplane/.venv/bin/launchplane") == ""
    assert not on_control("ss -H -lnt 'sport = :8700'").strip()
    status, after = ask(location)
    assert status == 200 and after["lane_id"]
    assert {key: after[key] for key in ("id", "generation", "asked_by", "stands", "build")} == {
        key: before[key] for key in ("id", "generation", "asked_by", "stands", "build")
    }
    evidence = odoo_shell(f"""ticket = env["helpdesk.ticket"].browse({ticket:d})
assert ticket.launchplane_request_id.id == {request:d}
assert ticket.launchplane_request_id.lane_id.name == "testing"
assert bytes(env["ir.attachment"].browse({attachment:d}).raw) == b"offline pair witness"
print("retained")
""")
    assert "retained" in evidence.splitlines()
    identity = on_control(
        f"{odoo_compose()} ps -q odoo worker | xargs -r docker inspect --format '{{{{.Image}}}} {{{{.State.Running}}}}'"
    ).splitlines()
    assert identity == [f"{candidate} true"] * 2
