import json
import os
import subprocess
from typing import Any

import pytest

from deploy.odoo.production.emergency import HALF_MERGED, NO_BACKUP
from tests.bed import on_control, optional_bed_fixture, wait_for

pytestmark = optional_bed_fixture(
    not os.getenv("LAUNCHPLANE_EMERGENCY_WATCH"), reason="needs a moved Launchplane site on a throwaway server"
)
DEPLOY = "/opt/launchplane-odoo/deploy/odoo"
FIXTURE = "/opt/step43"
SITE = "https://release-proof.invalid"
SERVICE = "launchplane-control-move.service"
SETTINGS = (
    f"export LAUNCHPLANE_RELEASE_GIT={FIXTURE}/source.git LAUNCHPLANE_RELEASE_IMAGE=127.0.0.1:5000/launchplane "
    f"CURL_CA_BUNDLE={FIXTURE}/ca.pem"
)
LANE = "--filter label=launchplane.product=launchplane --filter label=launchplane.lane=production"
# One point after each step that changes something, in the order the tool takes them.
CUTS = (
    "^systemctl stop ",
    "^docker run .*PROXMOX",
    "^sync -f private/release-status$",
    "^docker compose up",
    "^docker stop ",
    "^docker restart ",
    "^docker exec .* psql ",
    "^docker rename ",
    "^curl .*containers/create.name=launchplane-production-[a-z0-9]*$",
    "^docker exec .* shell ",
    "^curl .*-host-reader$",
    "^docker exec .* flock ",
    "^docker rm launchplane-production-",
    "^curl .*/running$",
)


def revision_of(name: str) -> str:
    return on_control(f"cut -d' ' -f1 {FIXTURE}/{name}").strip()


def serving() -> str:
    return on_control(f"curl -sS --max-time 10 --cacert {FIXTURE}/ca.pem '{SITE}/launchplane/release-status?revision=1'").strip()


def publish(name: str) -> str:
    revision, receipt = on_control(f"cat {FIXTURE}/{name}").split()
    updates = f"update refs/heads/main {revision}\\nupdate refs/heads/bed-suite-passed {receipt}\\n"
    on_control(f"printf '{updates}' | git -C {FIXTURE}/source.git update-ref --stdin")
    return revision


def control_move(name: str) -> str:
    revision = publish(name)
    on_control(f"{SETTINGS}; {DEPLOY}/production/control-move {revision}", timeout=300)
    return revision


def release(name: str) -> None:
    revision = control_move(name)

    def ended() -> bool:
        return not on_control(f"cat {DEPLOY}/private/control-release.json 2>/dev/null || true")

    wait_for(ended, 600)
    assert serving() == revision, on_control(f"journalctl -u {SERVICE} -n 40 -o cat")


def shows_back_soon() -> bool:
    route = on_control("docker exec launchplane-proxy cat /etc/traefik/launchplane/routes/production.launchplane.test.yml")
    return "http://launchplane-back-soon:" in route


def leave_stuck(name: str) -> None:
    on_control(f"systemd-run --unit=drill-{name} --working-directory={FIXTURE}/source.git python3 -m tests.emergency_watch {name}")
    control_move(name)
    wait_for(lambda: "active" not in on_control(f"systemctl show -P ActiveState drill-{name}").replace("inactive", ""), 600)
    assert on_control(f"cat {DEPLOY}/private/control-release.json"), on_control(f"journalctl -u drill-{name} -o cat")
    assert shows_back_soon() == (name == "before-switch")


def emergency(name: str, *, cut: str = "") -> subprocess.CompletedProcess[str]:
    if cut:
        on_control(f"cat > {FIXTURE}/cut", given=cut)
    path = f"PATH={FIXTURE}/cut-bin:$PATH"
    command = f'{SETTINGS}; {path} python3 {DEPLOY}/production/emergency.py {revision_of(name)} 2>&1; echo "exit $?"'
    said, _, status = on_control(command, timeout=600).rstrip().rpartition("exit ")
    print(said)  # noqa: T201 the drill's own record of what a person reads
    return subprocess.CompletedProcess(command, int(status), said)


def in_site(script: str) -> str:
    web = on_control(f"docker ps -q {LANE} --filter label=launchplane.part=web").strip()
    return on_control(f"docker exec -i {web} /odoo/odoo-bin shell --no-http --log-level=error", given=script).strip()


# A failed update's reason ends with what Odoo said. Launchplane keeps it on the request, and its own log leaves it out.
def every_release() -> str:
    return in_site(
        """
for row in env["launchplane.request"].search([("product", "=", "launchplane")], order="id"):
    answer = row.saved_answer or {}
    print("RELEASE", row.id, row.stands, answer.get("outcome"), answer.get("error") or row.error or "")
"""
    )


def write_today(words: str) -> None:
    in_site(
        f"""
env["ir.config_parameter"].set_str("launchplane.drill", {words!r})
file = env["ir.attachment"].search([("name", "=", "drill")]) or env["ir.attachment"].create({{"name": "drill"}})
file.raw = {words.encode()!r}
env.cr.commit()
"""
    )


def read_today() -> list[str]:
    said = in_site(
        """
print("DRILL", env["ir.config_parameter"].get_str("launchplane.drill"), sep="|")
print("DRILL", bytes(env["ir.attachment"].search([("name", "=", "drill")]).raw).decode(), sep="|")
"""
    )
    return [line.partition("|")[2] for line in said.splitlines() if line.startswith("DRILL|")]


def parts() -> dict[str, Any]:
    found = json.loads(on_control(f"docker inspect $(docker ps -aq {LANE})"))
    changed = ("launchplane.build", "launchplane.run-id", "org.opencontainers.image.revision")
    return {
        part["Name"]: {
            "command": part["Config"]["Cmd"],
            "settings": sorted(part["Config"]["Env"]),
            "labels": {key: value for key, value in part["Config"]["Labels"].items() if key not in changed},
            "mounts": sorted((mount["Destination"], mount["Source"], mount["RW"]) for mount in part["Mounts"]),
            "networks": sorted(part["NetworkSettings"]["Networks"]),
            "restart": part["HostConfig"]["RestartPolicy"],
            "user": part["Config"]["User"],
            "running": part["State"]["Running"],
        }
        for part in found
    }


def containers() -> str:
    return on_control(f"docker inspect --format '{{{{.Id}}}} {{{{.State.StartedAt}}}}' $(docker ps -aq {LANE})")


def last_release() -> str:
    return in_site('print(env["launchplane.request"].search([("product", "=", "launchplane")], order="id desc", limit=1).stands)')


@pytest.mark.isolated_bed(shared_as="emergency")
def test_a_build_that_cannot_release_is_replaced_on_todays_data() -> None:
    release("steady")
    on_control(f"curl -s -o /dev/null --cacert {FIXTURE}/ca.pem '{SITE}/auth_oauth/signin?access_token=drill-token'")
    assert "drill-token" not in on_control("for part in $(docker ps -aq); do docker logs $part 2>&1; done")
    release("mute")
    write_today("written on the build that cannot release")
    publish("repaired")
    with pytest.raises(subprocess.CalledProcessError):
        control_move("repaired")
    before = parts()

    assert emergency("steady").returncode == 0

    assert serving() == revision_of("steady")
    assert read_today() == ["written on the build that cannot release"] * 2
    assert parts() == before
    release("repaired")
    assert read_today() == ["written on the build that cannot release"] * 2


@pytest.mark.isolated_bed(shared_as="emergency")
def test_without_a_checked_backup_nothing_changes() -> None:
    before = containers()
    on_control(f"touch {FIXTURE}/backups/refuse")
    try:
        refused = emergency("steady")
    finally:
        on_control(f"rm {FIXTURE}/backups/refuse")

    assert NO_BACKUP in refused.stdout
    assert containers() == before
    assert serving() == revision_of("repaired")


@pytest.mark.isolated_bed(shared_as="emergency")
def test_data_that_may_be_half_merged_is_left_alone() -> None:
    before = containers()
    copy = "/srv/launchplane/data/drill"
    receipts = (
        f"echo '{{\"finished\": true}}' > {copy}/database/merge.json; echo '{{\"finished\": false}}' > {copy}/files/merge.json"
    )
    on_control(f"mkdir -p {copy}/database {copy}/files; touch {copy}/sealed; {receipts}")
    try:
        refused = emergency("steady")
    finally:
        on_control(f"rm -r {copy}")

    assert HALF_MERGED in refused.stdout
    assert containers() == before
    assert serving() == revision_of("repaired")


@pytest.mark.isolated_bed(shared_as="emergency")
def test_a_second_run_changes_nothing() -> None:
    before = containers()

    assert emergency("repaired").returncode == 0

    assert containers() == before


@pytest.mark.isolated_bed(shared_as="emergency")
def test_a_release_stuck_before_the_switch_is_ended_from_any_cut() -> None:
    write_today("written before the stuck release")
    leave_stuck("before-switch")

    for cut in CUTS:
        assert emergency("steady", cut=cut).returncode != 0, cut
        assert not on_control(f"cat {FIXTURE}/cut 2>/dev/null || true"), f"Nothing was cut at {cut}"
    assert emergency("steady").returncode == 0

    assert serving() == revision_of("steady")
    assert read_today() == ["written before the stuck release"] * 2
    assert last_release() == "failed"
    release("after-switch")
    assert read_today() == ["written before the stuck release"] * 2


@pytest.mark.isolated_bed(shared_as="emergency")
def test_a_release_stuck_after_the_switch_is_ended() -> None:
    write_today("written before the switched release")
    leave_stuck("later")

    assert emergency("steady").returncode == 0

    assert serving() == revision_of("steady")
    assert read_today() == ["written before the switched release"] * 2
    assert last_release() == "failed"
    release("last")


@pytest.mark.isolated_bed(shared_as="emergency")
def test_a_build_that_cannot_run_on_todays_data_leaves_back_soon_up() -> None:
    write_today("kept while Chris decides")
    database = on_control(f"docker ps -q {LANE} --filter label=launchplane.part=database").strip()
    rename = f"docker exec {database} psql -U postgres -d app -c 'ALTER TABLE launchplane_request RENAME COLUMN"
    on_control(f"{rename} waiting_for TO drill'")

    refused = emergency("steady")

    assert refused.returncode == 1
    assert "launchplane_request.waiting_for" in refused.stdout
    assert serving() not in (revision_of("steady"), revision_of("last"))
    on_control(f"docker start {database}; {rename} drill TO waiting_for'")
    assert emergency("last").returncode == 0
    assert read_today() == ["kept while Chris decides"] * 2
