import os
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest
import requests

from tests.bed import LAUNCHPLANE_URL, ask, ask_and_wait, needs_test_bed, on_scratch
from tests.bed_odoo import LEAD_FILE, UPDATING, SignedIn, describe, pull_builds, read_lane, seed, serve_recorded_git_host
from tests.recorded_git_host import LATER_RUN, RUN, build_of
from tests.test_bed_tk_update import PSQL, back_soon_seconds

pytestmark = [needs_test_bed, pytest.mark.skipif(not os.getenv("LAUNCHPLANE_SIZE_WATCH"), reason="requires the OPW-sized fixture")]
PRODUCT, LANE = "step29-watch", "testing"
ADDRESS = f"{LANE}.{PRODUCT}.test"
MOVE = f"/lanes/{PRODUCT}/{LANE}/move"


def timed_release() -> tuple[float, dict[str, Any]]:
    def release() -> dict[str, Any]:
        response = requests.post(f"{LAUNCHPLANE_URL}{MOVE}", params={"wait": 110}, json={"run": LATER_RUN}, timeout=120)
        assert response.status_code in (200, 422), response.text
        return ask(response.headers["Location"])[1]

    seconds, request = back_soon_seconds("/web/login", release, ADDRESS)
    [card] = [card for card in ask("/running")[1]["cards"] if card["title"] == f"{PRODUCT} · {LANE}"]
    [note] = [row["note"] for row in card["rows"] if row["name"] == f"Request {request['id']}"]
    result = request["answer"]
    print(f"First visitor 503 to first 200: {seconds:.2f} s. {result['outcome']}. {note}", flush=True)  # noqa: T201
    assert note and all(pill["text"] != "in maintenance" for pill in card["pills"])
    return seconds, result


def test_an_opw_sized_release_serves_the_checked_copy_and_a_failed_check_returns_the_original() -> None:
    original = read_lane(PRODUCT, LANE)
    assert original["build"] == build_of(RUN)
    witness = SignedIn(PRODUCT, LANE).witness()
    [serving] = [part for part in ask("/running")[1]["instances"] if part.get("receives_visitors_for") == ADDRESS]
    [source] = [item for item in ask("/running")[1]["data_sets"] if item["data_set"] == serving["data_set"]]
    assert source["storage_ready"]
    database = source["databases"][0]["container"]
    files = source["files"][0]
    fixture = on_scratch(f"docker volume inspect --format '{{{{.Options.device}}}}' {files}").strip()
    sizes = on_scratch(
        f"find {fixture}/invented-size-fixture -type f -printf '%s\\n' | awk '{{n++; s+=$1}} END {{printf \"%d %.0f\",n,s}}'"
    )
    assert sizes == "843024 110455322171", sizes
    database_path = on_scratch(f"docker volume inspect --format '{{{{.Options.device}}}}' {source['volumes'][0]}").strip()
    database_bytes = int(on_scratch(f"du -sb {database_path}").split()[0])
    assert 1_268_299_891 <= database_bytes < 1_400_000_000, database_bytes
    # The update turns the lead into an opportunity on the clone. Only that transaction damages the fixture attachment.
    damage = """
    create function step29_damage() returns trigger language plpgsql as $$
    begin update ir_attachment set store_fname='00/step29-missing' where name=TG_ARGV[0]; return new; end $$;
    create trigger step29_damage after update of type on crm_lead for each row
    when (new.type = 'opportunity' and old.type = 'lead') execute function step29_damage(:'filename');
    """
    sql = f"docker exec -i {database} {PSQL} --set=filename={LEAD_FILE}"
    on_scratch(sql, damage)
    try:
        refused_seconds, failed = timed_release()
        assert failed["outcome"] == "check failed" and LEAD_FILE in failed["error"], failed
        assert read_lane(PRODUCT, LANE) == original and SignedIn(PRODUCT, LANE).witness() == witness
    finally:
        on_scratch(sql, "drop trigger if exists step29_damage on crm_lead; drop function if exists step29_damage();")
    seconds, moved = timed_release()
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
