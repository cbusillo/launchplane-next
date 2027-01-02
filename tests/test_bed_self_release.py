import json
import shlex
from collections.abc import Callable, Generator
from contextlib import contextmanager
from itertools import groupby
from typing import Any

import pytest

from launchplane.steps import Outcome
from tests.bed import on_control, wait_for
from tests.bed_old_database import has_file_room, make_old_server, server_id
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
ALERTS = "https://discord.com/api/webhooks/0/invented-alerts"
REPOSITORY = "127.0.0.1:5000/launchplane"


def last_request() -> dict[str, Any]:
    said = in_site(
        """
import json
row = env["launchplane.request"].search([("product", "=", "launchplane")], order="id desc", limit=1)
print("LAST", json.dumps([row.id, row.stands, (row.saved_answer or {}).get("outcome")]), sep="|")
"""
    )
    return dict(zip(("id", "stands", "outcome"), json.loads(said.rpartition("LAST|")[2]), strict=True))


# Only the worker has the root key, so only it can open what the list holds.
def opened_alerts() -> str:
    worker = on_control(
        f"docker ps -q {LANE} --filter label=launchplane.part=background-service --filter name=background-service"
    ).strip()
    script = """
from odoo.addons.launchplane.keys import open_own
key = env["launchplane.key"].search([("product_id", "=", False), ("field_name", "=", "alerts")])
print("OPENED", open_own(env.registry, "alerts") if key.value_ids else "", sep="|")
"""
    return (
        on_control(f"docker exec -i {worker} /odoo/odoo-bin shell --no-http --log-level=error", given=script)
        .rpartition("OPENED|")[2]
        .strip()
    )


# The service stays "activating" while it works and while it waits to start again. Stopping for a person fails at once.
def ends_by_itself() -> None:
    wait_for(lambda: on_control(f"systemctl show -P ActiveState {SERVICE}").strip() in ("inactive", "failed"), 900)
    left = on_control(f"cd {DEPLOY}/private && ls -d control-release.json control-release-files 2>/dev/null || true").split()
    # The scripts of a build that doesn't serve stay aside.
    allowed = ["control-release-files"] if last_request()["stands"] == "failed" else []
    assert left in ([], allowed), f"{left}\n{on_control(f'journalctl -u {SERVICE} -n 60 -o cat')}"


# The cases after this failed update belong on its server, so a new group of them starts with it too.
@pytest.mark.parametrize(
    "group",
    [pytest.param(group, marks=pytest.mark.isolated_bed(shared_as=group)) for group in ("self_release", "own_proxy")],
)
@pytest.mark.usefixtures("group")
def test_a_version_that_is_down_in_public_goes_back_by_itself_on_todays_data() -> None:
    alerts = f"{DEPLOY}/private/alerts/discord-webhook"
    on_control(f"mkdir -p $(dirname {alerts}) && printf {ALERTS} > {alerts} && chmod -R a+rX $(dirname {alerts})")
    release("steady")
    wait_for(lambda: opened_alerts() == ALERTS, 90)
    # From here on the list holds the key, and its file no longer counts.
    on_control(f"printf invented-later-file > {alerts}")
    database = on_control(f"docker ps {LANE} --filter label=launchplane.part=database --format '{{{{.Names}}}}'").strip()
    old_server = make_old_server(on_control, database)
    write_today(WORDS)
    before = last_request()["id"]

    control_move("down-in-public")
    ends_by_itself()

    last = last_request()
    assert last["id"] > before
    # It had really switched. A build that fails behind Back soon ends another way.
    assert (last["stands"], last["outcome"]) == ("failed", Outcome.PUBLIC_CHECK_FAILED)
    assert serving() == revision_of("steady")
    # The earlier version goes on with the data as the update left it. Older data never comes back.
    assert read_today() == [f"{WORDS}, changed by the update"] * 2
    assert opened_alerts() == ALERTS
    # The update replaced the database server, and the way back runs on the new one.
    assert server_id(on_control, database) != old_server
    assert has_file_room(on_control, database)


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


# As a build before a change of the proxy's settings would have left it.
AGE_PROXY = """
from dataclasses import replace
import docker
from launchplane.container_host import ContainerHost
from launchplane.control_barrier import loopback_port
from launchplane.proxy import PROXY_NAME, TraefikProxy
from launchplane.proxy_swap import wanted_proxy

address = "unix:///var/run/docker.sock"
host = ContainerHost(docker.DockerClient(base_url=address), address)
running = host.client.containers.get(PROXY_NAME)
wanted, port = wanted_proxy(running), loopback_port(running)
running.remove(force=True)
host.ensure_helper(replace(wanted, command=[*wanted.command, "--log.level=INFO"]))
TraefikProxy.on_control(host, port).start()
"""
# The new proxy dies as soon as it runs, before it could pass a check.
KILL_NEW_PROXY = (
    "until docker inspect launchplane-proxy-before >/dev/null 2>&1; do sleep 0.05; done; "
    "until docker kill launchplane-proxy >/dev/null 2>&1; do sleep 0.02; done"
)


def proxies() -> dict[str, bool]:
    said = on_control(
        "docker ps -a --filter name=launchplane-proxy --format '{{.Names}}' | "
        "xargs docker inspect -f '{{.Name}} {{json .Config.Cmd}}'"
    )
    return {line.split()[0].removeprefix("/"): "--log.level=INFO" in line for line in said.splitlines()}


# These belong on the server of the failed update above. Each proxy with whether it is the aged one.
@pytest.mark.isolated_bed(shared_as="own_proxy")
@pytest.mark.parametrize(
    ("name", "drill", "left"),
    [
        ("new-proxy", "", {"launchplane-proxy": False}),
        ("cut-proxy", "python3 -m tests.emergency_watch proxy goes-on", {"launchplane-proxy": False}),
        ("bad-proxy", KILL_NEW_PROXY, {"launchplane-proxy": True, "launchplane-proxy-failed": False}),
    ],
    ids=["new-proxy", "cut-proxy", "bad-proxy"],
)
def test_an_update_brings_its_own_proxy_or_keeps_the_one_that_works(name: str, drill: str, left: dict[str, bool]) -> None:
    web = on_control(f"docker ps -q {LANE} --filter label=launchplane.part=web").strip()
    image = on_control(f"docker inspect -f '{{{{.Image}}}}' {web}").strip()
    socket = "-v /var/run/docker.sock:/var/run/docker.sock"
    on_control(f"docker run --rm -i --user 0 --network host {socket} --entrypoint /venv/bin/python {image} -", given=AGE_PROXY)
    assert proxies() == {"launchplane-proxy": True}
    unit = f"drill-{name}"
    if drill:
        started = f"systemd-run --unit={unit} --property=RemainAfterExit=yes --working-directory={FIXTURE}/source.git"
        on_control(f"{started} bash -c {shlex.quote(drill)}")
    try:
        release(name)
        ends_by_itself()
        if drill:
            wait_for(lambda: on_control(f"systemctl show -P SubState {unit}").strip() in ("exited", "failed"), 60)
            assert on_control(f"systemctl show -P Result {unit}").strip() == "success"
    finally:
        on_control(f"systemctl stop {unit} 2>/dev/null || true")
    assert proxies() == left
    assert serving() == revision_of(name)
    assert last_request()["stands"] == "done"
    told = in_site(
        """
row = env["launchplane.request"].search([("product", "=", "launchplane")], order="id desc", limit=1)
print("TOLD", (row.saved_answer or {}).get("proxy_went_back"), sep="|")
"""
    )
    assert told.rpartition("TOLD|")[2].strip() == str(True if name == "bad-proxy" else None)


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


@pytest.mark.isolated_bed(shared_as="own_proxy")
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


def images_left() -> set[str]:
    return set(on_control(f"docker image ls --digests --format '{{{{.Repository}}}}@{{{{.Digest}}}}' {REPOSITORY}").split())


def image_of(name: str) -> str:
    return on_control(f"git -C {FIXTURE}/source.git show $(cut -d' ' -f2 {FIXTURE}/{name}):bed-suite-image").split()[2]


@pytest.mark.isolated_bed(shared_as="own_images")
def test_an_update_leaves_the_version_that_serves_and_the_one_before_it() -> None:
    # A real server fetches each version by its digest and gives it no other name.
    names = on_control(f"docker image ls --format '{{{{.Repository}}}}:{{{{.Tag}}}}' {REPOSITORY}").split()
    on_control(f"docker image rm {' '.join(name for name in names if not name.endswith(('<none>', ':installed')))}")
    steady, repaired, failed, last = (image_of(name) for name in ("steady", "repaired", "down-in-public", "cut-before"))

    for name in ("steady", "repaired"):
        release(name)
        ends_by_itself()
    assert {steady, repaired} <= images_left()

    control_move("down-in-public")
    ends_by_itself()
    assert serving() == revision_of("repaired")
    assert {steady, repaired, failed} <= images_left(), "An update that failed removes nothing."

    release("cut-before")
    ends_by_itself()
    left = images_left()
    print(on_control(f"journalctl -u {SERVICE} -o short-iso --no-pager | grep -E 'request|images'"))  # noqa: T201 how long it took
    assert {repaired, last} <= left
    assert not {steady, failed} & left


# Asks about thirty times a second through the outside HTTPS proxy, which answers 502 when nobody is at the door.
ASKER = f"""
import http.client, ssl, time
context = ssl.create_default_context(cafile="{FIXTURE}/ca.pem")
with open("{FIXTURE}/asked", "w", buffering=1) as said:
    while True:
        try:
            door = http.client.HTTPSConnection("release-proof.invalid", context=context, timeout=4)
            door.request("GET", "/launchplane/release-status?revision=1")
            said.write(f"{{door.getresponse().status}}\\n")
            door.close()
        except OSError as error:
            said.write(type(error).__name__ + "\\n")
        time.sleep(0.03)
"""


@contextmanager
def constant_requests() -> Generator[list[tuple[str, int]]]:
    """Fill the list, at the end, with each answer and how often it came in a row."""
    seen: list[tuple[str, int]] = []
    on_control(f"cat > {FIXTURE}/ask.py", given=ASKER)
    on_control(f"rm -f {FIXTURE}/asked; systemd-run --unit=drill-asker python3 {FIXTURE}/ask.py")
    try:
        yield seen
        seen += [(answer, len(list(times))) for answer, times in groupby(on_control(f"cat {FIXTURE}/asked").split())]
        print(seen)  # noqa: T201 the practice's record
    finally:
        on_control("systemctl stop drill-asker")


def door() -> str:
    return on_control("docker inspect --format '{{.Id}}' launchplane-odoo-door-1").strip()


def give_rules(words: str, more: str = "", *, revision: str = "") -> bool:
    """Put other rules in place as the last step of an update does. They say `words` in every answer."""
    line = f"absolute_redirect off; add_header X-Rules {words} always; {more}"
    on_control(
        f"cd {DEPLOY}; test -e {FIXTURE}/door.conf || cp production/door.conf {FIXTURE}/door.conf; "
        f"sed 's|absolute_redirect off;|{line}|' {FIXTURE}/door.conf > production/door.conf"
    )
    asked = f"source production/door.sh; refresh_door {revision or serving()} && echo took || echo kept"
    return on_control(f"cd {DEPLOY}; bash -c 'set -euo pipefail; umask 077; {asked}' | tail -1").strip() == "took"


def rules() -> str:
    said = on_control(f"curl -s -o /dev/null -D - --max-time 10 --cacert {FIXTURE}/ca.pem {SITE}/ || true")
    return next((line.partition(": ")[2] for line in said.splitlines() if line.lower().startswith("x-rules: ")), "")


@pytest.mark.isolated_bed(shared_as="own_door")
def test_an_update_never_leaves_the_door_without_an_answer() -> None:
    standing = door()
    for name, new_rules in (("steady", ""), ("repaired", "repaired")):
        with constant_requests() as seen:
            release(name)
            ends_by_itself()
        assert [answer for answer, _ in seen] == ["200", "503", "200"]
        assert (rules(), door()) == (new_rules, standing)


@pytest.mark.isolated_bed(shared_as="own_door")
def test_the_door_takes_new_rules_while_people_use_it_and_keeps_the_earlier_ones_when_they_fail() -> None:
    standing = door()
    with constant_requests() as seen:
        assert give_rules("first")
        assert rules() == "first"
        assert not give_rules("broken", "nonsense;")
        assert rules() == "first"
        assert give_rules("second")
    assert [answer for answer, _ in seen] == ["200"]

    with constant_requests() as seen:
        assert not give_rules("silent", "if ($arg_revision) { return 404; }")
    assert {answer for answer, _ in seen} == {"200", "404"}
    assert (rules(), door()) == ("second", standing)


# The server stopped in the last step of an update, after the new rules were in place and before anything had looked at them.
@pytest.mark.isolated_bed(shared_as="own_door")
def test_a_server_that_stopped_during_the_change_starts_with_whole_rules_and_finishes_by_itself() -> None:
    private, revision = f"{DEPLOY}/private", serving()
    aside, line = f"{private}/control-release-files", "absolute_redirect off;"
    unpack = f"tar -x -C {aside}/files --strip-components"
    on_control(
        f"""
install -d {aside}/files
cd {FIXTURE}/source.git
git archive {revision} deploy/odoo | {unpack}=2
git archive {revision} src/launchplane/__init__.py src/launchplane/host_tls.py | {unpack}=1
sed -i 's|{line}|{line} add_header X-Rules third always;|' {aside}/files/production/door.conf
echo {revision} > {aside}/revision
cd {private}
cp door/rules.conf door.before
sed 's|{line}|{line} add_header X-Rules halfway always;|' door.before > door/rules.conf.new
mv door/rules.conf.new door/rules.conf
head -c 3000 door.before > door/rules.conf.new
systemctl restart docker
# The stand-in for the outside proxy doesn't start by itself.
docker start step43-edge
""",
        timeout=180,
    )
    wait_for(lambda: rules() == "halfway", 30)
    assert on_control("systemctl is-enabled launchplane-control-move.service").strip() == "enabled"

    on_control(f"systemctl start --no-block {SERVICE}")
    ends_by_itself()

    assert (serving(), rules()) == (revision, "third")
    assert not {"door.before", "control-release-files"} & set(on_control(f"ls {private}").split())
