import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from deploy.odoo.production.host_files import replace
from tests import bed
from tests.test_production_release_branch import commit, executable, git
from tests.watch import control_data_command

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
    if [[ -f $MOUNT_ROOT/renewing ]]; then
        [[ $5 != 0 ]] || exit 75
        rm "$MOUNT_ROOT/renewing"
    fi
    echo locked
fi >> "$MOUNT_ROOT/locks"
""",
    )
    executable(tools / "sync", "")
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
    compose:*"exec -T db "*"launchplane_odoo"*) [[ ! -e $MOUNT_ROOT/db-down ]] ;;
    ps:*"name=^/launchplane-control-backup$"*)
        if [[ -n ${BACKUP_CONTAINER:-} ]]; then
            if [[ "$2" == -aq ]]; then echo previous; else echo "previous $BACKUP_CONTAINER"; fi
        fi ;;
    rm:"rm previous") ;;
    inspect:*com.docker.compose.oneoff*) echo web ;;
    inspect:*'.Mounts'*'/volumes/data/filestore'*) echo "$MOUNT_ROOT/filestore" ;;
    inspect:*'.Mounts'*'/var/lib/postgresql/data'*) echo "$MOUNT_ROOT/database" ;;
    inspect:*'State.StartedAt'*'State.FinishedAt'*)
        if [[ -f $MOUNT_ROOT/restarted ]]; then echo '2 0'; else echo '1 0'; fi ;;
    image:*inspect*) printf '%s\n' "${@: -1}" ;;
    inspect:*org.opencontainers.image.revision*) printf '%s\n' "$REVISION" ;;
    inspect:*) printf '%s\n' "$SERVING" ;;
    compose:*"config --format json")
        selected=${LAUNCHPLANE_ODOO_IMAGE:-$SERVING}
        printf '{"services":{"odoo":{"image":"%s"},"worker":{"image":"%s"}}}\n' "$selected" "$selected" ;;
    run:*"--entrypoint /venv/bin/python "*)
        printf 'pbs\n' >> "$MOUNT_ROOT/locks"
        if [[ -n ${DB_FAILS_DURING_BACKUP:-} ]]; then touch "$MOUNT_ROOT/db-down"; fi
        if [[ -n ${RESTART_ON_EXEC:-} ]]; then touch "$MOUNT_ROOT/restarted"; fi
        if [[ -n ${RENEW_DURING_BACKUP:-} ]]; then touch "$MOUNT_ROOT/renewing"; fi
        if [[ -n ${PBS_TASK:-} ]]; then
            if [[ " $* " == *" $PBS_TASK "* ]]; then exit 1; fi
            printf 'PBS task %s\n' "$PBS_TASK"
        fi
        exit "${BACKUP_EXIT:-75}" ;;
    compose:*"ps -aq odoo worker reader") echo roles ;;
    compose:*"exec -T door test"*) [[ -n ${DOOR_SHOWS_CLOSED:-} ]] ;;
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


def test_guarded_test_read_waits_for_the_control_data_lock(installed_control: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shutil.copy2(UPGRADE, installed_control / "upgrade-offline")
    monkeypatch.setattr(bed, "CONTROL_SHELL", ["bash", "-c"])
    monkeypatch.setenv("LAUNCHPLANE_UPGRADE_LOCK_WAIT", "0")
    renewing = installed_control / "renewing"
    renewing.touch()
    command = control_data_command(str(installed_control), "cat")
    assert bed.on_control(command, given="control read\n") == "control read\n"
    assert not renewing.exists()


@pytest.fixture
def pbs_control(installed_control: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (installed_control / "private").mkdir()
    (installed_control / "private/production-sign-in.json").write_text("{}")
    (installed_control / "private/production-door.conf").touch()
    executable(installed_control / "bin/du", "echo 0")
    executable(installed_control / "bin/df", "echo Header; echo disk 0 0 9999999999")
    (installed_control / "executor-tls/control").mkdir(parents=True)
    for path in ("proxmox.token", "control/guest.json", "control/proxmox-ca.pem"):
        (installed_control / "executor-tls" / path).touch()
    (installed_control / "production").mkdir()
    (installed_control / "production/control-backup.py").touch()
    shutil.copy2(UPGRADE.parent / "production/host_files.py", installed_control / "production")
    source = installed_control / "offline-backups/release.git"
    package = source / "src/launchplane"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "host_tls.py").write_text("RENEW_BEFORE = 2\n")
    deployed = source / "deploy/odoo"
    deployed.mkdir(parents=True)
    (deployed / "compose.yaml").touch()
    git(source, "init", "-b", "main")
    git(source, "add", ".")
    monkeypatch.setenv("REVISION", commit(source, "Serving"))
    monkeypatch.setenv("CANDIDATE", commit(source, "Candidate"))
    return installed_control


def release_args(control: Path) -> list[str]:
    stage = control / "offline-backups/release.git/deploy/odoo"
    return ["--release", "sha256:" + "2" * 64, os.environ["CANDIDATE"], "42", str(stage), os.environ["REVISION"]]


@pytest.mark.parametrize("mode", [(), ("--new",)])
def test_manual_production_upgrade_cannot_select_another_image(installed_control: Path, mode: tuple[str, ...]) -> None:
    result = upgrade(*mode, "sha256:" + "2" * 64)
    assert result.returncode != 0
    assert "cannot change the recorded image" in result.stderr
    assert not list((installed_control / "offline-backups").glob("upgrade-*"))
    assert (installed_control / "calls").read_text().splitlines() == ["compose ps -aq odoo"]


@pytest.mark.parametrize("shows_closed", [True, False])
def test_the_door_stays_up_during_an_update_only_if_it_shows_it_is_closed(
    *, shows_closed: bool, installed_control: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if shows_closed:
        monkeypatch.setenv("DOOR_SHOWS_CLOSED", "1")
    assert upgrade(os.environ["SERVING"]).returncode != 0
    assert (installed_control / "private/release-status/closed").exists()
    calls = (installed_control / "calls").read_text().splitlines()
    assert ("stop door" in calls) != shows_closed
    assert ("compose ps -aq odoo worker reader" in calls) == shows_closed, "It didn't go on to stop Odoo."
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
    monkeypatch.setenv("BACKUP_EXIT", str(backup_exit))
    if web_restarted:
        monkeypatch.setenv("RESTART_ON_EXEC", "1")
    result = upgrade(*release_args(installed_control))
    assert result.returncode == (75 if delay else backup_exit)
    assert not list((installed_control / "offline-backups").glob("upgrade-*"))
    assert not (installed_control / "offline-backups/pending").exists()
    calls = (installed_control / "calls").read_text().splitlines()
    [executed] = [call for call in calls if call.startswith("run --rm -i --pull never")]
    assert f"{os.environ['SERVING']} {release_args(installed_control)[1]}" in executed
    assert "r750/database r750/filestore" in executed
    assert "stop door" not in calls
    assert "compose ps -q worker" not in calls
    assert (installed_control / "private/release-status/needs-person").exists() == (not delay)
    if backup_exit == 0:
        assert not (installed_control / "offline-backups/control-backup").exists()
    locks = (installed_control / "locks").read_text().splitlines()
    assert locks[locks.index("pbs") - 1 : locks.index("pbs") + 2] == ["unlocked", "pbs", "locked"]


@pytest.mark.parametrize("cached", [False, True])
def test_release_and_rollback_renew_with_their_own_threshold_despite_frozen_source(
    pbs_control: Path, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    source = pbs_control / "offline-backups/release.git"
    package = source / "src/launchplane"
    staged = source / "deploy/odoo"
    (staged / "host_access.py").write_text("from launchplane.host_tls import RENEW_BEFORE\nprint(RENEW_BEFORE)\n")

    def revision(threshold: int) -> str:
        (package / "host_tls.py").write_text(f"RENEW_BEFORE = {threshold}\n")
        git(source, "add", ".")
        return commit(source, "Change the renewal threshold")

    previous = revision(8)
    candidate = revision(12)
    if cached:
        runner = source.parent / "runner"
        shutil.copytree(staged, runner / "previous")
        (runner / "serving-revision").write_text(previous)
    revision(1)
    monkeypatch.setenv("PYTHONPATH", str(package.parent))
    monkeypatch.setenv("REVISION", previous)
    monkeypatch.setenv("BACKUP_EXIT", "0")
    (pbs_control / "private/production-door.conf").touch()
    executable(pbs_control / "bin/du", "echo 0")
    executable(pbs_control / "bin/df", "echo Header; echo disk 0 0 9999999999")

    result = upgrade("--release", "sha256:" + "2" * 64, candidate, "42", str(staged), previous)
    assert result.returncode == 91, result.stderr
    state = pbs_control / "offline-backups"
    work = state / (state / "pending").read_text().strip()
    installed = work / "installed"
    installed.mkdir()
    for tree, expected in (("next", 12), ("previous", 8)):
        replace(work / tree, installed)
        script = installed / "host_access.py"
        actual = subprocess.check_output([sys.executable, script], text=True)  # noqa: S603
        assert int(actual) == expected


@pytest.mark.parametrize("during_backup", [False, True])
def test_an_unresponsive_database_stops_release_before_shutdown(
    pbs_control: Path, monkeypatch: pytest.MonkeyPatch, during_backup: bool
) -> None:
    if during_backup:
        monkeypatch.setenv("DB_FAILS_DURING_BACKUP", "1")
        monkeypatch.setenv("BACKUP_EXIT", "0")
    else:
        (pbs_control / "db-down").touch()
    result = upgrade(*release_args(pbs_control))
    assert result.returncode == 75
    assert not (pbs_control / "offline-backups/pending").exists()
    assert not list((pbs_control / "offline-backups").glob("upgrade-*"))
    calls = (pbs_control / "calls").read_text()
    assert ("run --rm -i" in calls) == during_backup
    assert "stop door" not in calls


def test_release_checks_archive_space_before_starting_pbs(pbs_control: Path) -> None:
    executable(pbs_control / "bin/df", "echo Header; echo disk 0 0 1")

    result = upgrade(*release_args(pbs_control))

    assert result.returncode != 0
    assert "free bytes for its paired backup" in result.stderr
    assert "run --rm -i" not in (pbs_control / "calls").read_text()
    assert not (pbs_control / "offline-backups/pending").exists()


def test_completed_backup_is_rechecked_after_an_overlapping_renewal(pbs_control: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKUP_EXIT", "0")
    monkeypatch.setenv("RENEW_DURING_BACKUP", "1")
    monkeypatch.setenv("RESTART_ON_EXEC", "1")

    result = upgrade(*release_args(pbs_control))

    assert result.returncode == 75
    assert "The serving control or its data changed during the release backup." in result.stderr
    assert "stop door" not in (pbs_control / "calls").read_text()


def test_late_pbs_failure_is_observed_on_the_next_nightly_attempt(pbs_control: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    installed_control = pbs_control
    monkeypatch.setenv("PBS_TASK", "UPID:slow-pbs")
    args = release_args(installed_control)

    assert upgrade(*args).returncode == 75
    assert upgrade(*args).returncode == 1
    assert upgrade(*args).returncode == 75
    assert (installed_control / "private/release-status/needs-person").is_file()
    assert not (installed_control / "offline-backups/pending").exists()


def test_release_reports_an_absent_pbs_binding_before_proceeding(pbs_control: Path) -> None:
    (pbs_control / "executor-tls/control").rename(pbs_control / "unused-binding")
    result = upgrade(*release_args(pbs_control))

    assert "Skipping the control PBS check" in result.stderr
    assert "binding is absent" in result.stderr
    calls = (pbs_control / "calls").read_text().splitlines()
    assert "compose config --format json" in calls
    assert not any(call.startswith("run --rm -i --pull never") for call in calls)


def test_changed_control_backup_binding_does_not_reuse_the_previous_task(pbs_control: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PBS_TASK", "UPID:slow-pbs")
    args = release_args(pbs_control)

    assert upgrade(*args).returncode == 75
    (pbs_control / "executor-tls/control/guest.json").write_text('{"vmid": 302}')
    assert upgrade(*args).returncode == 75
    assert not (pbs_control / "private/release-status/needs-person").exists()


@pytest.mark.parametrize("stranded", ["created", "dead"])
def test_control_release_waits_for_a_running_backup_and_clears_a_stranded_check(
    pbs_control: Path, monkeypatch: pytest.MonkeyPatch, stranded: str
) -> None:
    calls = pbs_control / "calls"
    args = release_args(pbs_control)
    monkeypatch.setenv("BACKUP_CONTAINER", "running")

    assert upgrade(*args).returncode == 75
    assert "run --rm" not in calls.read_text()

    monkeypatch.setenv("BACKUP_CONTAINER", stranded)
    assert upgrade(*args).returncode == 75
    commands = calls.read_text()
    assert commands.index("rm previous\n") < commands.index("run --rm")


def test_paused_backup_needs_an_operator_without_stopping_the_site(pbs_control: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKUP_CONTAINER", "paused")
    args = release_args(pbs_control)

    assert upgrade(*args).returncode == 1
    assert (pbs_control / "private/release-status/needs-person").is_file()
    assert "stop door" not in (pbs_control / "calls").read_text()


@pytest.mark.parametrize(
    ("failure", "rejected"),
    [
        ("connection", False),
        ("invalid", True),
        ("migration", True),
        ("migration-connection", False),
        ("migration-trigger", True),
        ("killed", False),
    ],
)
def test_control_release_rejects_confirmed_failures_after_recovery(
    installed_control: Path, monkeypatch: pytest.MonkeyPatch, failure: str, rejected: bool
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
        "import logging, os, sys\nfrom psycopg2 import OperationalError\n"
        "def preload_registries(error):\n"
        "    try:\n"
        "        try: raise error\n"
        "        except OperationalError as cause: raise ValueError('update interrupted') from cause\n"
        "    except Exception: logging.getLogger('odoo.service.server').critical('Update failed', exc_info=True)\n"
        "    sys.exit(-1)\n"
        "class PendingTriggers(OperationalError):\n"
        "    pgcode = '55006'\n"
        "def main():\n"
        "    if os.getenv('SIGN_IN_FAILURE') == 'migration-trigger': preload_registries(PendingTriggers('pending triggers'))\n"
        "    if os.getenv('SIGN_IN_FAILURE') == 'migration': preload_registries(ValueError('invalid module'))\n"
        "    if os.getenv('SIGN_IN_FAILURE') == 'migration-connection': preload_registries(OperationalError('connection lost'))\n"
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
    compose:*" LAUNCHPLANE_MIGRATION=1 "*" ODOO_WRAPPER_PYTHON=/run/launchplane-sign-in-python "*" -d launchplane_odoo -u "*)
        case "$SIGN_IN_FAILURE" in
            migration|migration-connection|migration-trigger)
                LAUNCHPLANE_MIGRATION=1 exec "$TEST_PYTHON" production/sign-in-python odoo-bin.source ;;
            killed) exit 137 ;;
        esac ;;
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
    assert result.returncode != 0, result.stderr
    if failure == "connection":
        assert "lost its database connection" in result.stderr
    monkeypatch.delenv("SIGN_IN_FAILURE")
    recovered = upgrade("--restore")
    assert recovered.returncode == 0, recovered.stderr
    if not rejected:
        assert "production interrupted" in (work / "production-result").read_text()
        assert not (state / "rejected-production").exists()
    else:
        assert "production rolled-back" in (work / "production-result").read_text()
        assert (state / "rejected-production").read_text().strip() == revision
