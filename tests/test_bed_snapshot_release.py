import os
from typing import Any

import pytest

from tests.bed import ask, ask_and_wait, needs_test_bed, on_scratch
from tests.bed_odoo import LEAD_FILE, SignedIn, read_lane
from tests.recorded_git_host import LATER_RUN, RUN, build_of
from tests.test_bed_tk_update import PSQL, back_soon_seconds

pytestmark = [needs_test_bed, pytest.mark.skipif(not os.getenv("LAUNCHPLANE_SIZE_WATCH"), reason="requires the OPW-sized fixture")]
PRODUCT, LANE = "step29-watch", "testing"
ADDRESS = f"{LANE}.{PRODUCT}.test"
MOVE = f"/lanes/{PRODUCT}/{LANE}/move"


def timed_release() -> tuple[float, dict[str, Any]]:
    seconds, (_, result) = back_soon_seconds("/web/login", lambda: ask_and_wait(MOVE, {"run": LATER_RUN}, 120), ADDRESS)
    [card] = [card for card in ask("/running")[1]["cards"] if card["title"] == f"{PRODUCT} · {LANE}"]
    notes = [row["note"] for row in card["rows"] if row["name"].startswith("Request ")]
    print(f"First visitor 503 to first 200: {seconds:.2f} s. {result['outcome']}. {notes}", flush=True)  # noqa: T201
    assert notes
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
