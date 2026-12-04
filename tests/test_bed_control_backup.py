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
from tests.bed import odoo_compose, odoo_directory, odoo_shell, on_control, on_scratch, wait_for

pytestmark = pytest.mark.skipif(os.getenv("LP_CONTROL_BACKUP_BED") != "1", reason="needs an assigned production-shaped backup bed")
HOST_PYTHON = "/opt/launchplane-odoo/.venv/bin/python"
UNIT = "launchplane-control-backup.service"
TIMER = "launchplane-control-backup.timer"
RESTORE_CHECKOUT = "/opt/launchplane-control-restore"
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


def backup_status() -> dict[str, Any]:
    status_file = shlex.quote(str(Path(odoo_directory()) / STATUS))
    status: dict[str, Any] = json.loads(on_control(f"cat {status_file} 2>/dev/null || printf '{{}}'"))
    return status


def received() -> tuple[str, int]:
    journal = on_control(f"journalctl -u {UNIT} -n 35 -o cat --no-pager")
    matches = re.findall(r"Received control snapshot (\S+) intact \((\d+) bytes\)\.", journal)
    assert matches, journal
    name, bytes_sent = matches[-1]
    status = backup_status()
    assert status["intact"] and status["captured_at"] and status["verified_at"]
    assert on_scratch(shlex.join(["zfs", "get", "-Hp", "-o", "value", "guid", name])).strip() == status["guid"]
    return name, int(bytes_sent)


def running_parts() -> str:
    return on_control(
        f"{odoo_compose()} ps -q db odoo worker reader | xargs docker inspect -f '{{{{.Id}}}} {{{{.State.StartedAt}}}}'"
    )


def first_backup_finished() -> bool:
    state = on_control(f"systemctl show --property=ActiveState --value {UNIT}").strip()
    return state == "inactive" and bool(backup_status().get("intact"))


def restore(name: str, destination: str) -> str:
    root = name.partition("@")[0].rsplit("/", 1)[0]
    return on_scratch(
        f"cd {RESTORE_CHECKOUT} && "
        f"LP_CONTROL_BACKUP_TARGET={shlex.quote(root)} env -u LP_CONTROL_BACKUP_RECEIVER "
        f"uv run --no-sync python -m launchplane.control_backup restore {shlex.quote(name)} {shlex.quote(destination)}"
    )


def test_nightly_control_backup_receives_incrementally_and_restores_the_decision_and_attachment() -> None:
    before = running_parts()
    assert len(before.splitlines()) == 4
    assert "No off-host copy yet" in odoo_shell("""
from odoo.addons.launchplane.home import control_backup_age
print(control_backup_age())
""")
    on_control(f"systemctl enable --now {TIMER}")
    try:
        wait_for(first_backup_finished, 120)
        first, full_bytes = received()
    finally:
        on_control(f"systemctl disable --now {TIMER}")

    before_defer = backup_status()
    on_control(f"cd {shlex.quote(odoo_directory())} && flock -x offline-backups/upgrade.lock systemctl start {UNIT}")
    deferred = backup_status()
    assert deferred["deferred"] and not deferred["intact"]
    assert (deferred["guid"], deferred["verified_at"]) == (before_defer["guid"], before_defer["verified_at"])
    fixture = record()
    on_control(f"systemctl start {UNIT}")
    second, delta_bytes = received()
    assert first != second and first.split("@")[0] == second.split("@")[0]
    assert 0 < delta_bytes < full_bytes
    assert running_parts() == before
    home = odoo_shell("""
admin = env["ir.config_parameter"].get_int("launchplane.production_admin")
products = env["launchplane.product"].with_user(admin)
control = products.search([("name", "=", "launchplane")]).id
print(next(row["backup"] for row in products.home_dashboard()["rows"] if row["id"] == control))
""")
    assert re.search(r"Data from .* · Verified ", home)

    proof = f"control-restore-{uuid4().hex[:12]}"
    remote = second.partition("@")[0].rsplit("/", 1)[0]
    digest, image = restore(second, proof).split()
    try:
        assert re.fullmatch(r"\S+@sha256:[a-f0-9]{64}", digest)
        assert re.fullmatch(r"ghcr\.io/cbusillo/launchplane-next@sha256:[a-f0-9]{64}", image)
        for reference in (digest, image):
            on_scratch(shlex.join(["docker", "pull", reference]))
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
