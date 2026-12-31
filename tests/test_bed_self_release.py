import json
import shlex
from typing import Any

import pytest

from launchplane.steps import Outcome
from tests.bed import on_control, wait_for
from tests.test_bed_emergency import (
    DEPLOY,
    FIXTURE,
    LANE,
    SERVICE,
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
    release("steady")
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


# Each proxy with whether it is the aged one.
@pytest.mark.isolated_bed(shared_as="self_release")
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
