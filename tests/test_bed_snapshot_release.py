import os
import re
import shlex
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import requests

from launchplane.proxy import FROM_ROUTES_FILE, PROXY_NAME, instance_url
from launchplane.storage import Storage
from tests.bed import SCRATCH_ADDRESS, ask, ask_and_wait, needs_test_bed, on_control, on_scratch, request_ended, wait_for
from tests.bed_odoo import LEAD_FILE, UPDATING, SignedIn, describe, pull_builds, read_lane, seed, serve_recorded_git_host
from tests.observe_release import access_records, outage
from tests.recorded_git_host import LATER_RUN, RUN, build_of
from tests.test_bed_tk_update import PSQL

pytestmark = [needs_test_bed, pytest.mark.skipif(not os.getenv("LAUNCHPLANE_SIZE_WATCH"), reason="requires the OPW-sized fixture")]
PRODUCT, LANE = "step29-watch", "testing"
ADDRESS = f"{LANE}.{PRODUCT}.test"
MOVE = f"/lanes/{PRODUCT}/{LANE}/move"


def damage_clone(source: str, generation: str, attachment: str) -> None:
    assert re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{40}", attachment), attachment
    root, _, _ = source.rpartition("/")
    storage = Storage(root, lambda *args: on_scratch(shlex.join(args)))
    snapshot = f"{source}@{generation}"

    def damage_if_mounted() -> bool:
        clones = [item for item in storage.inventory().values() if item.origin == snapshot]
        if not clones:
            return False
        [clone] = clones
        assert clone.birth == generation and clone.owner == f"{PRODUCT}/{LANE}"
        name = clone.name.removeprefix(root + "/")
        if clone.mounted != "yes":
            return False
        assert clone.path == str(storage.directory(name))
        file = storage.directory(name) / "files/filestore/app" / attachment
        assert on_scratch(shlex.join(["findmnt", "-n", "-o", "SOURCE", "-T", str(file)])).strip() == clone.name
        on_scratch(shlex.join(["rm", "--", str(file)]))
        return True

    wait_for(damage_if_mounted, seconds=90)


def records_since(start: int) -> list[dict[str, Any]]:
    return access_records(on_scratch(f"docker logs --since {start:d} {PROXY_NAME}"))


def visit(session: requests.Session) -> int:
    return session.get(
        f"{instance_url(SCRATCH_ADDRESS)}/web/login", headers={"Host": ADDRESS}, timeout=15, allow_redirects=False
    ).status_code


def drive_visitors(start: int, generation: str) -> None:
    with requests.Session() as session:

        def returned() -> bool:
            return visit(session) == 200 and any(
                row["ServiceName"] == generation + FROM_ROUTES_FILE and row["DownstreamStatus"] == 200
                for row in records_since(start)
                if row.get("RouterName") == ADDRESS + FROM_ROUTES_FILE
            )

        wait_for(returned, seconds=120)


def timed_release(source: str, attachment: str = "") -> tuple[float, dict[str, Any]]:
    start = int(on_scratch("date +%s")) - 1
    with requests.Session() as session:
        assert visit(session) == 200
    baseline = [
        r for r in records_since(start) if r.get("RouterName") == ADDRESS + FROM_ROUTES_FILE and r["DownstreamStatus"] == 200
    ]
    assert baseline, "Enable the watch proxy's JSON access log before starting the size watch."
    status, queued = ask(MOVE, {"run": LATER_RUN})
    assert status == 202, queued
    generation = queued["generation"]
    with ThreadPoolExecutor(max_workers=1) as visitors:
        traffic = visitors.submit(drive_visitors, start, generation)
        if attachment:
            damage_clone(source, generation, attachment)
        traffic.result()
    request = request_ended(queued["id"])
    result = request["answer"]
    assert request["generation"] == generation
    records = records_since(start)
    assert baseline[-1] in records, "The proxy log no longer covers the start of the watch."
    seconds = outage(records, ADDRESS, generation, instance_url(result["container_receiving_visitors"]))
    [card] = [card for card in ask("/running")[1]["cards"] if card["title"] == f"{PRODUCT} · {LANE}"]
    [note] = [row["note"] for row in card["rows"] if row["name"] == f"Request {request['id']}"]
    print(f"First visitor 503 to first 200: {seconds:.2f} s. {result['outcome']}. {note}", flush=True)  # noqa: T201
    assert note and all(pill["text"] != "in maintenance" for pill in card["pills"])
    return seconds, result


def test_an_opw_sized_release_serves_the_checked_copy_and_a_failed_check_returns_the_original() -> None:
    on_control(
        "cd /opt/launchplane && set -a && . /etc/launchplane/bed.env && set +a && "
        "export LAUNCHPLANE_CONTAINER_HOST_CREDENTIALS=/var/lib/launchplane/tls && "
        "exec runuser -u launchplane --preserve-environment -- .venv/bin/python -m tests.bed_watch_proxy"
    )
    original = read_lane(PRODUCT, LANE)
    assert original["build"] == build_of(RUN)
    witness = SignedIn(PRODUCT, LANE).witness()
    [serving] = [part for part in ask("/running")[1]["instances"] if part.get("receives_visitors_for") == ADDRESS]
    [source] = [item for item in ask("/running")[1]["data_sets"] if item["data_set"] == serving["data_set"]]
    assert source["storage_ready"]
    files = source["files"][0]
    fixture = on_scratch(f"docker volume inspect --format '{{{{.Options.device}}}}' {files}").strip()
    sizes = on_scratch(
        f"find {fixture}/invented-size-fixture -type f -printf '%s\\n' | awk '{{n++; s+=$1}} END {{printf \"%d %.0f\",n,s}}'"
    )
    assert sizes == "843024 110455322171", sizes
    database_path = on_scratch(f"docker volume inspect --format '{{{{.Options.device}}}}' {source['volumes'][0]}").strip()
    database_bytes = int(on_scratch(f"du -sb {database_path}").split()[0])
    assert 1_268_299_891 <= database_bytes < 1_400_000_000, database_bytes
    filesystem = on_scratch(shlex.join(["findmnt", "-n", "-o", "SOURCE", "-T", fixture])).strip()
    refused_seconds, failed = timed_release(filesystem, SignedIn(PRODUCT, LANE).stored_as())
    assert failed["outcome"] == "check failed" and LEAD_FILE in failed["error"], failed
    assert read_lane(PRODUCT, LANE) == original and SignedIn(PRODUCT, LANE).witness() == witness
    seconds, moved = timed_release(filesystem)
    after = read_lane(PRODUCT, LANE)
    assert moved["outcome"] == "switched" and after["build"] == build_of(LATER_RUN)
    assert SignedIn(PRODUCT, LANE).witness() == witness | {"type": "opportunity"}
    print(f"Failed candidate returned the original in {refused_seconds:.2f} s; new build served in {seconds:.2f} s.")  # noqa: T201
    assert seconds <= 30


def prepare(size_table: Path) -> None:
    running = ask("/running")[1]
    if any(part["product"] == PRODUCT for part in [*running["instances"], *running["data_sets"]]):
        raise ValueError(f"{PRODUCT} already has data on this bed. Use an empty watch lane.")
    pull_builds()
    serve_recorded_git_host()
    describe(PRODUCT)
    ask_and_wait(MOVE, {"run": RUN})
    seed(PRODUCT, LANE)
    status, moved = ask_and_wait(MOVE, {"run": RUN})
    assert status == 200 and moved["outcome"] == "switched", moved
    SignedIn(PRODUCT, LANE).make_lead()
    describe(PRODUCT, UPDATING)
    [source] = [part for part in ask("/running")[1]["data_sets"] if part["product"] == PRODUCT]
    assert source["storage_ready"]
    database = source["databases"][0]["container"]
    sql = f"docker exec -i {database} {PSQL}"
    on_scratch(sql, "create unlogged table step29_padding (n bigint, payload text)")
    db_path, files_path = (
        on_scratch(f"docker volume inspect --format '{{{{.Options.device}}}}' {volume}").strip()
        for volume in (source["volumes"][0], source["files"][0])
    )
    while (missing := 1_268_299_891 - int(on_scratch(f"du -sb {shlex.quote(db_path)}").split()[0])) > 0:
        rows = max(256, int(missing / 1171 * 0.99))
        on_scratch(
            f"{sql} --set=rows={rows:d}",
            "insert into step29_padding select g, repeat(md5(g::text),32) from generate_series(1, :rows) g; checkpoint;",
        )
    script = Path(__file__).with_name("fill_snapshot_watch.py").read_text()
    on_scratch(shlex.join(["python3", "-c", script, f"{files_path}/invented-size-fixture"]), given=size_table.read_text())


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
