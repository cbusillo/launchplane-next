import json
import os
import shlex
import socket
import subprocess
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
import requests

from tests.bed import (
    LAUNCHPLANE_URL,
    TEST_WEBSITE,
    UnexpectedAnswer,
    ask,
    ask_and_wait,
    needs_test_bed,
    odoo_shell,
    on_control,
    request_loop,
    stopped_executor,
    wait_for,
)
from tests.test_bed_people import rpc, signed_in
from tests.website_builds import WEBSITE_A, WEBSITE_B

ATTACHED = os.getenv("LAUNCHPLANE_ATTACHED_HOST", "")
PEER_SHELL = shlex.split(os.getenv("LAUNCHPLANE_ATTACHED_SCRATCH_SHELL", ""))
PEER_ADDRESS = os.getenv("LAUNCHPLANE_ATTACHED_SCRATCH_ADDRESS", "")
pytestmark = [needs_test_bed, pytest.mark.skipif(not (ATTACHED and PEER_SHELL and PEER_ADDRESS), reason="needs two assigned beds")]
ROLE_FIELDS = ["name", "condition", "expiry", "checked", "product_names", "problem"]
DEPLOY = "/opt/launchplane-odoo/deploy/odoo"


def peer(cmd: str, *, given: str | None = None) -> str:
    return subprocess.check_output([*PEER_SHELL, cmd], input=given, text=True, timeout=90).strip()  # noqa: S603


def set_live_restore(enabled: bool) -> None:
    peer(
        "python3 - && systemctl reload docker && for second in $(seq 1 15); do "
        f'if [ "$(docker info --format "{{{{.LiveRestoreEnabled}}}}")" = {str(enabled).lower()} ]; then exit 0; fi; '
        "sleep 1; done; exit 1",
        given=f"""
import json
from pathlib import Path
p = Path("/etc/docker/daemon.json")
original = json.loads(p.read_text()) if p.is_file() else {{}}
original["live-restore"] = {enabled!r}
candidate = p.with_suffix(".new")
candidate.write_text(json.dumps(original) + "\\n")
candidate.replace(p)
""",
    )


def visitor(ip: str, lane: str, product: str) -> str:
    # noinspection HttpUrlsUsage
    response = requests.get(f"http://{ip}/", headers={"Host": f"{lane}.{product}.test"}, timeout=2)
    if response.status_code != 200:
        raise UnexpectedAnswer(f"{product} answered HTTP {response.status_code}.")
    return response.text


def attach() -> int:
    result = odoo_shell(f"""
hosts = env["launchplane.host"].with_user(env.ref("base.user_admin"))
row = hosts.create({{"name": {ATTACHED!r}}})
again = hosts.create({{"name": {ATTACHED!r}}})
assert row == again and row.attached_by_id == env.ref("base.user_admin")
print(row.id)
env.cr.commit()
""")
    on_control(
        f'if [ "$(stat -c %a {DEPLOY}/tls/hosts/{ATTACHED}/generations)" = 700 ]; then '
        "systemctl start launchplane-host-renewal.service; fi"
    )
    return int(result)


@contextmanager
def people_on_host(host: int) -> Generator[dict[str, dict[str, str]]]:
    prefix = f"hosts-{uuid4().hex[:8]}"
    setup = "from odoo.addons.launchplane.tests.people import prepare, remove"
    accounts = json.loads(odoo_shell(f"{setup}\nimport json\nprint(json.dumps(prepare(env, {prefix!r})))"))
    try:
        for key in ("first", "second"):
            account = accounts[key]
            odoo_shell(f'env["launchplane.product"].browse({account["product"]}).write({{"host_id": {host}}})\nenv.cr.commit()')
            assert ask_and_wait(f"/lanes/{account['login']}/testing/move", {"build": WEBSITE_A})[0] == 200
        yield accounts
    finally:
        for key in ("first", "second"):
            assert ask_and_wait(f"/lanes/{accounts[key]['login']}/testing/retire", {})[0] == 200
        odoo_shell(f"{setup}\nremove(env, {prefix!r})")


def test_hosts_share_no_client_products_and_one_host_can_wait_while_the_other_moves() -> None:
    host = attach()
    with people_on_host(host) as people, signed_in(people["staff"]) as staff:
        first, second = people["first"]["login"], people["second"]["login"]
        for current, other in (("first", second), ("second", first)):
            with signed_in(people[current]) as client:
                assert client.get(f"{LAUNCHPLANE_URL}/odoo/launchplane-hosts", timeout=8).status_code == 200
                [card] = rpc(client, "launchplane.host", "read", [[host], ROLE_FIELDS])["result"]
                assert card["product_names"] == people[current]["login"]
                assert other not in json.dumps(card)
                refused = rpc(client, "launchplane.host", "create", [{"name": ATTACHED}])
                assert refused["error"]["data"]["name"] == "odoo.exceptions.AccessError"
        with requests.Session() as anonymous:
            assert not rpc(anonymous, "launchplane.host", "search_read", [[], ROLE_FIELDS]).get("result")
        for name in (first, second):
            [lane] = rpc(staff, "launchplane.lane", "search_read", [[["product", "=", name]], ["serving_build"]])["result"]
            assert lane["serving_build"] == WEBSITE_A
        with ExitStack() as restart:
            restart.callback(peer, "systemctl start docker.socket docker.service")
            with stopped_executor():
                admitted, row = ask(f"/lanes/{first}/testing/move", {"build": WEBSITE_B})
                assert admitted == 202
                peer("systemctl stop docker.service docker.socket")
            call = f"/requests/{row['id']}"
            wait_for(lambda: bool(ask(call, timeout=4)[1].get("wait_reason")), 25)
            detail = ask(call, timeout=5)[1]
            assert detail["wait_reason"] and detail["next_actor"] and detail["expected_by"]
            assert any(item["id"] == row["id"] and item["wait_reason"] for item in ask("/requests", timeout=5)[1]["unfinished"])
            [seen] = rpc(staff, "launchplane.request", "read", [[row["id"]], ["wait_reason", "next_actor", "expected_by"]])["result"]
            assert seen["wait_reason"] and seen["next_actor"] and seen["expected_by"]
            [card] = rpc(staff, "launchplane.host", "read", [[host], ROLE_FIELDS])["result"]
            assert card["condition"] == "Stuck" and card["problem"]
            assert ask_and_wait(f"/lanes/{TEST_WEBSITE}/website/move", {"build": WEBSITE_B})[0] == 200
        wait_for(lambda: ask(call, timeout=4)[1]["stands"] == "done", 75)


def credential(path: str) -> str:
    address = shlex.quote(f"tcp://{PEER_ADDRESS}:2376")
    folder = shlex.quote(path)
    return (
        f'd={folder}; docker --host {address} --tlsverify --tlscacert "$d/ca.pem" '
        '--tlscert "$d/cert.pem" --tlskey "$d/key.pem" info --format "{{.LiveRestoreEnabled}}"'
    )


def renewal_card(host: int) -> dict[str, str]:
    result = odoo_shell(f"""
import json
row = env["launchplane.host"].with_user(env.ref("base.user_admin")).browse({host})
print(json.dumps(row.read({ROLE_FIELDS!r})[0]))
""")
    return json.loads(result)


def test_the_timer_renews_with_both_roles_and_refuses_the_old_key_without_interrupting_two_sites() -> None:
    host = attach()
    root = f"{DEPLOY}/tls/hosts/{ATTACHED}"
    with people_on_host(host) as people, ExitStack() as restore:
        visitors = [people[key]["login"] for key in ("first", "second")]
        previous = on_control(
            f'umask 077; d=$(mktemp -d /run/launchplane-renewal.XXXXXX); cp -p {root}/current/*.pem "$d/"; echo "$d"'
        ).strip()
        restore.callback(on_control, f"rm -rf {shlex.quote(previous)}")
        restore.callback(set_live_restore, True)
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        on_control("systemctl stop launchplane-host-renewal.timer")
        before = renewal_card(host)["expiry"]
        previous_docker = peer("systemctl show -p MainPID --value docker.service")
        set_live_restore(False)
        on_control("systemctl start launchplane-host-renewal.service")
        error = renewal_card(host)
        assert "live restore is off" in error["problem"] and "administrator" in error["problem"]
        assert error["expiry"] == before
        assert on_control(credential(previous)).strip() == "false"
        assert peer("systemctl show -p MainPID --value docker.service") == previous_docker
        set_live_restore(True)
        containers = " ".join(
            peer(f"docker ps -q --filter label=launchplane.product={shlex.quote(name)} --filter label=launchplane.part=web")
            for name in visitors
        )
        assert len(containers.split()) == len(visitors)
        inspect = "docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.RestartCount}}' " + containers
        state = peer(inspect)
        destination = socket.gethostbyname(PEER_ADDRESS)
        with ExitStack() as watches:
            loops = [
                watches.enter_context(request_loop(lambda name=name: visitor(destination, "testing", name))) for name in visitors
            ]
            with stopped_executor():
                on_control("systemctl start launchplane-host-renewal.service")
                role_failure = renewal_card(host)
                assert "executor" in role_failure["problem"] and "administrator" in role_failure["problem"]
                assert role_failure["expiry"] == before
                assert on_control(credential(f"{root}/current")).strip() == "true"
            on_control("systemctl start launchplane-host-renewal.timer")
            wait_for(lambda: bool(on_control(f"test ! -e {root}/renewal.json && echo healthy || true").strip()), 155)
        assert all(loop.answers and not loop.failures for loop in loops), [(len(loop.answers), loop.failures) for loop in loops]
        assert peer("systemctl show -p MainPID --value docker.service") != previous_docker
        assert peer(inspect) == state
        after = renewal_card(host)
        assert after["expiry"] != before and after["condition"] == "Healthy", after
        assert on_control(credential(f"{root}/current")).strip() == "true"
        failure = on_control(f"({credential(previous)}) >/dev/null 2>&1 && echo accepted || echo refused")
        assert failure.strip() == "refused"
        print(f"Two independent visitor loops recorded {[len(loop.answers) for loop in loops]} successful visits.")  # noqa: T201


def test_database_aware_outside_monitor_recovers_after_database_stops() -> None:
    def passes() -> bool:
        try:
            with urlopen(Request(f"{LAUNCHPLANE_URL}/web/health?db_server_status=1"), timeout=3) as answer:  # noqa: S310
                return json.load(answer).get("status") == "pass"
        except OSError:
            return False

    assert passes()
    with ExitStack() as restart:
        restart.callback(on_control, f"cd {DEPLOY} && docker compose start db")
        on_control(f"cd {DEPLOY} && docker compose stop db")
        wait_for(lambda: not passes(), 15)
    wait_for(passes, 45)


@pytest.mark.skipif(os.getenv("LAUNCHPLANE_HOST_REBOOT_PROOF") != "1", reason="requires permission to reboot both assigned beds")
def test_a_scratch_reboot_recovers_the_products_and_the_control_worker_starts_after_reboot() -> None:
    host = attach()
    with people_on_host(host) as people:
        product = people["first"]["login"]
        destination = socket.gethostbyname(PEER_ADDRESS)
        boot = "cat /proc/sys/kernel/random/boot_id"
        scratch_before = peer(boot)
        peer("systemctl --no-block reboot")

        def scratch_recovered() -> bool:
            try:
                return peer(boot) != scratch_before and bool(visitor(destination, "testing", product))
            except OSError, subprocess.SubprocessError, UnexpectedAnswer:
                return False

        wait_for(scratch_recovered, 180)
        assert renewal_card(host)["condition"] == "Healthy"
        worker = shlex.quote(os.environ["LAUNCHPLANE_WORKER_CONTAINER"])
        control_before = on_control(boot).strip()
        on_control("systemctl --no-block reboot")

        def control_recovered() -> bool:
            try:
                running = on_control(f"docker inspect --format '{{{{.State.Running}}}}' {worker}").strip()
                return running == "true" and on_control(boot).strip() != control_before and ask("/requests", timeout=3)[0] == 200
            except OSError, subprocess.SubprocessError, ValueError:
                return False

        wait_for(control_recovered, 180)
        assert ask_and_wait(f"/lanes/{product}/testing/move", {"build": WEBSITE_B})[0] == 200
