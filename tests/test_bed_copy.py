import hashlib
import shlex
from collections.abc import Iterator
from pathlib import PurePosixPath
from uuid import uuid4

import pytest

from tests.bed import (
    ask,
    crash_odoo_service,
    describe_bed_product,
    needs_test_bed,
    on_scratch,
    request_ended,
    wait_for,
)
from tests.bed_data import odoo_shell, on_fixture_lane, remove_fixture_lane
from tests.bed_odoo import (
    LEAD,
    LEAD_BYTES,
    LEAD_FILE,
    WRITTEN,
    SignedIn,
    copies_of,
    pull_builds,
    read_copy,
    read_lane,
    seed,
)
from tests.odoo_product import TK
from tests.recorded_git_host import RUN, build_of
from tests.test_bed_odoo_executor import armed_for_address, reached

pytestmark = needs_test_bed

PRODUCT, LANE = f"test-copy-{uuid4().hex[:10]}", "testing"
WEB_ADDRESS = f"{LANE}.{PRODUCT}.test"
COPY = f"/lanes/{PRODUCT}/{LANE}/copy"
ATTACHMENT = hashlib.sha256(LEAD_BYTES).hexdigest()
BACK_SOON = "503"


def site_status() -> str:
    asked = f"curl --silent --output /dev/null --write-out '%{{http_code}}' --max-time 20 --header 'Host: {WEB_ADDRESS}' http://127.0.0.1/"
    return on_scratch(asked).strip()


def started_at(container: str) -> str:
    return on_scratch(f"docker inspect --format '{{{{.State.StartedAt}}}}' {container}").strip()


def mounted_filesystem(volume: str) -> str:
    device = on_scratch(f"""docker volume inspect -f '{{{{index .Options "device"}}}}' {shlex.quote(volume)}""").strip()
    directory = shlex.quote(str(PurePosixPath(device).parent))
    return on_scratch(f"findmnt -n -o SOURCE --mountpoint {directory}").strip()


def clone_identity(source_volume: str, clone_volume: str, generation: str) -> list[str]:
    source = mounted_filesystem(source_volume)
    clone = mounted_filesystem(clone_volume)
    origin = on_scratch(f"zfs get -H -o value origin {shlex.quote(clone)}").strip()
    assert origin == f"{source}@{generation}"
    return on_scratch(f"zfs get -Hp -o value guid {shlex.quote(clone)} {shlex.quote(origin)}").splitlines()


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


# One seeded lane of TK, serving, with the invented lead and its attachment written through Odoo at its web address.
@pytest.fixture(scope="module")
def lane() -> Iterator[None]:
    pull_builds()
    describe_bed_product(PRODUCT, TK.model_dump(mode="json"))
    prepare = f"""target = LaneBuild(product=name, lane=lane, build={build_of(RUN)!r}, published=True)
print(lanes.move(target, generation, 1, witness).outcome.value)"""
    try:
        assert on_fixture_lane(PRODUCT, LANE, prepare).strip().endswith("check failed")
        seed(PRODUCT, LANE)
        assert on_fixture_lane(PRODUCT, LANE, prepare).strip().endswith("switched")
        SignedIn(PRODUCT, LANE).make_lead()
        yield
    finally:
        remove_fixture_lane(PRODUCT, LANE)
        odoo_shell(f'env["launchplane.product"].search([("name", "=", {PRODUCT!r})]).unlink()\nenv.cr.commit()')


def test_a_whole_copy_holds_the_lead_and_its_bytes_in_volumes_of_its_own_and_the_same_instance_serves_and_takes_a_write(
    lane: None,
) -> None:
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
    [judged] = [each for each in ask("/running")[1]["lanes"] if each["product"] == PRODUCT]
    assert (judged["condition"], judged["findings"]) == ("good", [])


def test_a_lost_clone_reply_reuses_the_whole_copy_and_never_freezes_the_original_twice(lane: None) -> None:
    serving = read_lane(PRODUCT, LANE)
    with armed_for_address("after-CloneDataSet", WEB_ADDRESS), armed_for_address("after-resume", WEB_ADDRESS):
        key = {"Idempotency-Key": str(uuid4())}
        status, kept = ask(COPY, {}, headers=key)
        assert status == 202, kept
        reached("after-CloneDataSet")
        duplicate_status, duplicate = ask(COPY, {}, headers={"Idempotency-Key": str(uuid4())})
        assert (duplicate_status, duplicate["id"]) == (202, kept["id"])
        [clone] = [each for each in copies_of(PRODUCT, LANE) if each["generation"] == kept["generation"]]
        assert site_status() == BACK_SOON and clone["storage_ready"]
        source_volume = serving["volumes"].split(",")[0]
        identities = clone_identity(source_volume, clone["volumes"][0], kept["generation"])
        assert len(set(identities)) == 2
        source = f"{PRODUCT}-{LANE}-database-{clone['copy_of']}"
        assert on_scratch(f"docker inspect -f '{{{{.State.Status}}}} {{{{.State.ExitCode}}}}' {source}").strip() == "exited 0"
        assert on_scratch(f"docker inspect -f '{{{{.State.Status}}}}' {serving['instance']}").strip() == "exited"
        crash_odoo_service("worker")
        reached("after-resume")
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
    assert clone_identity(source_volume, left["volumes"][0], kept["generation"]) == identities


def test_an_unlabelled_writer_on_the_filestore_refuses_the_whole_copy_and_the_original_serves_again(lane: None) -> None:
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
