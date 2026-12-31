import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from itertools import groupby
from typing import Any

import pytest

from launchplane.steps import Outcome
from tests.bed import on_control, wait_for
from tests.test_bed_emergency import (
    DEPLOY,
    FIXTURE,
    LANE,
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
    release("m0")
    said = []
    for number, name in enumerate(("m1", "m2", "m3", "m4")):
        seen, events = f"{FIXTURE}/seen-{name}", f"{FIXTURE}/events-{name}"
        visit = f"curl -s --cacert {FIXTURE}/ca.pem -m 4 -H \"Accept: text/html\" -o /dev/null -w \"%{{http_code}}\" {SITE}/"
        on_control(f"systemd-run --unit=visits-{name} sh -c 'while sleep 0.1; do echo $(date +%s.%N) $({visit}); done > {seen}'")
        on_control(
            f"systemd-run --unit=events-{name} sh -c \"docker events --filter type=container --filter event=create "
            "--filter event=start --filter event=die --filter event=destroy "
            f"--format '{{{{.TimeNano}}}} {{{{.Action}}}} {{{{.Actor.Attributes.name}}}}' > {events}\""
        )
        release(name)
        on_control(f"systemctl stop visits-{name} events-{name}")
        rows = [line.split() for line in on_control(f"cat {seen}").splitlines()]
        closed = [float(at) for at, *code in rows if code != ["303"]]
        said.append(f"##{name} by {'new' if number % 2 == 0 else 'old'}: closed {closed[-1] - closed[0]:.1f}")
        for line in on_control(f"cat {events}").splitlines():
            at, action, *part = line.split()
            since = int(at) / 1e9 - closed[0]
            if -3 < since < closed[-1] - closed[0] + 12:
                said.append(f"{since:.1f} {action} {' '.join(part)}")
    raise RuntimeError("MEASURED\n" + "\n".join(said))


# The driver is killed as a restart of the server would kill it. Its service carries on, and nobody touches anything.
def cut_off(name: str, point: str, how: str = "goes-on") -> None:
    unit = f"drill-{name}"
    on_control(
        f"systemd-run --unit={unit} --property=RemainAfterExit=yes --working-directory={FIXTURE}/source.git "
        f"python3 -m tests.emergency_watch {point} {how}"
    )
    try:
        control_move(name)
        wait_for(lambda: on_control(f"systemctl show -P SubState {unit}").strip() in ("exited", "failed"), 600)
        killed = on_control(f"systemctl show -P Result {unit}").strip()
    finally:
        on_control(f"systemctl stop {unit} 2>/dev/null || true")
    assert killed == "success", on_control(f"journalctl -u {unit} -o cat")


@pytest.mark.isolated_bed(shared_as="self_release")
@pytest.mark.parametrize(("name", "point"), [("cut-before", "before-switch"), ("cut-after", "later")])
def test_an_update_that_is_cut_off_ends_by_itself(name: str, point: str) -> None:
    earlier, before = serving(), last_request()["id"]
    write_today(f"{WORDS} {name}")

    cut_off(name, point)
    assert shows_back_soon() == (point == "before-switch")
    assert on_control(f"systemctl show -P ActiveState {SERVICE}").strip() == "activating", "The update had ended already."

    ends_by_itself()

    last = last_request()
    assert last["id"] > before
    assert (serving(), last["stands"]) in ((revision_of(name), "done"), (earlier, "failed")), last
    assert read_today() == [f"{WORDS} {name}"] * 2


def running_parts() -> dict[str, str]:
    """When each running part of Launchplane started. A restart changes it, and a stopped part is missing."""
    said = on_control(
        f"docker ps -q --filter status=running {LANE} | xargs docker inspect --format '{{{{.Name}}}} {{{{.State.StartedAt}}}}'"
    )
    return dict(line.removeprefix("/").split() for line in said.splitlines())


def all_parts() -> set[str]:
    return set(on_control(f"docker ps -a {LANE} --format '{{{{.Names}}}}'").split())


def data_sets() -> set[str]:
    return set(on_control(f"docker volume ls -q {LANE}").split())


@contextmanager
def visitor() -> Generator[Callable[[], list[str]]]:
    """Opens the site twice a second, as a browser does."""
    answers = f"{FIXTURE}/visits"
    visit = f'curl -s --cacert {FIXTURE}/ca.pem -m 4 -H "Accept: text/html" -o /dev/null -w "%{{http_code}}\\n" {SITE}/'
    on_control(f"rm -f {answers}; systemd-run --unit=drill-visitor sh -c 'while sleep 0.5; do {visit}; done > {answers}'")
    try:
        yield lambda: on_control(f"cat {answers}").split()
    finally:
        on_control("systemctl stop drill-visitor")


@pytest.mark.isolated_bed(shared_as="self_release")
def test_an_update_cut_off_right_after_the_site_opened_stays_open_and_cleans_up() -> None:
    name = "cut-open"
    earlier, volumes, before = all_parts(), data_sets(), last_request()["id"]

    with visitor() as answers:
        cut_off(name, "opened")
        new = running_parts()
        assert revision_of(name) == serving()
        [web] = [part for part in new if part + "-background-service" in new]
        assert new.keys() >= {web, f"{web}-host-reader", f"{web}-scheduled-jobs"}
        assert all_parts() - new.keys(), "Nothing of the earlier version was left to clean up."
        # Somebody writes before the next try cleans up.
        write_today(f"{WORDS} {name}")
        ends_by_itself()
        seen = [answer for answer, _ in groupby(answers())]

    # Closed once, and never again after it opened.
    assert seen == ["303", "503", "303"]
    assert all_parts() == new.keys() and running_parts() == new
    assert earlier & new.keys() == {part for part in earlier if "-database-" in part}
    assert data_sets() == volumes
    last = last_request()
    assert last["id"] > before and (last["stands"], last["outcome"]) == ("done", Outcome.SWITCHED)
    assert serving() == revision_of(name)
    assert read_today() == [f"{WORDS} {name}"] * 2


@pytest.mark.isolated_bed(shared_as="self_release")
def test_an_opened_site_whose_door_never_answers_stops_for_a_person_and_is_told_down_from_outside() -> None:
    name = "door-gone"
    write_today(f"{WORDS} {name}")
    state = f"{FIXTURE}/outside.json"

    try:
        cut_off(name, "opened", "door-gone")
        # The check on the other server looks every 30 seconds. Its notice can't be delivered from here.
        watch = f"{FIXTURE}/source.git/src/launchplane/down_alert.py"
        look = f"SSL_CERT_FILE={FIXTURE}/ca.pem python3 {watch} {SITE}/ {state} {state}.webhook"
        on_control(f"rm -f {state}; echo https://discord.invalid/ > {state}.webhook; for look in 1 2; do {look} || true; done")
        assert json.loads(on_control(f"cat {state}"))["confirmed"] == "Down"

        # It asks for a while and then stops. It doesn't go on by itself.
        wait_for(lambda: on_control(f"systemctl show -P ActiveState {SERVICE}").strip() == "failed", 300)
        assert on_control(f"systemctl show -P ExecMainStatus {SERVICE}").strip() == "1"
        assert not shows_back_soon()
    finally:
        on_control("docker start launchplane-odoo-door-1")
    waiting = in_site(
        """
row = env["launchplane.request"].search([("product", "=", "launchplane")], order="id desc", limit=1)
print("WAITS", row.stands, row.waiting_for, row.error, sep="|")
"""
    ).rpartition("WAITS|")[2]
    assert waiting.startswith("working|Control administrator|"), waiting

    # A person asks for the same version again.
    control_move(name)
    ends_by_itself()
    assert (serving(), last_request()["stands"]) == (revision_of(name), "done")
    assert read_today() == [f"{WORDS} {name}"] * 2
