import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_production_release_branch import executable

UPGRADE = Path(__file__).resolve().parents[1] / "deploy/odoo/upgrade-offline"


@pytest.fixture
def installed_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tools = tmp_path / "bin"
    tools.mkdir()
    executable(
        tools / "flock",
        """if [[ $1 == -u ]]; then
    echo unlocked
else
    echo locked
fi >> "$MOUNT_ROOT/locks"
""",
    )
    executable(tools / "sync", "")
    executable(tools / "du", 'printf "1024\t%s\n" "${@: -1}"')
    executable(tools / "df", "printf 'Filesystem 1-blocks Used Available\nvolume 1000000000 0 1000000000\n'")
    executable(
        tools / "findmnt",
        """path=${@: -1}
printf 'r750/%s\n' "${path##*/}"
""",
    )
    executable(
        tools / "docker",
        """
printf '%s\n' "$*" >> "$CALLS"
case "$1:$*" in
    compose:*"ps -aq odoo") echo web ;;
    compose:*"ps -aq door") echo door ;;
    compose:*"ps -q db") echo db ;;
    compose:*"ps -q worker") echo worker ;;
    ps:*"name=^/launchplane-control-backup$"*)
        if [[ -n ${BACKUP_CONTAINER:-} ]]; then
            if [[ "$2" == -aq ]]; then echo previous; else echo "previous $BACKUP_CONTAINER"; fi
        fi ;;
    rm:"rm previous") ;;
    compose:*"exec -T db"*)
        case "${HOLD_READ:-}" in
            missing) exit 0 ;;
            failed) exit 1 ;;
        esac
        if [[ -f $MOUNT_ROOT/hold ]]; then echo true; else echo false; fi ;;
    inspect:*'.Mounts'*'/volumes/data/filestore'*) echo "$MOUNT_ROOT/filestore" ;;
    inspect:*'.Mounts'*'/var/lib/postgresql/data'*) echo "$MOUNT_ROOT/database" ;;
    inspect:*'State.StartedAt'*'State.FinishedAt'*)
        if [[ -f $MOUNT_ROOT/restarted ]]; then echo '2 0'; else echo '1 0'; fi ;;
    image:*inspect*) printf '%s\n' "${@: -1}" ;;
    inspect:*org.opencontainers.image.revision*) printf '%s\n' "$REVISION" ;;
    inspect:*) printf '%s\n' "$SERVING" ;;
    compose:*"config --format json")
        pin=${LAUNCHPLANE_ODOO_IMAGE:-$SERVING}
        printf '{"services":{"odoo":{"image":"%s"},"worker":{"image":"%s"}}}\n' "$pin" "$pin" ;;
    run:*"--entrypoint /venv/bin/python "*)
        printf 'pbs\n' >> "$MOUNT_ROOT/locks"
        if [[ -n ${RESTART_ON_EXEC:-} ]]; then touch "$MOUNT_ROOT/restarted"; fi
        if [[ -n ${HOLD_DURING_BACKUP:-} ]]; then touch "$MOUNT_ROOT/hold"; fi
        if [[ -n ${PBS_TASK:-} ]]; then
            if [[ " $* " == *" $PBS_TASK "* ]]; then exit 1; fi
            printf 'PBS task %s\n' "$PBS_TASK"
        fi
        exit "${BACKUP_EXIT:-75}" ;;
    update:*) ;;
    stop:*) exit 91 ;;
    *) exit 92 ;;
esac
""",
    )
    executable(tools / "systemctl", "exit 1")
    serving = "sha256:" + "1" * 64
    revision = "1" * 40
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("LAUNCHPLANE_UPGRADE_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("SERVING", serving)
    monkeypatch.setenv("REVISION", revision)
    monkeypatch.setenv("CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("MOUNT_ROOT", str(tmp_path))
    (tmp_path / "database").mkdir()
    (tmp_path / "filestore").mkdir()
    (tmp_path / ".env").write_text(
        f"LAUNCHPLANE_PRODUCTION_REVISION={revision}\nLAUNCHPLANE_ODOO_IMAGE={serving}\n"
        "LAUNCHPLANE_PUBLIC_ORIGIN=https://control.example\n"
    )
    return tmp_path


def upgrade(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([UPGRADE, *args], capture_output=True, text=True, check=False)  # noqa: S603


@pytest.fixture
def pbs_control(installed_control: Path) -> Path:
    (installed_control / "private").mkdir()
    (installed_control / "private/production-sign-in.json").write_text("{}")
    (installed_control / "executor-tls/control").mkdir(parents=True)
    for path in ("proxmox.token", "control/guest.json", "control/proxmox-ca.pem"):
        (installed_control / "executor-tls" / path).touch()
    (installed_control / "production").mkdir()
    (installed_control / "production/control-backup.py").touch()
    shutil.copy2(UPGRADE.parent / "production/host_files.py", installed_control / "production")
    return installed_control


@pytest.mark.parametrize("mode", [(), ("--new",)])
def test_manual_production_upgrade_cannot_select_another_image(installed_control: Path, mode: tuple[str, ...]) -> None:
    result = upgrade(*mode, "sha256:" + "2" * 64)
    assert result.returncode != 0
    assert "cannot change the recorded image" in result.stderr
    assert not list((installed_control / "offline-backups").glob("upgrade-*"))
    assert (installed_control / "calls").read_text().splitlines() == ["compose ps -aq odoo"]


def test_same_image_production_recovery_closes_the_door_before_stopping_roles(installed_control: Path) -> None:
    result = upgrade(os.environ["SERVING"])
    assert result.returncode == 91
    assert (installed_control / "calls").read_text().splitlines()[-2:] == ["update --restart no door", "stop door"]
    assert (installed_control / "offline-backups/pending").exists()


def test_offline_recovery_does_not_modify_an_enrolled_control_install(installed_control: Path) -> None:
    (installed_control / "self-state/gate/routes").mkdir(parents=True)
    result = upgrade(os.environ["SERVING"])
    assert result.returncode != 0
    assert not (installed_control / "offline-backups").exists()
    assert not (installed_control / "calls").exists()


def test_bed_upgrade_waits_for_the_worker_to_serve_before_finishing(installed_control: Path) -> None:
    image = os.environ["SERVING"]
    (installed_control / ".env").write_text(f"LAUNCHPLANE_ODOO_IMAGE={image}\n")
    state = installed_control / "offline-backups"
    work = state / "upgrade-12345678"
    work.mkdir(parents=True)
    (work / "serving-image").write_text(image)
    (state / "activating").write_text(work.name)
    tools = installed_control / "bin"
    executable(tools / "curl", "exit 0")
    executable(tools / "sleep", "exit 0")
    executable(
        tools / "docker",
        """
case "$1:$*" in
    compose:*"ps -aq odoo") echo web ;;
    compose:*"ps -q odoo") echo web ;;
    compose:*"ps -q worker") echo worker ;;
    compose:*"config --format json")
        printf '{"services":{"odoo":{"image":"%s"},"worker":{"image":"%s"}}}\n' "$SERVING" "$SERVING" ;;
    compose:*" port odoo 8069") echo 127.0.0.1:8701 ;;
    compose:*" up "*) ;;
    image:*inspect*) printf '%s\n' "$SERVING" ;;
    inspect:*) printf '%s running\n' "$SERVING" ;;
    exec:*) [[ -e worker-ready ]] ;;
    *) exit 92 ;;
esac
""",
    )

    assert upgrade(image).returncode != 0
    assert (state / "activating").read_text() == work.name

    (installed_control / "worker-ready").touch()
    assert upgrade(image).returncode == 0
    assert not (state / "activating").exists()


@pytest.mark.parametrize(
    ("backup_exit", "web_restarted", "delay"),
    [(1, False, False), (75, False, True), (125, False, False), (1, True, True), (0, True, True)],
)
def test_unfinished_pbs_backup_leaves_the_control_site_open(
    pbs_control: Path, monkeypatch: pytest.MonkeyPatch, backup_exit: int, web_restarted: bool, delay: bool
) -> None:
    installed_control = pbs_control
    candidate = "sha256:" + "2" * 64
    monkeypatch.setenv("BACKUP_EXIT", str(backup_exit))
    if web_restarted:
        monkeypatch.setenv("RESTART_ON_EXEC", "1")
    result = upgrade("--release", candidate, "2" * 40, "42", str(installed_control), os.environ["REVISION"])
    assert result.returncode == (75 if delay else backup_exit)
    assert not list((installed_control / "offline-backups").glob("upgrade-*"))
    assert not (installed_control / "offline-backups/pending").exists()
    calls = (installed_control / "calls").read_text().splitlines()
    [executed] = [call for call in calls if call.startswith("run --rm -i --pull never")]
    assert f"{os.environ['SERVING']} {candidate}" in executed
    assert "r750/database r750/filestore" in executed
    assert "stop door" not in calls
    assert "compose ps -q worker" not in calls
    assert (installed_control / "private/release-status/needs-person").exists() == (not delay)
    if backup_exit == 0:
        assert not (installed_control / "offline-backups/control-backup").exists()
    locks = (installed_control / "locks").read_text().splitlines()
    assert locks[locks.index("pbs") - 1 : locks.index("pbs") + 2] == ["unlocked", "pbs", "locked"]


def test_late_pbs_failure_is_observed_on_the_next_nightly_attempt(pbs_control: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    installed_control = pbs_control
    monkeypatch.setenv("PBS_TASK", "UPID:slow-pbs")
    args = ("--release", "sha256:" + "2" * 64, "2" * 40, "42", str(installed_control), os.environ["REVISION"])

    assert upgrade(*args).returncode == 75
    assert upgrade(*args).returncode == 1
    assert upgrade(*args).returncode == 75
    assert (installed_control / "private/release-status/needs-person").is_file()
    assert not (installed_control / "offline-backups/pending").exists()


def test_changed_control_backup_binding_does_not_reuse_the_previous_task(pbs_control: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PBS_TASK", "UPID:slow-pbs")
    args = ("--release", "sha256:" + "2" * 64, "2" * 40, "42", str(pbs_control), os.environ["REVISION"])

    assert upgrade(*args).returncode == 75
    (pbs_control / "executor-tls/control/guest.json").write_text('{"vmid": 302}')
    assert upgrade(*args).returncode == 75
    assert not (pbs_control / "private/release-status/needs-person").exists()


@pytest.mark.parametrize("stranded", ["created", "dead"])
def test_control_release_waits_for_a_running_backup_and_clears_a_stranded_check(
    pbs_control: Path, monkeypatch: pytest.MonkeyPatch, stranded: str
) -> None:
    calls = pbs_control / "calls"
    args = ("--release", "sha256:" + "2" * 64, "2" * 40, "42", str(pbs_control), os.environ["REVISION"])
    monkeypatch.setenv("BACKUP_CONTAINER", "running")

    assert upgrade(*args).returncode == 75
    assert "run --rm" not in calls.read_text()

    monkeypatch.setenv("BACKUP_CONTAINER", stranded)
    assert upgrade(*args).returncode == 75
    commands = calls.read_text()
    assert commands.index("rm previous\n") < commands.index("run --rm")


def test_paused_backup_needs_an_operator_without_stopping_the_site(pbs_control: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKUP_CONTAINER", "paused")
    args = ("--release", "sha256:" + "2" * 64, "2" * 40, "42", str(pbs_control), os.environ["REVISION"])

    assert upgrade(*args).returncode == 1
    assert (pbs_control / "private/release-status/needs-person").is_file()
    assert "stop door" not in (pbs_control / "calls").read_text()


def test_a_held_self_release_waits_before_backup_and_retries_the_same_candidate(pbs_control: Path) -> None:
    hold = pbs_control / "hold"
    hold.touch()
    args = ("--release", "sha256:" + "2" * 64, "2" * 40, "42", str(pbs_control), os.environ["REVISION"])
    calls = pbs_control / "calls"

    result = upgrade(*args)
    assert result.returncode == 75
    assert "releases are held" in result.stdout
    assert "pbs" not in (pbs_control / "locks").read_text().splitlines()
    assert "stop door" not in calls.read_text()

    hold.unlink()
    assert upgrade(*args).returncode == 75
    assert "pbs" in (pbs_control / "locks").read_text().splitlines()
    assert not (pbs_control / "private/release-status/needs-person").exists()


def test_a_hold_added_during_backup_leaves_the_serving_control_open(pbs_control: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOLD_DURING_BACKUP", "1")
    monkeypatch.setenv("BACKUP_EXIT", "0")
    state = pbs_control / "offline-backups"
    runner = state / "runner"
    (runner / "previous").mkdir(parents=True)
    (runner / "serving-revision").write_text(os.environ["REVISION"])
    staged = pbs_control / "staged"
    staged.mkdir()
    (pbs_control / "private/production-door.conf").touch()

    result = upgrade("--release", "sha256:" + "2" * 64, "2" * 40, "42", str(staged), os.environ["REVISION"])
    assert result.returncode == 75
    assert "releases are held" in result.stdout
    assert "stop door" not in (pbs_control / "calls").read_text()
    assert not (state / "pending").exists()
    assert not list(state.glob("upgrade-*"))


@pytest.mark.parametrize("unreadable", ["missing", "failed"])
def test_an_unreadable_hold_retries_without_rejecting_the_candidate_or_alerting_for_a_database_restart(
    pbs_control: Path, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    args = ("--release", "sha256:" + "2" * 64, "2" * 40, "42", str(pbs_control), os.environ["REVISION"])
    monkeypatch.setenv("HOLD_READ", unreadable)

    assert upgrade(*args).returncode == 75
    assert (pbs_control / "private/release-status/needs-person").is_file() == (unreadable == "missing")
    assert "pbs" not in (pbs_control / "locks").read_text().splitlines()

    monkeypatch.delenv("HOLD_READ")
    assert upgrade(*args).returncode == 75
    assert "pbs" in (pbs_control / "locks").read_text().splitlines()


@pytest.mark.parametrize(("failure", "status"), [("connection", 75), ("invalid", 1)])
def test_private_sign_in_interruption_does_not_reject_the_revision(
    installed_control: Path, monkeypatch: pytest.MonkeyPatch, failure: str, status: int
) -> None:
    source = UPGRADE.parent
    shutil.copy2(source / "configure-sign-in", installed_control)
    (installed_control / "production").mkdir()
    shutil.copy2(source / "production/settings.py", installed_control / "production")
    shutil.copy2(source / "production/sign-in-python", installed_control / "production")
    (installed_control / "production/door.conf").write_text("launchplane_navigation @SITE@ @PROXY@")
    private = installed_control / "private"
    private.mkdir()
    (private / "production-door.conf").touch()
    (private / "production-sign-in.json").write_text(
        '{"web_base_url":"https://control.example","proxy_address":"192.0.2.1",'
        '"admin_login":"admin@example.invalid","admin_name":"Proof",'
        '"authentik":{"base_url":"https://signin.example","client_id":"app","application_slug":"control"}}'
    )
    (installed_control / "control_archive.py").touch()
    state = installed_control / "offline-backups"
    work = state / "upgrade-12345678"
    work.mkdir(parents=True)
    (state / "pending").write_text(work.name)
    revision = "2" * 40
    image = "sha256:" + "2" * 64
    (work / "production-release").write_text(f"{revision} 42\n")
    (work / "source-image").write_text(os.environ["SERVING"])
    (work / "candidate-image").write_text(image)
    (work / "control.zip").touch()
    (work / "production-sign-in.json").write_text((private / "production-sign-in.json").read_text())
    (work / "production-door.conf").touch()
    (work / ".env").write_text((installed_control / ".env").read_text())
    runner = state / "runner"
    runner.mkdir()
    (runner / "host_files.py").touch()
    odoo = installed_control / "odoo"
    odoo.mkdir()
    (odoo / "__init__.py").touch()
    (odoo / "cli.py").write_text(
        "import os\nfrom psycopg2 import OperationalError\n"
        "def main():\n"
        "    if os.getenv('SIGN_IN_FAILURE') == 'connection': raise OperationalError('server closed the connection unexpectedly')\n"
        "    if os.getenv('SIGN_IN_FAILURE') == 'invalid': raise SystemExit('invalid sign-in')\n"
    )
    (installed_control / "odoo-bin.source").write_text("import odoo.cli\nodoo.cli.main()\n")
    monkeypatch.setenv("TEST_PYTHON", sys.executable)
    monkeypatch.setenv("SIGN_IN_FAILURE", failure)
    executable(installed_control / "bin/chown", "")
    executable(installed_control / "bin/chmod", "")
    executable(
        installed_control / "bin/docker",
        """
case "$1:$*" in
    compose:*"ps -aq odoo") echo web ;;
    compose:*"ps -aq door") echo door ;;
    compose:*"ps -q worker") echo worker ;;
    compose:*"ps -q odoo") echo web ;;
    compose:*"port odoo 8069") echo 127.0.0.1:8701 ;;
    compose:*"config --format json")
        selected=${LAUNCHPLANE_ODOO_IMAGE:-$SERVING}
        printf '{"services":{"odoo":{"image":"%s"},"worker":{"image":"%s"}}}\n' "$selected" "$selected" ;;
    image:*inspect*) printf '%s\n' "${@: -1}" ;;
    inspect:*State.Status*) printf '%s running\n' "$SERVING" ;;
    compose:*"ODOO_WRAPPER_PYTHON=/run/launchplane-sign-in-python"*"odoo odoo shell "*)
        exec "$TEST_PYTHON" production/sign-in-python odoo-bin.source shell ;;
    compose:*exec*|compose:*run*) cat >/dev/null ;;
    compose:*|update:*|stop:*|ps:*|exec:*) ;;
    *) exit 92 ;;
esac
""",
    )
    executable(
        installed_control / "bin/curl",
        """
case "$*" in
    *https://control.example/web) echo '303 https://control.example/authentik/login?redirect=/web' ;;
    *'%{http_code}'*) echo 401 ;;
esac
""",
    )
    result = upgrade(image)
    assert result.returncode == status, result.stderr
    assert (work / "check-failed").exists() == (failure == "invalid")
    if failure == "connection":
        assert "lost its database connection" in result.stderr
    monkeypatch.delenv("SIGN_IN_FAILURE")
    recovered = upgrade("--restore")
    assert recovered.returncode == 0, recovered.stderr
    if failure == "connection":
        assert "production interrupted" in (work / "production-result").read_text()
        assert not (state / "rejected-production").exists()
    else:
        assert "production rolled-back" in (work / "production-result").read_text()
        assert (state / "rejected-production").read_text().strip() == revision
