import hashlib
import json
import shlex
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from tests.bed import (
    CHECKPOINT_READ_ERRORS,
    CheckpointTimeout,
    ask,
    ask_and_wait,
    checkpoint_failure,
    crash_odoo_service,
    describe_bed_product,
    event_timeline,
    needs_test_bed,
    odoo_directory,
    odoo_shell,
    on_control,
    on_scratch,
    read_product_running,
    request_ended,
    wait_for,
    wait_for_checkpoint,
)
from tests.bed_data import remove_fixture_lane
from tests.bed_odoo import (
    LEAD,
    LEAD_BYTES,
    LEAD_FILE,
    WRITTEN,
    SignedIn,
    copies_of,
    publisher_directory,
    read_copy,
    read_lane,
    seed,
    serve_recorded_git_host,
    stop_recorded_git_host,
)
from tests.odoo_product import TK
from tests.recorded_git_host import REPOSITORY, WORKFLOW
from tests.test_bed_odoo_executor import armed_for_address, point_reached, reached

pytestmark = [needs_test_bed, pytest.mark.usefixtures("storage_worker")]

PRODUCT, LANE = f"test-copy-{uuid4().hex[:10]}", "testing"
WEB_ADDRESS = f"{LANE}.{PRODUCT}.test"
UPDATE_IMAGE = f"{PRODUCT}:update"
SOURCE_IMAGE = f"{PRODUCT}:source"
LOCAL_ADDON = "lp_copy_update"
SEED_MODULES = ["crm", LOCAL_ADDON]
ADDON_ROOTS = ["/opt/launchplane/addons", "/odoo/addons", "/odoo/odoo/addons"]
COPY = f"/lanes/{PRODUCT}/{LANE}/copy"
ATTACHMENT = hashlib.sha256(LEAD_BYTES).hexdigest()
BACK_SOON = "503"
FULL_COPY_CHECKPOINT_SECONDS = 75


def site_status() -> str:
    asked = (
        "curl --insecure --silent --output /dev/null --write-out '%{http_code}' --max-time 20 "
        f"--header 'Host: {WEB_ADDRESS}' https://127.0.0.1/web/login"
    )
    return on_scratch(asked).strip()


def started_at(container: str) -> str:
    return on_scratch(f"docker inspect --format '{{{{.State.StartedAt}}}}' {container}").strip()


def clone_identity(source_volume: str, clone_volume: str) -> list[str]:
    volumes = shlex.join((source_volume, clone_volume))
    paths = on_scratch("""docker volume inspect -f '{{index .Options "device"}}' """ + volumes).splitlines()
    assert len(paths) == 2
    return [on_scratch(f"stat -c '%d:%i' {shlex.quote(path)}").strip() for path in paths]


def write_clone(database: str, files: str) -> None:
    command = shlex.join(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "-v",
            f"{database}:/var/lib/postgresql",
            "-v",
            f"{files}:/files",
            "-e",
            f"LEAD={LEAD}",
            "-e",
            f"FILE={LEAD_FILE}",
            "postgres:18-alpine",
            "sh",
            "-se",
        ]
    )
    on_scratch(
        command,
        given="""su postgres -c 'pg_ctl -w -s -l /tmp/db-log start'
trap "su postgres -c 'pg_ctl -w -s -m fast stop'" EXIT
stored=$(psql -XqAt --set ON_ERROR_STOP=1 -U postgres -d app -v lead="$LEAD" -v file="$FILE" <<'SQL'
UPDATE crm_lead SET type = 'opportunity' WHERE name = :'lead';
SELECT store_fname FROM ir_attachment WHERE name = :'file';
SQL
)
test -f "/files/filestore/app/$stored"
printf %s changed > "/files/filestore/app/$stored"
""",
    )


@pytest.fixture(scope="module")
def lane() -> Iterator[None]:
    dockerfile = Path(__file__).resolve().parents[1] / "deploy/odoo/Dockerfile"
    reference = next(line.split()[1] for line in dockerfile.read_text().splitlines() if line.startswith("FROM "))
    tagged, digest = reference.split("@")
    base = f"{tagged.rsplit(':', 1)[0]}@{digest}"
    on_scratch(f"docker image inspect {base} >/dev/null 2>&1 || docker pull -q {base}")
    module = f"/opt/launchplane/addons/{LOCAL_ADDON}"
    manifest = {"name": "Copy update fixture", "version": "1.0", "depends": ["crm"], "license": "LGPL-3"}
    on_scratch(
        f"docker build -q --network none -t {SOURCE_IMAGE} -",
        given=f"FROM {base}\nUSER root\nRUN mkdir -p {module} && touch {module}/__init__.py "
        f"&& printf '%s' {shlex.quote(repr(manifest))} > {module}/__manifest__.py\nUSER ubuntu\n",
    )
    image = SOURCE_IMAGE.partition(":")[0]
    build = f"{image}@{on_scratch(f'docker image inspect -f {{{{.Id}}}} {SOURCE_IMAGE}').strip()}"
    description = TK.model_dump(mode="json")
    description["odoo"].update(image=image, modules=SEED_MODULES, addons_path=ADDON_ROOTS)
    describe_bed_product(PRODUCT, description)
    folder = shlex.quote(publisher_directory())
    publication = {"run": 1}
    move = f"/lanes/{PRODUCT}/{LANE}/move"
    try:
        on_control(f"mkdir -p {folder} && cat > {folder}/builds.json", given=json.dumps({publication["run"]: build}))
        serve_recorded_git_host()
        try:
            status, refused = ask_and_wait(move, publication)
            assert (status, refused["outcome"]) == (422, "check failed"), refused
            seed(PRODUCT, LANE, SEED_MODULES, build=build)
            status, moved = ask_and_wait(move, publication)
            assert (status, moved["outcome"], moved["build"]) == (200, "switched", build), moved
        finally:
            stop_recorded_git_host()
            on_control(f"rm -f {folder}/builds.json")
        SignedIn(PRODUCT, LANE).make_lead()
        yield
    finally:
        remove_fixture_lane(PRODUCT, LANE)
        on_scratch(f"if docker image inspect {UPDATE_IMAGE} >/dev/null 2>&1; then docker image rm {UPDATE_IMAGE}; fi")
        on_scratch(f"docker image rm {SOURCE_IMAGE}")
        odoo_shell(f'env["launchplane.product"].search([("name", "=", {PRODUCT!r})]).unlink()\nenv.cr.commit()')


@pytest.mark.usefixtures("lane")
def test_a_whole_copy_holds_the_lead_and_its_bytes_in_volumes_of_its_own_and_the_same_instance_serves_and_takes_a_write() -> None:
    serving = read_lane(PRODUCT, LANE)
    status, admitted = ask(COPY, {})
    assert status == 202, admitted
    finished = request_ended(admitted["id"])
    answer = finished["answer"]
    assert (finished["stands"], answer["outcome"], answer["container_receiving_visitors"]) == ("done", "copied", serving["instance"])
    [copy] = [each for each in copies_of(PRODUCT, LANE) if each["data_set"] == answer["copied_to"]]
    in_the_copy = read_copy(copy)
    assert (in_the_copy["lead"], in_the_copy["attachment"]) == ("lead", ATTACHMENT) == (serving["lead"], serving["attachment"])
    assert len(in_the_copy["volumes"].split(",")) == 2
    assert not set(in_the_copy["volumes"].split(",")) & set(serving["volumes"].split(","))
    assert (copy["storage_ready"], copy["networks"], copy["databases"]) == (True, [], [])
    write_clone(copy["volumes"][0], copy["files"][0])
    written = read_copy(copy)
    assert (written["lead"], written["attachment"]) == ("opportunity", hashlib.sha256(b"changed").hexdigest())
    assert read_lane(PRODUCT, LANE) == serving
    SignedIn(PRODUCT, LANE).write("after the whole copy")
    assert read_lane(PRODUCT, LANE)["written"].split(",")[-1] == f"{WRITTEN}after the whole copy"
    lines = [event["did"] for event in finished["events"]]
    assert not [each for each in lines if each.startswith(("switch ", "remove the login", "make the login"))], lines
    [judged] = [each for each in read_product_running(PRODUCT)["lanes"] if each["lane"] == LANE]
    assert (judged["condition"], judged["findings"]) == ("good", []), judged["findings"]


@pytest.mark.usefixtures("lane")
def test_a_lost_clone_reply_reuses_the_whole_copy_and_never_freezes_the_original_twice() -> None:
    serving = read_lane(PRODUCT, LANE)
    with armed_for_address("after-CloneDataSet", WEB_ADDRESS), armed_for_address("after-resume", WEB_ADDRESS):
        key = {"Idempotency-Key": str(uuid4())}
        status, kept = ask(COPY, {}, headers=key)
        assert status == 202, kept
        reached("after-CloneDataSet", seconds=FULL_COPY_CHECKPOINT_SECONDS, request=kept["id"])
        duplicate_status, duplicate = ask(COPY, {}, headers={"Idempotency-Key": str(uuid4())})
        assert (duplicate_status, duplicate["id"]) == (202, kept["id"])
        [clone] = [each for each in copies_of(PRODUCT, LANE) if each["generation"] == kept["generation"]]
        assert site_status() == BACK_SOON and clone["storage_ready"]
        source_volume = serving["volumes"].split(",")[0]
        identities = clone_identity(source_volume, clone["volumes"][0])
        assert len(set(identities)) == 2
        source = f"{PRODUCT}-{LANE}-database-{clone['copy_of']}"
        assert on_scratch(f"docker inspect -f '{{{{.State.Status}}}} {{{{.State.ExitCode}}}}' {source}").strip() == "exited 0"
        assert on_scratch(f"docker inspect -f '{{{{.State.Status}}}}' {serving['instance']}").strip() == "exited"
        crash_odoo_service("worker")
        reached("after-resume", request=kept["id"])
        wait_for(lambda: site_status() == "200", seconds=30)
        assert read_lane(PRODUCT, LANE) == serving
        SignedIn(PRODUCT, LANE).write("after the kill")
        started = started_at(serving["instance"])
        crash_odoo_service("worker")
        ended = request_ended(kept["id"])
    assert (ended["stands"], ended["answer"]["outcome"], ended["answer"]["copied_to"]) == ("done", "copied", clone["data_set"])
    replay_status, replay = ask(COPY, {}, headers=key)
    assert (replay_status, replay["id"]) == (202, ended["id"])
    after = read_lane(PRODUCT, LANE)
    assert (after["instance"], after["build"], after["volumes"]) == (serving["instance"], serving["build"], serving["volumes"])
    assert (after["lead"], after["attachment"], after["written"].split(",")[-1]) == ("lead", ATTACHMENT, f"{WRITTEN}after the kill")
    assert started_at(serving["instance"]) == started
    [left] = [each for each in copies_of(PRODUCT, LANE) if each["data_set"] == clone["data_set"]]
    assert left["storage_ready"] and not left["databases"]
    assert clone_identity(source_volume, left["volumes"][0]) == identities


@pytest.mark.usefixtures("lane")
def test_an_unlabelled_writer_on_the_filestore_refuses_the_whole_copy_and_the_original_serves_again() -> None:
    serving = read_lane(PRODUCT, LANE)
    _, files = serving["volumes"].split(",")
    writer = f"{PRODUCT}-writer"
    on_scratch(f"docker run -d --name {writer} --network none -v {files}:/files busybox:1.37 sleep 300")
    try:
        status, asked = ask(COPY, {})
        assert status == 202, asked
        result = request_ended(asked["id"])
        assert (result["stands"], result["answer"]["outcome"]) == ("failed", "not copied"), result
        assert writer in result["answer"]["error"]
        [unused] = [copy for copy in copies_of(PRODUCT, LANE) if copy["generation"] == asked["generation"]]
        assert not unused["storage_ready"] and not unused["databases"]
        assert read_lane(PRODUCT, LANE) == serving
    finally:
        on_scratch(f"docker rm -f {writer}")


def lose_next_inventory(holds: ExitStack, data_set: str) -> None:
    target = f"{WEB_ADDRESS}/{data_set}"
    holds.enter_context(armed_for_address("lose-inventory", target))
    holds.enter_context(armed_for_address("reread-inventory", target))


def assert_waiting_for_inventory(number: int) -> None:
    reached("lose-inventory", request=number)
    detail = f"/requests/{number}"
    wait_for_checkpoint(
        "reread-inventory or request no longer working",
        lambda: point_reached("reread-inventory") or ask(detail)[1]["stands"] != "working",
        120,
        request=number,
    )
    pending = ask(detail)[1]
    assert pending["stands"] == "working", (pending["stands"], pending["answer"])
    assert point_reached("reread-inventory")


@pytest.mark.usefixtures("lane")
def test_losing_the_final_inventory_reply_rechecks_the_existing_clone() -> None:
    started = datetime.now(UTC)
    with armed_for_address("trace-steps", WEB_ADDRESS), ExitStack() as observation, ExitStack() as holds:
        with armed_for_address("after-resume", WEB_ADDRESS):
            status, asked = ask(COPY, {})
            assert status == 202, asked
            observation.enter_context(follow_timed_out_request(asked["id"], started))
            reached("after-resume", seconds=FULL_COPY_CHECKPOINT_SECONDS, request=asked["id"])
            wait_for(lambda: site_status() == "200", seconds=30)
            [mounted] = [copy for copy in copies_of(PRODUCT, LANE) if copy["generation"] == asked["generation"]]
            assert mounted["storage_ready"]
            lose_next_inventory(holds, mounted["data_set"])
        assert_waiting_for_inventory(asked["id"])
    ended = request_ended(asked["id"])
    print(event_timeline(ended))  # noqa: T201
    [clone] = [copy for copy in copies_of(PRODUCT, LANE) if copy["generation"] == asked["generation"]]
    assert (ended["stands"], ended["answer"]["outcome"], ended["answer"]["copied_to"]) == ("done", "copied", clone["data_set"])


@contextmanager
def follow_timed_out_request(number: int, started: datetime) -> Generator[None]:
    try:
        yield
    except CheckpointTimeout as error:
        try:
            request_ended(number, seconds=150)
        except AssertionError as unavailable:
            error.add_note(f"Could not observe completion after releasing the test holds: {unavailable}")
        except CHECKPOINT_READ_ERRORS as unavailable:
            error.add_note(f"Could not observe the request after releasing the test holds: {type(unavailable).__name__}")
        error.add_note("After releasing the test holds:")
        checkpoint_failure(error, number, started)
        raise


@pytest.mark.usefixtures("lane")
def test_updating_move_rereads_the_clone_after_its_network_exists_and_before_its_database_starts() -> None:
    serving = read_lane(PRODUCT, LANE)
    on_scratch(f"docker build -q --network none -t {UPDATE_IMAGE} -", given=f"FROM {SOURCE_IMAGE}\nLABEL launchplane.test=update\n")
    digest = on_scratch(f"docker image inspect -f '{{{{.Id}}}}' {UPDATE_IMAGE}").strip()
    image = UPDATE_IMAGE.partition(":")[0]
    candidate = f"{image}@{digest}"
    description = TK.model_dump(mode="json")
    description["odoo"].update(
        image=image,
        repository=REPOSITORY,
        workflow=WORKFLOW,
        modules=SEED_MODULES,
        addons_path=ADDON_ROOTS,
    )
    describe_bed_product(PRODUCT, description)
    folder = shlex.quote(publisher_directory())
    fixture_run = 1
    on_control(f"mkdir -p {folder} && cat > {folder}/builds.json", given=json.dumps({fixture_run: candidate}))
    serve_recorded_git_host()
    started = datetime.now(UTC)
    try:
        with (
            armed_for_address("trace-steps", WEB_ADDRESS),
            ExitStack() as observation,
            ExitStack() as after_update,
            armed_for_address("after-Update", WEB_ADDRESS),
        ):
            with ExitStack() as before_database, armed_for_address("after-CreateDataSetNetwork", WEB_ADDRESS):
                status, asked = ask(f"/lanes/{PRODUCT}/{LANE}/move", {"run": fixture_run})
                assert status == 202 and asked["build"] == candidate
                observation.enter_context(follow_timed_out_request(asked["id"], started))
                reached("after-CreateDataSetNetwork", seconds=FULL_COPY_CHECKPOINT_SECONDS, request=asked["id"])
                [clone] = [pair for pair in copies_of(PRODUCT, LANE) if pair["generation"] == asked["generation"]]
                assert len(clone["networks"]) == 1 and clone["databases"] == [] and clone["storage_ready"]
                lose_next_inventory(before_database, clone["data_set"])
                on_control(f"rm -f {shlex.quote(odoo_directory() + '/holds/after-CreateDataSetNetwork.reached')}")
                assert_waiting_for_inventory(asked["id"])
                assert site_status() == BACK_SOON
                [waiting] = [pair for pair in copies_of(PRODUCT, LANE) if pair["generation"] == asked["generation"]]
                assert (waiting["data_set"], waiting["databases"]) == (clone["data_set"], [])
            reached("after-Update", seconds=180, request=asked["id"])
            lose_next_inventory(after_update, clone["data_set"])
            on_control(f"rm -f {shlex.quote(odoo_directory() + '/holds/after-Update.reached')}")
            assert_waiting_for_inventory(asked["id"])
    finally:
        stop_recorded_git_host()
        on_control(f"rm -f {folder}/builds.json")
    ended = request_ended(asked["id"], seconds=240)
    print(event_timeline(ended))  # noqa: T201
    assert ended["stands"] == "done", ended
    assert (ended["answer"]["outcome"], ended["answer"]["data_set"]) == ("switched", clone["copy_of"])
    starts = [event["command"] for event in ended["events"] if event["command"] and event["command"]["verb"] == "start"]
    assert len([cmd for cmd in starts if cmd["container"].endswith("-update")]) == 1
    after = read_lane(PRODUCT, LANE)
    assert (after["build"], after["lead"], after["attachment"]) == (candidate, serving["lead"], serving["attachment"])
    assert after["volumes"] == serving["volumes"]
    print(f"Request {asked['id']} reread clone {clone['data_set']} before database creation and switched after one update.")  # noqa: T201
