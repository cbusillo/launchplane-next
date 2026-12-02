import json
import os
import shlex
import socket
import subprocess
import time
from collections.abc import Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
import requests

from launchplane.secret_boundary import SECRET_REMOVED
from tests.bed import (
    LAUNCHPLANE_URL,
    SCRATCH_ADDRESS,
    TEST_WEBSITE,
    UnexpectedAnswer,
    ask,
    ask_and_wait,
    needs_test_bed,
    odoo_shell,
    on_control,
    on_scratch,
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
    # noinspection HttpUrlsUsage
    response = requests.get(f"http://{ip}/", headers={"Host": f"{lane}.{product}.test"}, timeout=2)
    if response.status_code != 200:
        raise UnexpectedAnswer(f"{product} answered HTTP {response.status_code}.")
    return response.text


def visitor_state(products: list[str]) -> str:
    containers = [
        peer(f"docker ps -q --filter label=launchplane.product={shlex.quote(product)} --filter label=launchplane.part=web")
        for product in products
    ]
    assert all(len(container.split()) == 1 for container in containers), containers
    return peer("docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.RestartCount}}' " + " ".join(containers))


def attach(*, activate: bool = True) -> int:
    result = on_control(f"cd {DEPLOY} && ./upgrade-offline --guard python3 host_access.py attach {shlex.quote(ATTACHED)}")
    if activate:
        on_control(
            f'if [ "$(stat -c %a {DEPLOY}/tls/hosts/{ATTACHED}/generations)" = 700 ]; then '
            "systemctl start launchplane-host-renewal.service; fi"
        )
    return int(result)


@contextmanager
def people_on_host(host: int, *, background: bool = False) -> Generator[dict[str, dict[str, str]]]:
    prefix = f"hosts-{uuid4().hex[:8]}"
    setup = "from odoo.addons.launchplane.tests.people import prepare, remove"
    accounts = json.loads(odoo_shell(f"{setup}\nimport json\nprint(json.dumps(prepare(env, {prefix!r})))"))
    try:
        for key in ("first", "second"):
            account = accounts[key]
            values = {"host_id": host} | (
                {"description": {"background_service": {"command": ["sh", "-c", "while :; do sleep 60; done"]}}}
                if background
                else {}
            )
            odoo_shell(f'env["launchplane.product"].browse({account["product"]}).write({values!r})\nenv.cr.commit()')
            assert ask_and_wait(f"/lanes/{account['login']}/testing/move", {"build": WEBSITE_A})[0] == 200
        yield accounts
    finally:
        for key in ("first", "second"):
            assert ask_and_wait(f"/lanes/{accounts[key]['login']}/testing/retire", {})[0] == 200
        odoo_shell(f"{setup}\nremove(env, {prefix!r})")


@pytest.mark.skipif(not os.getenv("LAUNCHPLANE_ENROLLED_ATTACH_PROOF"), reason="requires a fresh attachment on enrolled control")
def test_enrolled_attachment_reports_the_executor_failure_and_recovers() -> None:
    on_control("systemctl is-active --quiet launchplane-control-host.service")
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
        assert card["condition"] == "Stuck" and card["expiry"] == "Unavailable", card
        assert "Odoo executor" in card["problem"] and "certificate" in card["problem"], card
    on_control("systemctl start launchplane-host-renewal.service")
    card = renewal_card(host)
    assert card["expiry"] != "Unavailable" and "Odoo executor" not in card["problem"], card
    assert on_control(credential(f"{DEPLOY}/tls/hosts/{ATTACHED}/current")).strip() == "OK"


def test_open_credential_directory_does_not_prove_an_interrupted_activation() -> None:
    host = attach()
    root = f"{DEPLOY}/tls/hosts/{ATTACHED}"
    marker = shlex.quote(f"{root}/renewal.json")
    desired = shlex.quote(f"{root}/desired.json")
    saved = shlex.quote(f"{root}/desired-{uuid4().hex}.json")
    permissions = f"stat -c %a {shlex.quote(root)}/generations"
    with ExitStack() as restore:
        on_control("systemctl stop launchplane-host-renewal.timer")
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        with stopped_executor(), ExitStack() as interrupted:
            on_control(f'test "$({permissions})" = 755 && rm -f {marker} && mv {desired} {saved}')
            interrupted.callback(on_control, f"mv {saved} {desired}")
            on_control("systemctl start launchplane-host-renewal.service")
            blocked = renewal_card(host)
            assert blocked["condition"] == "Stuck" and blocked["expiry"] == "Unavailable", blocked
            assert "Odoo executor" in blocked["problem"], blocked
            assert on_control(permissions).strip() == "700"
        on_control("systemctl start launchplane-host-renewal.service")
        on_control(f"test -s {marker}")
        on_control(f"cd {DEPLOY} && ./upgrade-offline --guard python3 host_access.py verify {shlex.quote(ATTACHED)}")


@pytest.mark.skipif(PEER_ADDRESS == SCRATCH_ADDRESS, reason="requires a second physical scratch guest")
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


def renewal_card(host: int) -> dict[str, str]:
    result = odoo_shell(f"""
import json
row = env["launchplane.host"].with_user(env.ref("base.user_admin")).browse({host})
print(json.dumps(row.read({ROLE_FIELDS!r})[0]))
""")
    return json.loads(result)


def test_a_cut_or_empty_trust_proposal_leaves_the_active_issuer_working() -> None:
    attach()
    proof = peer(f"""set -eu
cd {TRUST_QUEUE}
systemctl stop launchplane-host-trust.timer
saved=$(mktemp)
cp desired.json "$saved"
trap 'mv "$saved" desired.json; systemctl start launchplane-host-trust.timer' EXIT
before=$(sha256sum /etc/launchplane-docker-tls/ca.pem)
reject() {{
    if python3 /opt/launchplane-host-access.py apply; then exit 1; fi
    test "$before" = "$(sha256sum /etc/launchplane-docker-tls/ca.pem)"
}}
for length in 0 40; do
    head -c "$length" "$saved" > desired.json
    reject
done
python3 - "$saved" > desired.json <<'PY'
import json, sys
with open(sys.argv[1]) as source:
    goal = json.load(source)
json.dump(goal | {{"candidate": "invalid", "trial_until": ""}}, sys.stdout)
PY
reject
printf 'Invalid requests refused.\n'
""")
    assert proof == "Invalid requests refused."
    on_control(credential(f"{DEPLOY}/tls/hosts/{ATTACHED}/current"))


def test_an_attached_host_refuses_a_second_preparation_and_binds_its_identity() -> None:
    attach()
    identity = peer(f"cat {SERVER}/identity.json")
    ip = shlex.quote(json.loads(identity)["address"])
    peer(f"""set -eu
before=$(sha256sum /etc/launchplane-docker-tls/ca.pem {SERVER}/current/issuer.pem)
if python3 /opt/launchplane-host-access.py prepare-server {shlex.quote(PEER_ADDRESS)} 3 {ip} another-control; then exit 1; fi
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


def test_a_server_certificate_the_control_cannot_verify_rolls_back() -> None:
    attach()
    active = peer(f"readlink -f {SERVER}/current")
    current = credential(f"{DEPLOY}/tls/hosts/{ATTACHED}/current")
    goal = peer(f"cat {TRUST_QUEUE}/desired.json")
    token = uuid4().hex
    command = "python3 /opt/launchplane-host-access.py apply"
    script = """
import json, sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
import runpy
tool = runpy.run_path("/opt/launchplane-host-access.py")
token = sys.argv[1]
goal = json.load(sys.stdin)
goal["candidate"] = token
goal["trial_until"] = (datetime.now(UTC) + timedelta(seconds=10)).isoformat()
tool["atomic"](tool["TRUST_INBOX"] / tool["DESIRED"], json.dumps(goal).encode())
tool["apply_scratch"]()
"""
    with ExitStack() as restore:
        on_control("systemctl stop launchplane-host-renewal.timer")
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        recovery = json.loads(goal)
        recovery["retired_servers"].append(token)
        restore.callback(peer, command)
        restore.callback(peer, f"cat > {TRUST_QUEUE}/desired.json", given=json.dumps(recovery))
        peer(f"python3 -c {shlex.quote(script)} {shlex.quote(token)}", given=goal)
        assert peer(f"readlink -f {SERVER}/current") != active
        assert on_control(f"({current}) >/dev/null 2>&1 && echo accepted || echo refused").strip() == "refused"
        wait_for(lambda: peer(f"readlink -f {SERVER}/current") == active, 25)
        wait_for(lambda: on_control(f"({current}) >/dev/null 2>&1 && echo accepted || true").strip() == "accepted", 15)


def test_the_web_key_cannot_drive_the_renewal_inbox() -> None:
    attach()
    path = f"{DEPLOY}/tls/hosts/{ATTACHED}/current"
    client = web_tls_request(path) + " -o /dev/null -w '%{http_code}'"
    assert on_control(credential(path)).strip() == "OK"
    for container in ("launchplane-docker-tls-handoff", "launchplane-proxy", "launchplane-storage-reader"):
        source = f"/containers/{container}"
        assert on_control(f"{client} {web_tls_url(source + '/json')}").strip() == "403"
        command = """--json '{"Cmd":["true"]}'"""
        assert on_control(f"{client} {command} {web_tls_url(source + '/exec')}").strip() == "403"
    assert on_control(f"{client} --json '{{}}' {web_tls_url('/exec/0123456789abcdef/start')}").strip() == "403"
    web = shlex.quote(os.environ["LAUNCHPLANE_CONTROL_CONTAINER"])
    on_control(f"docker exec {web} test ! -e /run/launchplane/executor-tls")


def test_saved_policy_is_checked_against_the_running_listener() -> None:
    host = attach()
    web = shlex.quote(os.environ["LAUNCHPLANE_CONTROL_CONTAINER"])
    template = on_control(f"docker exec {web} cat /opt/project/docker-policy").strip() + "\n"
    update = "python3 /opt/launchplane-host-access.py deploy-listener"
    stage = "python3 /opt/launchplane-host-access.py stage-policy"
    with ExitStack() as restore:
        restore.callback(peer, update, given=template)
        peer(stage, given=template + "# Prior configuration for this test\n")
        peer("systemctl reload launchplane-docker-tls.service")
        peer(stage, given=template)
        card = renewal_card(host)
        assert card["condition"] in {"Stuck", "Down"} and "different access policy" in card["problem"], card
        peer(update, given=template)
        assert "access policy" not in renewal_card(host)["problem"]


def test_normal_deployment_refuses_a_scratch_with_the_old_docker_tls_override() -> None:
    override = "/etc/systemd/system/docker.service.d/launchplane-tls.conf"
    on_scratch(f"test ! -e {override} && install -D -m 0644 /dev/null {override}")
    try:
        result = subprocess.run(["./scripts/deploy-control"], capture_output=True, text=True, check=False, timeout=20)
        assert result.returncode and "Prepare a fresh scratch host before deploying" in result.stderr, result
        on_scratch(f"test -f {override}")
    finally:
        on_scratch(f"unlink {override}")


def test_host_card_names_a_worker_which_is_still_stopped_after_restart() -> None:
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
        assert product in card["product_names"] and "lane worker is stopped" in card["problem"].lower(), card


@pytest.mark.parametrize(
    ("hook", "occurrence"),
    [
        ("save_desired", 1),
        ("mint", 1),
        ("publish_desired", 1),
        ("generation_link", 1),
        ("prove_roles", 1),
        ("save_desired", 2),
        ("publish_desired", 2),
        ("prove_roles", 2),
        ("server.save_desired", 1),
        ("server.publish_desired", 2),
        ("server.atomic", 1),
        ("server.save_desired", 2),
        ("server.publish_desired", 3),
        ("server.prove_roles", 2),
        ("server.save_desired", 3),
        ("server.publish_desired", 4),
        ("server.prove_roles", 3),
        ("server.atomic", 2),
    ],
)
def test_rollover_reconciles_after_an_interruption(hook: str, occurrence: int) -> None:
    attach()
    command = """
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil, sys
from unittest.mock import patch
import host_access as tool
from launchplane import host_tls

name, hook, occurrence = sys.argv[1:]
occurrence = int(occurrence)
server_turn = hook.startswith("server.")
hook = hook.removeprefix("server.")
renew = tool.renew_server if server_turn else tool.renew_client
root = Path("tls/hosts") / name
address = (root / "address").read_text().strip()
prior = (root / "current").resolve()
old = tool.read_desired(address, root)
original = getattr(tool, hook)
count = 0

class Interrupted(Exception):
    pass

def interrupt(*args, **kwargs):
    global count
    answer = original(*args, **kwargs)
    if hook == "atomic" and Path(args[0]).name != "server-ca.pem":
        return answer
    count += 1
    if count == occurrence:
        raise Interrupted
    return answer

with TemporaryDirectory(dir="/run", prefix="launchplane-rollover-proof-") as saved:
    saved = Path(saved)
    shutil.copyfile(root / "server-ca.pem", saved / "server-ca.pem")
    shutil.copyfile(prior / "executor.pem", saved / "cert.pem")
    shutil.copyfile(tool.executor_key(prior), saved / "key.pem")
    (saved / "key.pem").chmod(0o600)
    expiry = tool.expires(prior)
    host_tls.RENEW_BEFORE = timedelta(days=31)
    with patch.object(tool, hook, interrupt):
        try:
            renew(address, root)
        except Interrupted:
            pass
        else:
            raise AssertionError("The requested rollover boundary was not reached.")
    host_tls.RENEW_BEFORE = timedelta(days=10)
    renew(address, root)
    new = tool.read_desired(address, root)
    if server_turn:
        assert new.server != old.server and not new.server_next and old.server in new.retired_servers
    else:
        assert new.client != old.client and not new.client_next and old.client in new.retired_clients
    assert tool.current_time() < expiry
    tool.prove_roles(address, root, root / "current")
    ca = (saved if server_turn else root) / "server-ca.pem"
    refusal = tool.run("docker", "--host", address, "--tlsverify", "--tlscacert", str(ca),
                       "--tlscert", str(saved / "cert.pem"), "--tlskey", str(saved / "key.pem"), "info")
    assert refusal.returncode and any(reason in refusal.stderr.lower() for reason in (
        b"bad certificate", b"unknown certificate authority", b"certificate required", b"unknown authority",
    )), refusal.stderr
    print(f"Recovered after {hook} #{occurrence}; both roles proved the replacement and the old valid key was refused.")
"""
    with ExitStack() as restore:
        on_control("systemctl stop launchplane-host-renewal.timer")
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        proof = on_control(
            f"cd {DEPLOY} && PYTHONPATH=/opt/launchplane-odoo/src ./upgrade-offline --guard python3 - "
            f"{shlex.quote(ATTACHED)} {shlex.quote(hook)} {occurrence}",
            given=command,
        )
    assert "both roles proved the replacement and the old valid key was refused" in proof


@pytest.mark.parametrize("hook", ["atomic", "reload_listener", "publish_observation"])
def test_scratch_reconciles_retirement_after_each_publication_boundary(hook: str) -> None:
    attach()
    script = """
import http.client, json, runpy, socket, ssl, sys
from pathlib import Path
from tempfile import TemporaryDirectory

tool = runpy.run_path("/opt/launchplane-host-access.py")
reconcile = tool["apply_scratch"]
atomic = tool["atomic"]
desired = tool["TRUST_INBOX"] / tool["DESIRED"]
baseline = json.loads(desired.read_text())
server = tool["SERVER_TLS"]
host = (server / "name").read_text().strip()
address = json.loads((server / "identity.json").read_text())["address"]
hook = sys.argv[1]
original = tool[hook]

def interrupted(*args, **kwargs):
    answer = original(*args, **kwargs)
    if hook != "atomic" or args[0] == tool["TRUST_BUNDLE"]:
        raise InterruptedError
    return answer

def apply(goal):
    atomic(desired, json.dumps(goal).encode())
    reconcile()

def accepted(credential):
    tls = ssl.create_default_context(cafile=server / "current/issuer.pem")
    tls.load_cert_chain(credential / "cert.pem", credential / "key.pem")
    connection = http.client.HTTPSConnection(host, 2396, timeout=4, context=tls)
    try:
        with socket.create_connection((address, 2396), timeout=4) as stream:
            connection.sock = tls.wrap_socket(stream, server_hostname=host)
            connection.request("GET", "/_ping")
            with connection.getresponse() as response:
                return response.status == 200 and response.read() == b"OK"
    except ssl.SSLError:
        return False
    finally:
        connection.close()

with TemporaryDirectory(dir="/run", prefix="launchplane-reconcile-") as folder:
    old, new = [Path(folder) / kind for kind in ("previous", "replacement")]
    for directory in (old, new):
        directory.mkdir(mode=0o700)
        tool["make_issuer"](directory, f"/CN=Reconcile {directory.name}", 2)
        tool["sign_leaf"](directory, directory, f"/CN=Client {directory.name}", 1, "clientAuth")
    old_ca, new_ca = [(entry / "issuer.pem").read_text() for entry in (old, new)]
    try:
        apply(baseline | {"clients": baseline["clients"] + old_ca + new_ca})
        assert accepted(old) and accepted(new)
        reconcile.__globals__[hook] = interrupted
        try:
            apply(baseline | {"clients": baseline["clients"] + new_ca, "retired": baseline["retired"] + old_ca})
        except InterruptedError:
            pass
        else:
            raise AssertionError("The scratch interruption did not occur.")
        finally:
            reconcile.__globals__[hook] = original
        reconcile()
        assert not accepted(old) and accepted(new)
        print(f"Scratch converged after {hook}; the old valid key is refused.")
    finally:
        apply(baseline | {"retired": baseline["retired"] + old_ca + new_ca})
        apply(baseline)
"""
    with ExitStack() as restore:
        on_control("systemctl stop launchplane-host-renewal.timer")
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        peer("systemctl stop launchplane-host-trust.timer")
        restore.callback(peer, "systemctl start launchplane-host-trust.timer")
        proof = peer(f"umask 077; python3 - {shlex.quote(hook)}", given=script)
    assert "the old valid key is refused" in proof


def test_staff_and_agent_see_stopped_renewal_and_history_is_scrubbed_during_an_outage() -> None:
    host = attach()
    with people_on_host(host) as people, signed_in(people["staff"]) as staff, ExitStack() as restore:
        on_control("systemctl stop launchplane-host-renewal.timer")
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        on_control("systemctl start launchplane-host-renewal.service")
        [card] = rpc(staff, "launchplane.host", "read", [[host], ROLE_FIELDS])["result"]
        assert card["condition"] in {"Stuck", "Down"} and "not scheduled" in card["problem"]
        agent = int(people["agent"]["user"])
        condition = odoo_shell(f"print(env['launchplane.host'].with_user({agent}).browse({host}).condition)")
        assert condition.strip() in {"Stuck", "Down"}
        on_control(f"cd {DEPLOY} && flock -x offline-backups/upgrade.lock systemctl start launchplane-host-renewal.service")
        [blocked] = rpc(staff, "launchplane.host", "read", [[host], ROLE_FIELDS])["result"]
        assert blocked["condition"] in {"Stuck", "Down"} and "could not read its control deployment" in blocked["problem"]
        on_control("systemctl start launchplane-host-renewal.timer launchplane-host-renewal.service")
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
        assert late["condition"] in {"Stuck", "Down"} and "behind its check window" in late["problem"]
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
            f"--label launchplane.secret-variables=HISTORY_PROOF --env HISTORY_PROOF={token} busybox:1.37 sleep infinity"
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


def test_host_card_reports_a_stopped_background_service_and_unregistered_product() -> None:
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


def revoke_issuer(issuer: str) -> None:
    on_control(
        f"cd {DEPLOY} && ./upgrade-offline --guard python3 host_access.py revoke-issuer {shlex.quote(ATTACHED)} /dev/stdin",
        given=issuer,
    )


def apply_trust() -> None:
    peer("python3 /opt/launchplane-host-access.py apply")


@contextmanager
def trusted_issuer() -> Generator[tuple[str, str]]:
    directory = peer("umask 077; mktemp -d /run/launchplane-revocation.XXXXXX")
    make = """
import fcntl, runpy, sys
from pathlib import Path
directory = Path(sys.argv[1])
tool = runpy.run_path("/opt/launchplane-host-access.py")
tool["make_issuer"](directory, "/CN=Independent bed issuer", 5)
tool["sign_leaf"](directory, directory, "/CN=Independent bed user", 3, "clientAuth")
issuer = (directory / "issuer.pem").read_bytes()
trust = tool["TRUST_BUNDLE"]
with (tool["API_TLS"] / "trust.lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    tool["atomic"](trust, trust.read_bytes() + issuer)
"""
    try:
        peer(f"umask 077; python3 - {shlex.quote(directory)}", given=make)
        apply_trust()
        issuer = peer(f"cat {shlex.quote(directory)}/issuer.pem") + "\n"
        port = urlsplit(attached_address()).port
        ip = socket.gethostbyname(PEER_ADDRESS)
        curl = (
            f"curl --fail --silent --resolve {PEER_ADDRESS}:{port}:{ip} --cacert {SERVER}/current/issuer.pem "
            f"--cert {directory}/cert.pem --key {directory}/key.pem https://{PEER_ADDRESS}:{port}"
        )
        try:
            assert peer(f"{curl}/_ping --max-time 5") == "OK"
            yield issuer, curl
        finally:
            revoke_issuer(issuer)
            apply_trust()
    finally:
        peer(f"rm -rf {shlex.quote(directory)}")


@contextmanager
def held_docker_call(request: Callable[[str], str], caller: Callable[[str], str]) -> Generator[tuple[str, Future[str]]]:
    name = f"launchplane-tls-wait-{uuid4().hex[:12]}"
    peer(f"docker run --detach --rm --pull never --network none --name {name} busybox:1.37 sleep 240")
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


def test_revocation_retry_refuses_new_and_in_flight_calls_even_when_the_plan_keeps_the_issuer() -> None:
    attach()
    with trusted_issuer() as (issuer, curl), ExitStack() as restore:
        on_control("systemctl stop launchplane-host-renewal.timer")
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        peer("systemctl stop launchplane-host-trust.timer")
        restore.callback(peer, "systemctl start launchplane-host-trust.timer")
        path = f"{TRUST_QUEUE}/desired.json"
        baseline = peer(f"cat {path}")
        restore.callback(peer, f"cat > {path}", given=baseline)
        stale = json.loads(baseline)
        stale["clients"] = issuer
        peer(f"cat > {path}", given=json.dumps(stale))
        with held_docker_call(lambda container: f"{curl}/containers/{container}/wait -X POST --max-time 70", peer) as (name, call):
            peer("systemctl reload launchplane-docker-tls.service")
            revoke_issuer(issuer)
            intent = on_control(f"cat {DEPLOY}/tls/hosts/{ATTACHED}/desired.json")
            assert issuer in json.loads(intent)["revoked"]
            peer(
                "python3 -",
                given="""
import runpy
from unittest.mock import patch
tool = runpy.run_path("/opt/launchplane-host-access.py")
apply = tool["apply_scratch"]

def interrupt(*args, **kwargs):
    raise InterruptedError

with patch.dict(apply.__globals__, {"publish_trust": interrupt}):
    try:
        apply()
    except InterruptedError:
        assert (tool["API_TLS"] / "revoked.pem").read_bytes().endswith(
            (tool["TRUST_INBOX"] / tool["REVOCATIONS"]).read_bytes()
        )
    else:
        raise AssertionError("Revocation did not reach the reload boundary.")
""",
            )
            assert peer(f"{curl}/_ping --max-time 5") == "OK"
            assert not call.done()
            started = time.monotonic()
            apply_trust()
            assert call.result(timeout=5).strip() == "refused"
            print(f"Retry cut the in-flight call in {time.monotonic() - started:.3f} seconds.")  # noqa: T201
            assert peer(f"docker inspect --format '{{{{.State.Running}}}}' {name}") == "true"
            for _ in range(2):
                apply_trust()
                peer(f"! {curl}/_ping --max-time 5")


@contextmanager
def paused_server_renewal() -> Generator[str]:
    folder = on_control("mktemp -d /run/launchplane-writer-proof.XXXXXX").strip()
    script = f"{folder}/renew.py"
    unit = "/run/systemd/system/launchplane-host-renewal.service.d/step39-proof.conf"
    service = "launchplane-host-renewal.service"
    program = """
import sys, time, traceback
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import host_access as tool
from launchplane import host_tls

name, working = sys.argv[1:]
directory = Path(working)
address = (Path("tls/hosts") / name / "address").read_text().strip()
host_tls.RENEW_BEFORE = timedelta(days=31)
save = tool.save_desired

def pause(root, expected, change):
    if expected.trial_until and not change(expected).server_next:
        (directory / "paused").touch()
        until = time.monotonic() + 45
        while not (directory / "continue").exists():
            if time.monotonic() >= until:
                raise RuntimeError("The writer race did not release server renewal.")
            time.sleep(0.1)
    return save(root, expected, change)

with patch.object(tool, "save_desired", pause):
    def trace(check):
        def run(*args):
            try:
                return check(*args)
            except (OSError, ValueError):
                traceback.print_exc()
                raise
        return run

    with ExitStack() as checks:
        for action in ("renew_server", "renew_client", "confirm_revocations"):
            checks.enter_context(patch.object(tool, action, trace(getattr(tool, action))))
        tool.renew_host(name, address)
"""
    config = f"""[Service]
WorkingDirectory={DEPLOY}
Environment=PYTHONPATH=/opt/launchplane-odoo/src:{DEPLOY}
ExecStart=
ExecStart={DEPLOY}/upgrade-offline --guard /usr/bin/python3 {script} {ATTACHED} {folder}
"""
    with ExitStack() as cleanup:
        cleanup.callback(on_control, f"rm -rf {shlex.quote(folder)}")
        on_control(f"cat > {shlex.quote(script)}", given=program)
        on_control(f'test ! -e {unit} && install -d "$(dirname {unit})" && cat > {unit}', given=config)
        cleanup.callback(on_control, f"rm -f {unit}; systemctl daemon-reload")
        cleanup.callback(on_control, f"touch {folder}/continue; systemctl stop {service}")
        on_control(f"systemctl daemon-reload && systemctl restart --no-block {service}")
        wait_for(lambda: on_control(f"test ! -e {folder}/paused || echo paused").strip() == "paused", 45)
        yield folder


def test_timer_server_renewal_cannot_overwrite_an_interrupted_revocation() -> None:
    host = attach()
    root = f"{DEPLOY}/tls/hosts/{ATTACHED}"
    interrupt = """
import sys
from unittest.mock import patch
import host_access as tool

with patch.object(tool, "publish_revocations", side_effect=SystemExit(73)):
    tool.revoke_issuer(sys.argv[1], sys.stdin.buffer.read())
"""
    with trusted_issuer() as (issuer, curl), paused_server_renewal() as folder:
        before = json.loads(on_control(f"cat {root}/desired.json"))
        on_control(
            f"cd {DEPLOY} && PYTHONPATH=/opt/launchplane-odoo/src "
            f'./upgrade-offline --guard python3 -c {shlex.quote(interrupt)} {shlex.quote(ATTACHED)}; test "$?" = 73',
            given=issuer,
        )
        recorded = json.loads(on_control(f"cat {root}/desired.json"))
        assert recorded["version"] > before["version"] and issuer in recorded["revoked"]
        assert peer(f"{curl}/_ping --max-time 5") == "OK"
        assert renewal_card(host)["condition"] != "Healthy"
        on_control(f"touch {folder}/continue")

        def refused() -> bool:
            card = renewal_card(host)
            accepted = peer(f"({curl}/_ping --max-time 5) >/dev/null 2>&1 && echo accepted || true") == "accepted"
            assert not accepted or card["condition"] != "Healthy", card
            return not accepted

        wait_for(refused, 40)
        wait_for(
            lambda: on_control("systemctl show -p ActiveState --value launchplane-host-renewal.service").strip() == "inactive",
            40,
        )
        latest = json.loads(on_control(f"cat {root}/desired.json"))
        assert latest["version"] > recorded["version"] and issuer in latest["revoked"]
        assert latest["server"] == before["server_next"] and not latest["server_next"]
        renewal = json.loads(on_control(f"cat {root}/renewal.json"))
        assert renewal.get("desired") and not renewal.get("error"), renewal
        peer(f"! {curl}/_ping --max-time 5")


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


def executor_wait(root: str, name: str) -> str:
    address = shlex.quote(attached_address().removeprefix("tcp://"))
    return (
        f'cd {DEPLOY}; d={shlex.quote(root)}/current; generation=$(basename "$(readlink -f "$d")"); '
        f'curl --fail --silent --max-time 160 --cacert "$d/ca.pem" --cert "$d/executor.pem" '
        f'--key "executor-tls/{ATTACHED}/$generation/key.pem" https://{address}/containers/{name}/wait -X POST'
    )


def test_the_timer_renews_with_both_roles_and_refuses_the_old_key_without_interrupting_two_sites() -> None:
    host = attach()
    root = f"{DEPLOY}/tls/hosts/{ATTACHED}"
    with people_on_host(host) as people, trusted_issuer() as (issuer, issuer_curl), ExitStack() as restore:
        revoke_issuer(issuer)
        apply_trust()
        visitors = [people[key]["login"] for key in ("first", "second")]
        previous = on_control(
            f'umask 077; d=$(mktemp -d /run/launchplane-renewal.XXXXXX); cp -p {root}/current/*.pem "$d/"; echo "$d"'
        ).strip()
        restore.callback(on_control, f"rm -rf {shlex.quote(previous)}")
        restore.callback(on_control, "systemctl start launchplane-host-renewal.timer")
        on_control("systemctl stop launchplane-host-renewal.timer")
        server = "/etc/launchplane-docker-tls/server/current"
        old_server = peer(f"readlink -f {server}")
        peer(f"openssl x509 -checkend 0 -noout -in {server}/cert.pem >/dev/null")
        docker_start = "systemctl show -p MainPID -p ActiveEnterTimestampMonotonic docker.service"
        previous_docker = peer(docker_start)
        state = visitor_state(visitors)
        destination = socket.gethostbyname(PEER_ADDRESS)
        with ExitStack() as watches:
            loops = [
                watches.enter_context(request_loop(lambda name=name: visitor(destination, "testing", name))) for name in visitors
            ]
            with stopped_executor():
                renew_due_for_proof()
                role_failure = renewal_card(host)
                assert "executor" in role_failure["problem"] and "administrator" in role_failure["problem"]
                peer(f"test -r {shlex.quote(old_server)}/cert.pem.key")
                on_control(credential(f"{root}/current"))
            with held_docker_call(lambda container: executor_wait(root, container), on_control) as (name, call):
                renew_due_for_proof()
                with ExitStack() as restore_observation:
                    peer("systemctl stop launchplane-host-trust.timer")
                    restore_observation.callback(peer, "systemctl start launchplane-host-trust.timer")
                    observation = f"{TRUST_QUEUE}/observed.json"
                    previous_observation = peer(f"cat {observation}")
                    restore_observation.callback(peer, f"cat > {observation}", given=previous_observation)
                    stale = json.loads(previous_observation) | {"draining": False}
                    peer(f"cat > {observation}", given=json.dumps(stale))
                    assert "retired, draining" in renewal_card(host)["problem"]
                on_control(f"openssl x509 -checkend 0 -noout -in {shlex.quote(previous)}/cert.pem")
                on_control(f"cp -L {root}/current/ca.pem {shlex.quote(previous)}/ca.pem")
                failure = on_control(f"({credential(previous)}) >/dev/null 2>&1 && echo accepted || echo refused")
                assert failure.strip() == "refused"
                assert not call.done()
                peer(f"docker stop -t 0 {name}")
                assert call.result(timeout=8).strip() == "completed"
                wait_for(lambda: "retired, draining" not in renewal_card(host)["problem"], 25)
            on_control("systemctl start launchplane-host-renewal.timer")
        assert peer(docker_start) == previous_docker
        assert visitor_state(visitors) == state
        after = renewal_card(host)
        assert "days" in after["expiry"] and "days" in after["issuer_expiry"] and "acts next" not in after["problem"], after
        assert peer(f"readlink -f {server}") != old_server
        peer(f"test ! -e {shlex.quote(old_server)}/cert.pem.key")
        peer(f"! {issuer_curl}/_ping --max-time 5")
        on_control(credential(f"{root}/current"))
        print(f"Two independent visitor loops recorded {[len(loop.answers) for loop in loops]} successful visits.")  # noqa: T201
        assert all(loop.answers and not loop.failures for loop in loops), [(len(loop.answers), loop.failures) for loop in loops]


@pytest.mark.skipif(os.getenv("LAUNCHPLANE_DOCKER_RESTART_PROOF") != "1", reason="requires the assigned scratch restart watch")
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


def test_database_aware_outside_monitor_recovers_after_database_stops() -> None:
    def passes() -> bool:
        try:
            with urlopen(Request(f"{LAUNCHPLANE_URL}/web/health?db_server_status=1"), timeout=3) as answer:  # noqa: S310
                return json.load(answer).get("status") == "pass"
        except OSError:
            return False

    assert passes()
    assert ask("/running")[0] == 200
    host = attach()
    reader_request = json.dumps(
        {
            "operation": "inventory",
            "user": int(odoo_shell("print(env.ref('base.user_admin').id)")),
            "context": {},
            "arguments": {"host": host},
        }
    )
    reader = shlex.join(
        [
            "docker",
            "exec",
            os.environ["LAUNCHPLANE_CONTROL_CONTAINER"],
            "curl",
            "-fsS",
            "--unix-socket",
            "/run/launchplane-operations/reader.sock",
            "--json",
            reader_request,
            "http://localhost/",
        ]
    )

    def refresh_web_connections() -> None:
        web = shlex.quote(os.environ["LAUNCHPLANE_CONTROL_CONTAINER"])
        on_control(f"docker restart {web}")
        wait_for(passes, 45)
        wait_for(lambda: ask("/running", timeout=20)[0] == 200, 30)

    with ExitStack() as cleanup:
        cleanup.callback(refresh_web_connections)
        with ExitStack() as restart:
            restart.callback(on_control, f"cd {DEPLOY} && docker compose start db")
            on_control(f"cd {DEPLOY} && docker compose stop db")
            wait_for(lambda: not passes(), 15)
        wait_for(passes, 45)
        inventory = json.loads(on_control(reader))
        assert inventory["status"] == 200, inventory["body"]
        wait_for(lambda: ask("/running", timeout=20)[0] == 200, 30)


@pytest.mark.skipif(
    os.getenv("LAUNCHPLANE_HOST_REBOOT_PROOF") != "1" or not os.getenv("LAUNCHPLANE_SCRATCH_REBOOT_SHELL"),
    reason="requires the seat's Proxmox reboot command for the assigned scratch",
)
def test_a_scratch_reboot_recovers_the_products_and_the_control_worker_starts_after_reboot() -> None:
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
