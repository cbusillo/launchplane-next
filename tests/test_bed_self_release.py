import json
from typing import Any

import pytest

from launchplane.steps import Outcome
from tests.bed import on_control, wait_for
from tests.test_bed_emergency import (
    DEPLOY,
    FIXTURE,
    SERVICE,
    SITE,
    control_move,
    in_site,
    pytestmark,
    read_today,
    release,
    revision_of,
    serving,
    shows_back_soon,
    write_today,
)

__all__ = ["pytestmark"]
WORDS = "written just before the update"


def last_request() -> dict[str, Any]:
    said = in_site(
        """
import json
row = env["launchplane.request"].search([("product", "=", "launchplane")], order="id desc", limit=1)
print("LAST", json.dumps([row.id, row.stands, (row.saved_answer or {}).get("outcome")]), sep="|")
"""
    )
    return dict(zip(("id", "stands", "outcome"), json.loads(said.rpartition("LAST|")[2]), strict=True))


# The service stays "activating" while it works and while it waits to start again. Stopping for a person fails at once.
def ends_by_itself() -> None:
    wait_for(lambda: on_control(f"systemctl show -P ActiveState {SERVICE}").strip() in ("inactive", "failed"), 900)
    left = on_control(f"cd {DEPLOY}/private && ls -d control-release.json control-release-files 2>/dev/null || true").split()
    # The scripts of a build that doesn't serve stay aside.
    allowed = ["control-release-files"] if last_request()["stands"] == "failed" else []
    assert left in ([], allowed), f"{left}\n{on_control(f'journalctl -u {SERVICE} -n 60 -o cat')}"


@pytest.mark.isolated_bed(shared_as="self_release")
def test_a_version_that_is_down_in_public_goes_back_by_itself_on_todays_data() -> None:
    said = []
    for name in ("steady", "before-switch", "after-switch", "later", "last"):
        seen = f"{FIXTURE}/seen-{name}"
        visit = f"curl -s --cacert {FIXTURE}/ca.pem -m 4 -H \"Accept: text/html\" -o /dev/null -w \"%{{http_code}}\" {SITE}/"
        on_control(f"systemd-run --unit=visits-{name} sh -c 'while sleep 0.25; do echo $(date +%s.%N) $({visit}); done > {seen}'")
        release(name)
        on_control(f"systemctl stop visits-{name}")
        rows = [line.split() for line in on_control(f"cat {seen}").splitlines()]
        closed = [float(at) for at, *code in rows if code != ["303"]]
        codes = sorted({code[0] if code else "" for _, *code in rows})
        said.append(f"{name} {closed[-1] - closed[0]:.1f} s closed, {codes}")
    raise RuntimeError("MEASURED " + " | ".join(said))


# The driver is killed as a restart of the server would kill it. Its service carries on, and nobody touches anything.
@pytest.mark.isolated_bed(shared_as="self_release")
@pytest.mark.parametrize(("name", "point"), [("cut-before", "before-switch"), ("cut-after", "later")])
def test_an_update_that_is_cut_off_ends_by_itself(name: str, point: str) -> None:
    earlier, before = serving(), last_request()["id"]
    write_today(f"{WORDS} {name}")
    unit = f"drill-{name}"
    on_control(
        f"systemd-run --unit={unit} --property=RemainAfterExit=yes --working-directory={FIXTURE}/source.git "
        f"python3 -m tests.emergency_watch {point} goes-on"
    )
    try:
        control_move(name)
        wait_for(lambda: on_control(f"systemctl show -P SubState {unit}").strip() in ("exited", "failed"), 600)
        killed = on_control(f"systemctl show -P Result {unit}").strip()
    finally:
        on_control(f"systemctl stop {unit} 2>/dev/null || true")
    assert killed == "success", on_control(f"journalctl -u {unit} -o cat")
    assert shows_back_soon() == (point == "before-switch")
    assert on_control(f"systemctl show -P ActiveState {SERVICE}").strip() == "activating", "The update had ended already."

    ends_by_itself()

    last = last_request()
    assert last["id"] > before
    assert (serving(), last["stands"]) in ((revision_of(name), "done"), (earlier, "failed")), last
    assert read_today() == [f"{WORDS} {name}"] * 2
