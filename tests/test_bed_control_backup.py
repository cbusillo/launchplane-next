import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from launchplane.control_backup import STATUS
from launchplane.instance import new_generation
from launchplane.storage import DATA
from tests.bed import CONTROL_SHELL, SCRATCH_SHELL, odoo_compose, odoo_shell, on_control, on_scratch

pytestmark = pytest.mark.skipif(os.getenv("LP_CONTROL_BACKUP_BED") != "1", reason="needs an assigned production-shaped backup bed")
HOST_PYTHON = "/opt/launchplane-odoo/.venv/bin/python"
HOST_MODULE = f"PYTHONPATH=/opt/launchplane-odoo/src {HOST_PYTHON} -m launchplane.control_backup"
UNIT = "launchplane-control-backup.service"
WORDS = "  Keep café as written.\nUse the exact words.  "
ATTACHMENT = b"Control backup attachment\x00\xff"

READ_BACK = """
import json
decision = env["launchplane.decision"].browse({decision}).exists()
attachment = env["ir.attachment"].browse({attachment}).exists()
assert decision.status == "decided" and attachment.store_fname
print(json.dumps({{"decision": decision.id, "quote": decision.quote, "bytes": bytes(attachment.raw).hex()}}))
"""

PRIVATE_RESTORE = """
set -eu
directory=$1 postgres=$2 odoo=$3 proof=$4 code=$5
work=$(mktemp -d)
cleanup() {
    docker rm -f "$proof" >/dev/null 2>&1 || true
    docker volume rm "$proof" >/dev/null 2>&1 || true
    rm -rf -- "$work"
}
trap cleanup EXIT
test -s "$directory/database/PG_VERSION"
printf 'local all all trust\n' > "$work/pg_hba.conf"
chmod 0644 "$work/pg_hba.conf"
docker volume create "$proof" >/dev/null
docker run --detach --network none --pull never --name "$proof" \
    --mount "type=bind,source=$directory/database,target=/var/lib/postgresql/data" \
    --mount "type=bind,source=$work/pg_hba.conf,target=/tmp/pg_hba.conf,readonly" \
    --mount "type=volume,source=$proof,target=/var/run/postgresql" \
    "$postgres" -c listen_addresses= -c hba_file=/tmp/pg_hba.conf >/dev/null
tries=0
until docker exec "$proof" psql -U postgres -d postgres -XAtqc 'SELECT 1' >/dev/null 2>&1; do
    tries=$((tries+1)); test "$tries" -lt 90
    sleep 1
done
printf '%s\n' "$code" | docker run --rm -i --pull never --network none \
    --mount "type=volume,source=$proof,target=/var/run/postgresql" \
    --mount "type=bind,source=$directory/filestore,target=/volumes/data/filestore,readonly" \
    --entrypoint odoo "$odoo" shell --db_host=/var/run/postgresql --db_user=odoo --data-dir=/volumes/data \
    --no-http --max-cron-threads=0 --log-level=error -d launchplane_odoo
"""


def record() -> dict[str, Any]:
    label = f"Backup proof {uuid4()}"
    output = odoo_shell(f"""
import json
question = env["launchplane.question"].create({{"subject": {label!r}, "recommendation": "Keep the words", "step": "Backup proof"}})
decision = question._answer({WORDS!r}, None)
attachment = env["ir.attachment"].create({{"name": {label!r}, "raw": {ATTACHMENT!r},
                                          "res_model": decision._name, "res_id": decision.id}})
assert attachment.store_fname
env.cr.commit()
print(json.dumps({{"decision": decision.id, "attachment": attachment.id}}))
""")
    fixture: dict[str, Any] = json.loads(output.splitlines()[-1])
    return fixture


def nightly_run() -> tuple[str, int]:
    journal = on_control(f"systemctl start {UNIT} && journalctl -u {UNIT} -n 35 -o cat --no-pager")
    matches = re.findall(r"Received control snapshot (\S+) intact \((\d+) bytes\)\.", journal)
    assert matches, journal
    name, bytes_sent = matches[-1]
    status_file = shlex.quote(str(Path("/opt/launchplane-odoo/deploy/odoo") / STATUS))
    status = json.loads(on_control(f"cat {status_file}"))
    assert status["intact"] and status["captured_at"]
    assert on_scratch(shlex.join(["zfs", "get", "-Hp", "-o", "value", "guid", name])).strip() == status["guid"]
    return name, int(bytes_sent)


def running_parts() -> str:
    return on_control(
        f"{odoo_compose()} ps -q db odoo worker reader | xargs docker inspect -f '{{{{.Id}}}} {{{{.State.StartedAt}}}}'"
    )


def stage_odoo_image(image: str) -> None:
    inspect = shlex.join(["docker", "image", "inspect", "-f", "{{.Id}}", image])
    if on_scratch(f"{inspect} 2>/dev/null || true").strip() == image:
        return
    with subprocess.Popen([*CONTROL_SHELL, shlex.join(["docker", "image", "save", image])], stdout=subprocess.PIPE) as source:  # noqa: S603
        assert source.stdout is not None
        subprocess.run([*SCRATCH_SHELL, "docker image load"], stdin=source.stdout, capture_output=True, check=True)  # noqa: S603
        assert source.wait() == 0
    assert on_scratch(inspect).strip() == image


def install_matching_images() -> tuple[str, str]:
    database = on_control(f"{odoo_compose()} ps -q db").strip()
    web = on_control(f"{odoo_compose()} ps -q odoo").strip()
    inspect = ["docker", "inspect", "-f", "{{.Image}}"]
    db_image = on_control(shlex.join([*inspect, database])).strip()
    odoo_image = on_control(shlex.join([*inspect, web])).strip()
    digest = on_control(shlex.join(["docker", "image", "inspect", "-f", "{{index .RepoDigests 0}}", db_image])).strip()
    assert re.fullmatch(r"\S+@sha256:[a-f0-9]{64}", digest)
    on_scratch(shlex.join(["docker", "pull", digest]))
    assert on_scratch(shlex.join(["docker", "image", "inspect", "-f", "{{.Id}}", digest])).strip() == db_image
    stage_odoo_image(odoo_image)
    return digest, odoo_image


def restore(name: str, destination: str) -> str:
    return on_control(
        "cd /opt/launchplane-odoo/deploy/odoo && set -a && . /etc/launchplane-control-backup/receiver.env && "
        f"LP_CONTROL_BACKUP_SOURCE=unavailable {HOST_MODULE} restore {shlex.quote(name)} {shlex.quote(destination)}"
    )


def test_nightly_control_backup_receives_incrementally_and_restores_the_decision_and_attachment() -> None:
    digest, image = install_matching_images()
    fixture = record()
    before = running_parts()
    assert len(before.splitlines()) == 4
    first, full_bytes = nightly_run()
    record()
    second, delta_bytes = nightly_run()
    assert first != second and first.split("@")[0] == second.split("@")[0]
    assert 0 < delta_bytes < full_bytes
    assert running_parts() == before
    assert "Received intact" in odoo_shell("""
admin = env["ir.config_parameter"].get_int("launchplane.production_admin")
products = env["launchplane.product"].with_user(admin)
control = products.search([("name", "=", "launchplane")]).id
print(next(row["backup"] for row in products.home_dashboard()["rows"] if row["id"] == control))
""")

    proof = f"control-restore-{uuid4().hex[:12]}"
    remote = second.partition("@")[0].rsplit("/", 1)[0]
    restore(second, proof)
    try:
        args = (str(DATA / proof), digest, image, proof, READ_BACK.format(**fixture))
        output = on_scratch(shlex.join(["bash", "-s", "--", *args]), given=PRIVATE_RESTORE)
        restored = json.loads(output.splitlines()[-1])
        assert restored == {"decision": fixture["decision"], "quote": WORDS, "bytes": ATTACHMENT.hex()}
    finally:
        on_scratch(shlex.join(["zfs", "destroy", f"{remote}/{proof}"]))

    incomplete = f"{second.partition('@')[0]}@{new_generation()}"
    with pytest.raises(subprocess.CalledProcessError) as missing:
        restore(incomplete, proof)
    assert "does not exist" in missing.value.stderr or "backup metadata" in missing.value.stderr
    on_scratch(shlex.join(["zfs", "set", "launchplane:backup=damaged", second]))
    try:
        with pytest.raises(subprocess.CalledProcessError) as damaged:
            restore(second, proof)
        assert "invalid backup metadata" in damaged.value.stderr
    finally:
        on_scratch(shlex.join(["zfs", "inherit", "-S", "launchplane:backup", second]))


def test_running_production_database_refuses_empty_and_wrong_pgdata() -> None:
    code = """
from tempfile import TemporaryDirectory
from contextlib import closing
from launchplane.control_backup import DockerClient, Path, SOCKET, require_database, running
from launchplane.docker_answers import ContainerHostRefused

with closing(DockerClient(base_url=SOCKET)) as client, TemporaryDirectory() as directory:
    db = running(client, "db")
    path = Path(directory)
    for reason in ("has no PG_VERSION", "uses a different mount"):
        try:
            require_database(db, path)
        except ContainerHostRefused as refusal:
            assert reason in str(refusal), refusal
        else:
            raise AssertionError("The wrong PGDATA was accepted.")
        (path / "PG_VERSION").touch()
"""
    on_control(f"PYTHONPATH=/opt/launchplane-odoo/src {HOST_PYTHON} -", given=code)
