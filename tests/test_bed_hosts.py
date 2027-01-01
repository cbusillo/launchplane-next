import json
import os
import shlex
import socket
import subprocess
import time
from collections.abc import Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
import requests

from deploy.odoo.host_access import EXCHANGE_IMAGE
from launchplane.secret_boundary import SECRET_REMOVED
from tests.bed import (
    CONTROL_SHELL,
    LAUNCHPLANE_URL,
    SCRATCH_ADDRESS,
    TEST_WEBSITE,
    UnexpectedAnswer,
    ask,
    ask_and_wait,
    ask_for_admission,
    needs_test_bed,
    odoo_shell,
    on_control,
    on_scratch,
    optional_bed_fixture,
    read_page,
    request_ended,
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
ROLE_FIELDS = ["name", "condition", "expiry", "issuer_expiry", "checked", "product_names", "problem"]
DEPLOY = "/opt/launchplane-odoo/deploy/odoo"
TRUST_QUEUE = "/var/lib/launchplane-docker-tls"
SERVER = "/etc/launchplane-docker-tls/server"


def peer(cmd: str, *, given: str | None = None) -> str:
    return subprocess.check_output([*PEER_SHELL, cmd], input=given, text=True, timeout=90).strip()  # noqa: S603


def visitor(ip: str, lane: str, product: str) -> str:
    status, _headers, body = read_page(f"{lane}.{product}.test", origin=f"https://{ip}", timeout=2)
    if status != 200:
        raise UnexpectedAnswer(f"{product} answered HTTP {status}.")
    return body.decode()


def visitor_state(products: list[str]) -> str:
    containers = [
        peer(f"docker ps -q --filter label=launchplane.product={shlex.quote(product)} --filter label=launchplane.part=web")
        for product in products
    ]
    assert all(len(container.split()) == 1 for container in containers), containers
    return peer("docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.RestartCount}}' " + " ".join(containers))


def attach(*, activate: bool = True) -> int:
    try:
        result = on_control(f"cd {DEPLOY} && ./upgrade-offline --guard python3 host_access.py attach {shlex.quote(ATTACHED)}")
    except subprocess.CalledProcessError as failure:
        pytest.fail(failure.stderr.strip() or str(failure), pytrace=False)
    if activate:
        on_control(
            f'if [ "$(stat -c %a {DEPLOY}/tls/hosts/{ATTACHED}/generations)" = 700 ]; then '
            "systemctl start launchplane-host-renewal.service; fi"
        )
    return int(result)


@contextmanager
def host_accounts() -> Generator[dict[str, dict[str, str]]]:
    prefix = f"hosts-{uuid4().hex[:8]}"
    setup = "from odoo.addons.launchplane.tests.people import prepare, remove"
    accounts = json.loads(odoo_shell(f"{setup}\nimport json\nprint(json.dumps(prepare(env, {prefix!r})))"))
    try:
        yield accounts
    finally:
        odoo_shell(f"{setup}\nremove(env, {prefix!r})")


@contextmanager
def people_on_host(host: int, *, background: bool = False) -> Generator[dict[str, dict[str, str]]]:
    with host_accounts() as accounts, ExitStack() as cleanup:
        for key in ("first", "second"):
            account = accounts[key]
            values = {"host_id": host} | (
                {"description": {"background_service": {"command": ["sh", "-c", "while :; do sleep 60; done"]}}}
                if background
                else {}
            )
            odoo_shell(f'env["launchplane.product"].browse({account["product"]}).write({values!r})\nenv.cr.commit()')
            path = f"/lanes/{account['login']}/testing"
            cleanup.callback(retire_host_fixture, path)
            assert ask_and_wait(f"{path}/move", {"build": WEBSITE_A})[0] == 200
        yield accounts


def retire_host_fixture(path: str) -> None:
    assert ask_and_wait(f"{path}/retire", {})[0] == 200


@pytest.mark.studio_only
@optional_bed_fixture(not os.getenv("LAUNCHPLANE_FRESH_ATTACH_PROOF"), reason="requires a fresh host attachment")
def test_fresh_attachment_reports_the_executor_failure_and_recovers(renewal_card: Callable[[int], dict[str, str]]) -> None:
    host = int(
        odoo_shell(f"""
administrator = env.ref('base.user_admin')
row = env['launchplane.host'].with_user(administrator).create({{'name': {ATTACHED!r}}})
env.cr.commit()
print(row.id)
""")
    )
    on_control("systemctl start launchplane-host-renewal.service")
    assert "approve this prepared host" in renewal_card(host)["problem"]
    assert attach(activate=False) == host
    with stopped_executor():
        on_control("systemctl start launchplane-host-renewal.service")
        card = renewal_card(host)
        assert card["condition"] in {"Stuck", "Down"}, card
        assert "Odoo executor" in card["problem"], card
    on_control("systemctl start launchplane-host-renewal.service")
    card = renewal_card(host)
    assert card["expiry"] != "Unavailable" and "Odoo executor" not in card["problem"], card
    assert on_control(credential(f"{DEPLOY}/tls/hosts/{ATTACHED}/current")).strip() == "OK"


@pytest.mark.studio_only
@optional_bed_fixture(PEER_ADDRESS == SCRATCH_ADDRESS, reason="requires a second physical scratch guest")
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
    return f"{web_tls_request(path)} -f {web_tls_url('/_ping')}"


def web_tls_url(resource: str) -> str:
    return shlex.quote("https://" + attached_address().removeprefix("tcp://") + resource)


def web_tls_request(path: str) -> str:
    folder = shlex.quote(path)
    return f'd={folder}; curl -sS --max-time 5 --cacert "$d/ca.pem" --cert "$d/cert.pem" --key "$d/key.pem"'


def attached_address() -> str:
    return on_control(f"cat {DEPLOY}/tls/hosts/{ATTACHED}/address").strip()


@pytest.fixture(scope="module")
def renewal_card() -> Generator[Callable[[int], dict[str, str]]]:
    with host_accounts() as accounts, signed_in(accounts["staff"]) as viewer:
        yield lambda host: rpc(viewer, "launchplane.host", "read", [[host], ROLE_FIELDS])["result"][0]


def test_a_cut_or_empty_trust_proposal_leaves_the_active_issuer_working() -> None:
    attach()
    peer(f"""set -eu
cd {TRUST_QUEUE}
systemctl stop launchplane-host-trust.timer
trap 'rm -f ca.pem; systemctl start launchplane-host-trust.timer' EXIT
before=$(sha256sum /etc/launchplane-docker-tls/ca.pem)
for length in 0 40; do
    head -c "$length" /etc/launchplane-docker-tls/ca.pem > ca.pem
    if python3 /opt/launchplane-host-access.py apply; then exit 1; fi
    test "$before" = "$(sha256sum /etc/launchplane-docker-tls/ca.pem)"
done
""")
    assert on_control(credential(f"{DEPLOY}/tls/hosts/{ATTACHED}/current")).strip() == "OK"


def test_deploy_waits_for_the_control_data_lock() -> None:
    directory = on_control("mktemp -d /run/launchplane-deploy-lock.XXXXXX").strip()
    lock = f"{DEPLOY}/offline-backups/upgrade.lock"
    ready = f"{directory}/ready"
    released = f"{directory}/release"
    hold = f"touch {ready}; while test ! -e {released}; do sleep 0.2; done"
    with ThreadPoolExecutor(max_workers=2) as calls:
        holder = calls.submit(on_control, f"timeout 55 flock -x {lock} sh -ec {shlex.quote(hold)}")
        try:
            wait_for(lambda: on_control(f"test ! -e {ready} || echo ready").strip() == "ready", 10)
            deployed = calls.submit(
                subprocess.run, ["./scripts/deploy-control"], capture_output=True, text=True, check=False, timeout=100
            )
            wait_for(
                lambda: deployed.done() or bool(on_control(f"lslocks -bnro MODE,PATH | grep -F '* {lock}' || true").strip()),
                40,
            )
            assert not deployed.done(), deployed.result().stderr if deployed.done() else ""
        finally:
            on_control(f"touch {released}")
            holder.result(timeout=10)
            on_control(f"rm -rf {shlex.quote(directory)}")
        result = deployed.result(timeout=60)
        assert result.returncode == 0, result.stderr
        assert ask("/running")[0] == 200


def test_renewal_pulls_the_missing_exchange_image() -> None:
    attach()
    image = shlex.quote(EXCHANGE_IMAGE)
    with ExitStack() as restore:
        on_control("systemctl stop launchplane-host-renewal.timer")
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        # Stopping the timer leaves any renewal it already started running.
        on_control("systemctl start launchplane-host-renewal.service")
        restore.callback(peer, f"docker image inspect {image} >/dev/null 2>&1 || docker pull {image}")
        peer(f"docker image rm {image} && ! docker image inspect {image} >/dev/null 2>&1")
        on_control("systemctl start launchplane-host-renewal.service")
        renewed = json.loads(on_control(f"cat {DEPLOY}/tls/hosts/{ATTACHED}/renewal.json"))
        assert not renewed.get("error"), renewed
        peer(f"docker image inspect {image} >/dev/null")
        assert on_control(credential(f"{DEPLOY}/tls/hosts/{ATTACHED}/current")).strip() == "OK"


def test_an_attached_host_refuses_a_second_preparation_and_binds_its_identity() -> None:
    attach()
    identity = peer(f"cat {SERVER}/identity.json")
    ip = shlex.quote(json.loads(identity)["address"])
    peer(f"""set -eu
before=$(sha256sum /etc/launchplane-docker-tls/ca.pem {SERVER}/current/issuer.pem)
if python3 /opt/launchplane-host-access.py prepare-server {shlex.quote(PEER_ADDRESS)} 30 {ip} another-control; then exit 1; fi
test "$before" = "$(sha256sum /etc/launchplane-docker-tls/ca.pem {SERVER}/current/issuer.pem)"
python3 /opt/launchplane-host-access.py check-server
""")
    verifier = """
import sys, runpy
from pathlib import Path
from tempfile import TemporaryDirectory
tool = runpy.run_path('/opt/launchplane-host-access.py')
with TemporaryDirectory() as root:
    directory = Path(root)
    (directory / 'identity.json').write_bytes(sys.stdin.buffer.read())
    check = tool['check_server_identity']
    check.__globals__['SERVER_TLS'] = directory
    try:
        check()
    except tool['RenewalFailed']:
        print('Cloned trust refused.')
    else:
        raise AssertionError('The other guest accepted the copied identity.')
"""
    copied = json.loads(identity)
    if PEER_ADDRESS == SCRATCH_ADDRESS:
        copied["machine"] = uuid4().hex
    assert on_scratch(f"python3 -c {shlex.quote(verifier)}", given=json.dumps(copied)).strip() == "Cloned trust refused."


def test_preparation_refuses_a_server_certificate_shorter_than_its_publication_window() -> None:
    ip = shlex.quote(json.loads(peer(f"cat {SERVER}/identity.json"))["address"])
    command = f"python3 /opt/launchplane-host-access.py prepare-server {shlex.quote(PEER_ADDRESS)} 3 {ip} unused-control"
    failure = peer(f"if {command} 2>&1; then exit 1; fi")
    assert "Choose a Docker server certificate lifetime" in failure


def test_the_web_key_cannot_drive_the_renewal_inbox() -> None:
    attach()
    path = f"{DEPLOY}/tls/hosts/{ATTACHED}/current"
    client = web_tls_request(path) + " -o /dev/null -w '%{http_code}'"
    assert on_control(credential(path)).strip() == "OK"
    assert on_control(f"""{client} --json '{{"Image":"busybox:1.37"}}' {web_tls_url("/containers/create")}""").strip() == "403"
    for container in ("launchplane-proxy", "launchplane-folder-reader"):
        source = f"/containers/{container}"
        assert on_control(f"{client} {web_tls_url(source + '/json')}").strip() == "403"
        command = """--json '{"Cmd":["true"]}'"""
        assert on_control(f"{client} {command} {web_tls_url(source + '/exec')}").strip() == "403"
    assert on_control(f"{client} --json '{{}}' {web_tls_url('/exec/0123456789abcdef/start')}").strip() == "403"
    web = shlex.quote(os.environ["LAUNCHPLANE_CONTROL_CONTAINER"])
    on_control(f"docker exec {web} test ! -e /run/launchplane/executor-tls")


@pytest.mark.isolated_bed
def test_host_card_names_a_worker_which_is_still_stopped_after_restart(renewal_card: Callable[[int], dict[str, str]]) -> None:
    host = attach()
    address = socket.gethostbyname(PEER_ADDRESS)
    with people_on_host(host) as people, stopped_executor() as worker:
        product = people["first"]["login"]
        web = shlex.quote(os.environ["LAUNCHPLANE_CONTROL_CONTAINER"])
        on_control(f"docker restart {web} launchplane-odoo-reader-1")

        def control_recovered() -> bool:
            try:
                return ask("/running", timeout=10)[0] == 200
            except OSError, ValueError:
                return False

        wait_for(control_recovered, 45)
        assert visitor(address, "testing", product)
        assert on_control(f"docker inspect --format '{{{{.State.Running}}}}' {worker}").strip() == "false"
        card = renewal_card(host)
        assert card["condition"] in {"Stuck", "Down"}, card
        assert product in card["product_names"] and "worker is stopped" in card["problem"].lower(), card


@pytest.mark.parametrize("aged", ["original", "staged"])
def test_renewal_recovers_when_a_client_ages_during_executor_failure(aged: str) -> None:
    attach()
    command = """
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4
import host_access as tool

root = (Path("tls/hosts") / sys.argv[1]).resolve()
address = (root / "address").read_text().strip()
original = (root / "current").resolve()
staged = tool.generation(root, uuid4().hex)
tool.mint(staged, root.name, tool.CLIENT_DAYS)
with patch.object(tool, "prove_roles", side_effect=tool.RenewalFailed("Executor stopped")):
    try:
        tool.renew_client(address, root)
    except tool.RenewalFailed as error:
        assert str(error) == "Executor stopped"
    else:
        raise AssertionError("The failed executor proof must interrupt renewal.")
assert (root / "current").resolve() == original
aged = sys.argv[2]
expired = original if aged == "original" else staged
expires = tool.expires
handoff = tool.handoff

def authenticated(address, using, *args, **kwargs):
    if using.resolve() == expired:
        raise tool.RenewalFailed("Expired client")
    return handoff(address, using, *args, **kwargs)

with (
    patch.object(tool, "expires", side_effect=lambda item: tool.current_time() if item == expired else expires(item)),
    patch.object(tool, "handoff", authenticated),
):
    tool.renew_credentials(address, root)
current = (root / "current").resolve()
if aged == "staged":
    assert current not in (original, staged)
else:
    assert current == staged
tool.prove_roles(address, root, current)
for old in {original, staged} - {current}:
    assert (old / "retired").is_file() and not tool.executor_key(old).exists()
"""
    host = shlex.quote(ATTACHED)
    on_control(
        f"cd {DEPLOY} && PYTHONPATH=/opt/launchplane-odoo/src ./upgrade-offline --guard "
        f"flock -x tls/hosts/{host}/address python3 - {host} {aged}",
        given=command,
    )


@pytest.mark.parametrize("hook", ["mint", "generation_link", "prove_roles", "mark"])
def test_rollover_reconciles_after_an_interruption(hook: str) -> None:
    attach()
    command = """
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil, sys
from unittest.mock import patch
import host_access as tool
from launchplane import host_tls

name, hook = sys.argv[1:]
root = Path("tls/hosts") / name
address = (root / "address").read_text().strip()
prior = (root / "current").resolve()
original = getattr(tool, hook)

def interrupt(*args, **kwargs):
    original(*args, **kwargs)
    raise InterruptedError

with TemporaryDirectory(dir="/run", prefix="launchplane-rollover-proof-") as saved:
    saved = Path(saved)
    shutil.copyfile(prior / "executor.pem", saved / "cert.pem")
    shutil.copyfile(tool.executor_key(prior), saved / "key.pem")
    (saved / "key.pem").chmod(0o600)
    host_tls.RENEW_BEFORE = timedelta(days=31)
    with patch.object(tool, hook, interrupt):
        try:
            tool.renew_client(address, root)
        except InterruptedError:
            pass
        else:
            raise AssertionError("The requested rollover boundary was not reached.")
    host_tls.RENEW_BEFORE = timedelta(days=10)
    tool.renew_client(address, root)
    current = (root / "current").resolve()
    assert current != prior and (prior / "retired").exists()
    assert tool.current_time() < tool.expires(prior)
    tool.prove_roles(address, root, current)
    refusal = tool.run("curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
                       "--cacert", str(root / "server-ca.pem"), "--cert", str(saved / "cert.pem"),
                       "--key", str(saved / "key.pem"), "https://" + address.removeprefix("tcp://") + "/_ping")
    rejected = any(reason in refusal.stderr.lower() for reason in (
        b"alert bad certificate", b"alert unknown ca", b"alert certificate required",
    ))
    assert refusal.stdout == b"403" or (refusal.returncode and rejected), refusal.stderr
"""
    host = shlex.quote(ATTACHED)
    on_control(
        f"cd {DEPLOY} && PYTHONPATH=/opt/launchplane-odoo/src ./upgrade-offline --guard "
        f"flock -x tls/hosts/{host}/address python3 - {host} {shlex.quote(hook)}",
        given=command,
    )


def test_staff_and_agent_see_stopped_renewal_and_history_is_scrubbed_during_an_outage() -> None:
    host = attach()
    with people_on_host(host) as people, signed_in(people["staff"]) as staff, ExitStack() as restore:
        on_control("systemctl stop launchplane-host-renewal.timer")
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        on_control("systemctl start launchplane-host-renewal.service")
        status_path = f"{DEPLOY}/tls/hosts/{ATTACHED}/renewal.json"
        on_control(
            f"python3 - {shlex.quote(status_path)}",
            given="""
import json, sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
record = Path(sys.argv[1])
document = json.loads(record.read_text())
document['checked'] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
record.write_text(json.dumps(document))
""",
        )
        [late] = rpc(staff, "launchplane.host", "read", [[host], ROLE_FIELDS])["result"]
        assert late["condition"] in {"Stuck", "Down"} and "renewal is late" in late["problem"]
        agent = int(people["agent"]["user"])
        condition = odoo_shell(
            f"import os\nos.environ['LAUNCHPLANE_HOST_OPERATIONS'] = '1'\n"
            f"print(env['launchplane.host'].with_user({agent}).browse({host}).condition)",
            executor=True,
        )
        assert condition.strip() in {"Stuck", "Down"}
        on_control("systemctl start launchplane-host-renewal.service")

        person = people["first"]
        token = uuid4().hex
        number = int(person["request"])
        odoo_shell(f"""
env['launchplane.request'].browse({number}).write({{'error': {token!r}, 'host_id': {host}}})
env.cr.commit()
""")
        name = f"history-proof-{uuid4().hex[:8]}"
        peer(
            f"docker run --pull never --detach --name {name} --network none --label launchplane.product={person['login']} "
            f"--label launchplane.secret-variables=HISTORY_PROOF --env HISTORY_PROOF={token} "
            f"{shlex.quote(EXCHANGE_IMAGE)} sleep infinity"
        )
        restore.callback(peer, f"docker rm -f {name}")

        def scrubbed() -> bool:
            http_status, record = ask(f"/requests/{number}")
            return http_status == 200 and record["error"] == SECRET_REMOVED

        wait_for(scrubbed, 45)
        peer("systemctl stop launchplane-docker-tls.service")
        restore.callback(peer, "systemctl start launchplane-docker-tls.service")
        status, unread = ask(f"/requests/{number}", timeout=10)
        assert (status, unread["id"]) == (200, number)
        assert unread["error"] in (None, SECRET_REMOVED)
        [row] = rpc(staff, "launchplane.request", "read", [[number], ["error"]])["result"]
        assert row["error"] in (False, None, SECRET_REMOVED)


def test_host_card_reports_a_stopped_background_service_and_unregistered_product(
    renewal_card: Callable[[int], dict[str, str]],
) -> None:
    host = attach()
    with people_on_host(host, background=True) as people, ExitStack() as cleanup:
        name = people["first"]["login"]
        part = peer(f"docker ps -q --filter label=launchplane.product={name} --filter label=launchplane.part=background-service")
        assert len(part.splitlines()) == 1
        unknown = f"unregistered-{uuid4().hex[:8]}"
        peer(
            f"docker run --rm --name {unknown} --detach --network none --label launchplane.product={unknown} "
            f"--label launchplane.lane=testing --label launchplane.part=web --label launchplane.build={WEBSITE_A} {WEBSITE_A}"
        )
        cleanup.callback(peer, f"docker stop {unknown}")
        peer(f"docker stop {part}")
        cleanup.callback(peer, f"docker start {part}")
        assert visitor(socket.gethostbyname(PEER_ADDRESS), "testing", name)
        card = renewal_card(host)
        assert card["condition"] in {"Stuck", "Down"} and f"{unknown} (unregistered)" in card["product_names"], card
        assert any(name in line and "background service" in line and "stopped" in line for line in card["problem"].splitlines()), (
            card
        )
        with signed_in(people["first"]) as client:
            [visible] = rpc(client, "launchplane.host", "read", [[host], ROLE_FIELDS])["result"]
            assert unknown not in json.dumps(visible)


def apply_trust() -> None:
    peer("python3 /opt/launchplane-host-access.py apply")


def stage_client_bundle(bundle: str) -> None:
    peer(f"umask 077; cat > {TRUST_QUEUE}/ca.pem.next && mv -f {TRUST_QUEUE}/ca.pem.next {TRUST_QUEUE}/ca.pem", given=bundle)
    apply_trust()


@contextmanager
def held_docker_call(request: Callable[[str], str], caller: Callable[[str], str]) -> Generator[tuple[str, Future[str]]]:
    name = f"launchplane-tls-wait-{uuid4().hex[:12]}"
    peer(f"docker run --detach --rm --pull never --network none --name {name} {shlex.quote(EXCHANGE_IMAGE)} sleep 240")
    with ThreadPoolExecutor(max_workers=1) as watcher:
        call = watcher.submit(caller, f"({request(name)}) >/dev/null 2>&1 && echo completed || echo refused")
        try:
            wait_for(
                lambda: (
                    "srv=docker" in peer("printf '@1 show sess\\n' | socat - UNIX-CONNECT:/run/launchplane-docker-tls/master.sock")
                ),
                10,
            )
            assert not call.done(), call.result() if call.done() else ""
            yield name, call
        finally:
            peer(f"docker rm -f {name} >/dev/null 2>&1 || true")


@contextmanager
def hold_host_for_revocation(root: str) -> Generator[None]:
    command = f"flock -s {root}/address sh -c 'echo ready; cat >/dev/null'"
    with subprocess.Popen(  # noqa: S603
        [*CONTROL_SHELL, command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as holder:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        yield
        assert holder.poll() is None


@pytest.mark.parametrize("target", ["other", "current"])
def test_revocation_survives_stale_trust_and_closes_in_flight_calls(
    target: str, renewal_card: Callable[[int], dict[str, str]]
) -> None:
    host = attach()
    token = uuid4().hex
    root = f"{DEPLOY}/tls/hosts/{ATTACHED}"
    control = f"cd {DEPLOY} && ./upgrade-offline --guard python3"
    issue = """
import sys
from pathlib import Path
import host_access as tool

name, token = sys.argv[1:]
path = tool.generation(Path("tls/hosts") / name, token)
tool.mint(path, name, tool.CLIENT_DAYS)
print((path / "issuer.pem").read_text(), end="")
"""
    with hold_host_for_revocation(root), ExitStack() as restore:
        issuer = on_control(f"{control} - {shlex.quote(ATTACHED)} {token}", given=issue)
        original = peer("cat /etc/launchplane-docker-tls/ca.pem") + "\n"
        stale = original + issuer
        restore.callback(stage_client_bundle, original)
        stage_client_bundle(stale)
        prior = on_control(f"readlink -f {root}/current").strip()
        if target == "current":
            link = on_control(f"readlink {root}/current").strip()
            restore.callback(on_control, f"ln -sfn {shlex.quote(link)} {root}/current")
            on_control(f"ln -sfn generations/{token} {root}/current")
        on_control("systemctl start --no-block launchplane-host-renewal.service")
        wait_for(lambda: bool(on_control(f"lslocks -bnro MODE,PATH | grep -F '* {root}/address' || true").strip()), 10)
        probe = credential(f"{root}/generations/{token}")
        revoke = f"{control} host_access.py revoke {shlex.quote(ATTACHED)} {token}"
        peer("systemctl stop launchplane-host-trust.timer")
        restore.callback(peer, "systemctl start launchplane-host-trust.timer")
        pending = on_control(f"if {revoke} 2>&1; then exit 1; fi")
        assert "Revocation pending" in pending
        assert "Revocation pending" in renewal_card(host)["problem"]
        assert on_control(probe).strip() == "OK"
        listener = peer("systemctl show -p MainPID -p ActiveEnterTimestampMonotonic launchplane-docker-tls.service")
        daemon = peer("systemctl show -p MainPID -p ActiveEnterTimestampMonotonic docker.service")
        with held_docker_call(lambda container: executor_wait(root, container, token), on_control) as (name, call):
            peer("systemctl start launchplane-host-trust.timer")
            on_control(revoke)
            assert call.result(timeout=10).strip() == "refused"
            assert peer(f"docker inspect --format '{{{{.State.Running}}}}' {name}") == "true"
        assert peer("systemctl show -p MainPID -p ActiveEnterTimestampMonotonic launchplane-docker-tls.service") != listener
        assert peer("systemctl show -p MainPID -p ActiveEnterTimestampMonotonic docker.service") == daemon
        assert on_control(f"({probe}) >/dev/null 2>&1 && echo accepted || echo refused").strip() == "refused"
        stage_client_bundle(stale)
        denied = f"{web_tls_request(f'{root}/generations/{token}')} -o /dev/null -w '%{{http_code}}' {web_tls_url('/_ping')}"
        assert on_control(denied).strip() == "403"
        assert on_control(credential(prior)).strip() == "OK"
    on_control("systemctl start launchplane-host-renewal.service")
    assert not json.loads(on_control(f"cat {root}/renewal.json")).get("error")
    assert on_control(credential(prior)).strip() == "OK"


def renew_due_for_proof() -> None:
    command = """
from datetime import timedelta
from pathlib import Path
import sys

import host_access
from launchplane import host_tls

name = sys.argv[1]
host_tls.RENEW_BEFORE = timedelta(days=31)
address = (Path('tls/hosts') / name / 'address').read_text().strip()
host_access.renew_host(name, address)
"""
    root = shlex.quote(DEPLOY)
    on_control(
        f"cd {root} && export PYTHONPATH=/opt/launchplane-odoo/src && "
        f"./upgrade-offline --guard python3 -c {shlex.quote(command)} {shlex.quote(ATTACHED)}"
    )


def executor_wait(root: str, name: str, token: str | None = None) -> str:
    address = shlex.quote(attached_address().removeprefix("tcp://"))
    directory = f"{root}/generations/{token}" if token else f"{root}/current"
    return (
        f'cd {DEPLOY}; d={shlex.quote(directory)}; generation=$(basename "$(readlink -f "$d")"); '
        f'curl --fail --silent --max-time 160 --cacert "$d/ca.pem" --cert "$d/executor.pem" '
        f'--key "executor-tls/{ATTACHED}/$generation/key.pem" https://{address}/containers/{name}/wait -X POST'
    )


PROBE_RETIRED_WEB = """
import ssl
import sys
from contextlib import closing
from http.client import HTTPSConnection
from pathlib import Path
from urllib.parse import urlsplit

root = Path(sys.argv[1])
retiring = Path(sys.argv[2])
current = root / "current"
context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
context.load_cert_chain(retiring / "cert.pem", retiring / "key.pem")
print("loaded", flush=True)
if not sys.stdin.readline():
    raise SystemExit("The retired credential probe was not requested.")
context.load_verify_locations(current / "ca.pem")
address = urlsplit((root / "address").read_text().strip())
with closing(HTTPSConnection(address.hostname, address.port, timeout=5, context=context)) as connection:
    try:
        connection.request("GET", "/_ping")
        with connection.getresponse() as answer:
            print(answer.status)
    except ssl.SSLError as error:
        if (error.reason or "").rsplit("_ALERT_", 1)[-1] not in ("CERTIFICATE_REQUIRED", "BAD_CERTIFICATE", "UNKNOWN_CA"):
            raise
        print("refused at TLS")
"""


@contextmanager
def check_retired_web_key(root: str, retiring: str) -> Generator[Callable[[], None]]:
    command = shlex.join(["python3", "-c", PROBE_RETIRED_WEB, root, retiring])
    with subprocess.Popen(  # noqa: S603
        [*CONTROL_SHELL, command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as process:
        try:
            assert process.stdout is not None and process.stdout.readline().strip() == "loaded"

            def check() -> None:
                answer, _ = process.communicate(input="check\n", timeout=15)
                assert process.returncode == 0 and answer.strip() in ("403", "refused at TLS"), answer

            yield check
        finally:
            if process.poll() is None:
                process.terminate()


def renew_server_for_proof() -> None:
    old_server = peer(f"readlink -f {SERVER}/current")
    command = """
import runpy, sys
from datetime import timedelta
tool = runpy.run_path("/opt/launchplane-host-access.py")
apply = tool["apply_scratch"]
if sys.argv[1] == "publish":
    apply.__globals__["SERVER_PUBLISH_BEFORE"] = timedelta(days=31)
apply()
"""
    on_control("systemctl start launchplane-host-renewal.service")
    peer("python3 - publish", given=command)
    peer(f"touch -d '8 days ago' {TRUST_QUEUE}/server-ca.pem")
    apply_trust()
    peer(f"test -s {shlex.quote(old_server)}/cert.pem.key")
    assert peer(f"readlink -f {SERVER}/current") == old_server
    on_control("systemctl start launchplane-host-renewal.service")
    assert on_control(f"grep -c 'BEGIN CERTIFICATE' {DEPLOY}/tls/hosts/{ATTACHED}/server-ca.pem").strip() == "2"
    apply_trust()
    assert peer(f"readlink -f {SERVER}/current") != old_server
    peer(f"test ! -e {shlex.quote(old_server)}/cert.pem.key")
    assert on_control(credential(f"{DEPLOY}/tls/hosts/{ATTACHED}/current")).strip() == "OK"


def test_the_timer_renews_with_both_roles_and_refuses_the_old_key_without_interrupting_two_sites(
    renewal_card: Callable[[int], dict[str, str]],
) -> None:
    host = attach()
    root = f"{DEPLOY}/tls/hosts/{ATTACHED}"
    someone_needed = "Needs an agent"
    with people_on_host(host) as people, ExitStack() as restore:
        visitors = [people[key]["login"] for key in ("first", "second")]
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        on_control("systemctl stop launchplane-host-renewal.timer")
        previous = on_control(f"readlink -f {root}/current").strip()
        old_web_is_refused = restore.enter_context(check_retired_web_key(root, previous))
        server = "/etc/launchplane-docker-tls/server/current"
        peer(f"openssl x509 -checkend 0 -noout -in {server}/cert.pem >/dev/null")
        docker_start = "systemctl show -p MainPID -p ActiveEnterTimestampMonotonic docker.service"
        previous_docker = peer(docker_start)
        state = visitor_state(visitors)
        destination = socket.gethostbyname(PEER_ADDRESS)
        with ExitStack() as watches:
            loops = [
                watches.enter_context(request_loop(lambda name=name: visitor(destination, "testing", name))) for name in visitors
            ]
            renew_server_for_proof()
            with stopped_executor():
                renew_due_for_proof()
                problem = renewal_card(host)["problem"]
                assert any("executor" in line and someone_needed in line for line in problem.splitlines()), problem
                on_control(credential(f"{root}/current"))
            with held_docker_call(lambda container: executor_wait(root, container), on_control) as (name, call):
                renew_due_for_proof()
                on_control(f"openssl x509 -checkend 0 -noout -in {shlex.quote(previous)}/cert.pem")
                old_web_is_refused()
                assert not call.done()
                peer(f"docker stop -t 0 {name}")
                assert call.result(timeout=8).strip() == "completed"
            on_control("systemctl start launchplane-host-renewal.timer")
        assert peer(docker_start) == previous_docker
        assert visitor_state(visitors) == state
        after = renewal_card(host)
        assert "days" in after["expiry"] and "days" in after["issuer_expiry"] and someone_needed not in after["problem"], after
        on_control(credential(f"{root}/current"))
        print(f"Two independent visitor loops recorded {[len(loop.answers) for loop in loops]} successful visits.")  # noqa: T201
        assert all(loop.answers and not loop.failures for loop in loops), [(len(loop.answers), loop.failures) for loop in loops]


@pytest.mark.studio_only
@optional_bed_fixture(os.getenv("LAUNCHPLANE_DOCKER_RESTART_PROOF") != "1", reason="requires the assigned scratch restart watch")
@pytest.mark.isolated_bed
def test_measure_visitor_interruption_during_a_standalone_docker_daemon_restart() -> None:
    host = attach()
    assert peer('docker info --format "{{.LiveRestoreEnabled}}"') == "true"
    destination = socket.gethostbyname(PEER_ADDRESS)
    with people_on_host(host) as people:
        visitors = [people[key]["login"] for key in ("first", "second")]
        initial = visitor_state(visitors)
        docker_pid = "systemctl show -p MainPID --value docker.service"
        previous = peer(docker_pid)
        with ExitStack() as watches:
            loops = [
                watches.enter_context(request_loop(lambda name=name: visitor(destination, "testing", name))) for name in visitors
            ]
            wait_for(lambda: all(loop.answers for loop in loops), 10)
            peer("systemctl restart docker.service")
            restarted = time.monotonic()
            assert peer(docker_pid) != previous
            assert visitor_state(visitors) == initial
            while time.monotonic() < restarted + 10 and any(loop.last_answer_at <= restarted for loop in loops):
                time.sleep(0.05)
        counts = [(len(loop.answers), len(loop.failures), round(loop.longest_outage, 3)) for loop in loops]
        print(f"Docker restart visitors by site (answered, refused, longest refusal in seconds): {counts}")  # noqa: T201


@pytest.mark.isolated_bed
def test_database_aware_outside_monitor_recovers_after_database_stops() -> None:
    def passes() -> bool:
        try:
            with urlopen(Request(f"{LAUNCHPLANE_URL}/web/health?db_server_status=1"), timeout=3) as answer:  # noqa: S310
                return json.load(answer).get("status") == "pass"
        except OSError:
            return False

    assert passes()
    assert ask("/running")[0] == 200
    web = shlex.quote(os.environ["LAUNCHPLANE_CONTROL_CONTAINER"])
    started = f"docker inspect --format '{{{{.State.StartedAt}}}}' {web}"
    before = on_control(started)
    move = f"/lanes/{TEST_WEBSITE}/website/move"

    def finish_move() -> int:
        headers = {"Idempotency-Key": uuid4().hex}
        body = {"build": WEBSITE_A}
        status, result = ask_for_admission(move, body, headers=headers, timeout=30)
        assert status == 202, result
        request = int(result["id"])
        assert request_ended(request)["stands"] == "done"
        for _ in range(7):
            status, replay = ask_for_admission(move, body, headers=headers, timeout=30)
            assert status == 202 and replay["id"] == request, replay
        return request

    previous = finish_move()
    with ExitStack() as restart:
        restart.callback(on_control, f"cd {DEPLOY} && docker compose start db")
        on_control(f"cd {DEPLOY} && docker compose stop db")
        wait_for(lambda: not passes(), 15)
    wait_for(passes, 45)
    recovered = finish_move()
    domain = [("product", "=", TEST_WEBSITE), ("lane", "=", "website"), ("id", ">", previous)]
    assert json.loads(odoo_shell(f'print(env["launchplane.request"].search({domain!r}).ids)')) == [recovered]
    assert on_control(started) == before

    def inventory_recovers() -> bool:
        status, inventory = ask("/running", timeout=20)
        return status == 200 and any(lane["product"] == TEST_WEBSITE for lane in inventory["lanes"])

    wait_for(inventory_recovers, 30)


@pytest.mark.studio_only
@optional_bed_fixture(
    os.getenv("LAUNCHPLANE_HOST_REBOOT_PROOF") != "1" or not os.getenv("LAUNCHPLANE_SCRATCH_REBOOT_SHELL"),
    reason="requires the seat's Proxmox reboot command for the assigned scratch",
)
@pytest.mark.isolated_bed
def test_a_scratch_reboot_recovers_the_products_and_the_control_worker_starts_after_reboot(
    renewal_card: Callable[[int], dict[str, str]],
) -> None:
    host = attach()
    with people_on_host(host) as people:
        product = people["first"]["login"]
        destination = socket.gethostbyname(PEER_ADDRESS)
        boot = "cat /proc/sys/kernel/random/boot_id"
        scratch_before = peer(boot)
        subprocess.run(shlex.split(os.environ["LAUNCHPLANE_SCRATCH_REBOOT_SHELL"]), check=True)  # noqa: S603

        def scratch_recovered() -> bool:
            try:
                return (
                    peer(boot) != scratch_before
                    and peer("systemctl is-active docker launchplane-docker-tls.service").splitlines() == ["active", "active"]
                    and bool(visitor(destination, "testing", product))
                )
            except OSError, subprocess.SubprocessError, UnexpectedAnswer:
                return False

        wait_for(scratch_recovered, 180)
        on_control(f"cd {DEPLOY} && ./upgrade-offline --guard python3 host_access.py verify {shlex.quote(ATTACHED)}")
        assert product in renewal_card(host)["product_names"]
        worker = shlex.quote(os.environ["LAUNCHPLANE_WORKER_CONTAINER"])
        control_before = on_control(boot).strip()
        start_reboot(on_control)

        def control_recovered() -> bool:
            try:
                running = on_control(f"docker inspect --format '{{{{.State.Running}}}}' {worker}").strip()
                return running == "true" and on_control(boot).strip() != control_before and ask("/requests", timeout=3)[0] == 200
            except OSError, subprocess.SubprocessError, ValueError:
                return False

        wait_for(control_recovered, 180)
        assert ask_and_wait(f"/lanes/{product}/testing/move", {"build": WEBSITE_B})[0] == 200


def start_reboot(shell: Callable[[str], str]) -> None:
    try:
        shell("systemctl --no-block reboot")
    except subprocess.CalledProcessError as error:
        if error.returncode != 255:
            raise
