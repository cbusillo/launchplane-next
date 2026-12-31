import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import bed
from tests.test_production_release_branch import executable
from tests.watch import control_data_command

UPGRADE = Path(__file__).resolve().parents[1] / "deploy/odoo/upgrade-offline"


@pytest.fixture
def installed_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tools = tmp_path / "bin"
    tools.mkdir()
    executable(
        tools / "flock",
        """if [[ -f $MOUNT_ROOT/renewing ]]; then
    [[ $5 != 0 ]] || exit 75
    rm "$MOUNT_ROOT/renewing"
fi
""",
    )
    executable(tools / "sync", "")
    executable(
        tools / "docker",
        """
printf '%s\n' "$*" >> "$CALLS"
case "$1:$*" in
    compose:*"ps -aq odoo") echo web ;;
    compose:*"ps -aq door") echo door ;;
    compose:*"ps -q worker") echo worker ;;
    image:*inspect*) printf '%s\n' "${@: -1}" ;;
    inspect:*) printf '%s\n' "$SERVING" ;;
    compose:*"config --format json")
        selected=${LAUNCHPLANE_ODOO_IMAGE:-$SERVING}
        printf '{"services":{"odoo":{"image":"%s"},"worker":{"image":"%s"}}}\n' "$selected" "$selected" ;;
    compose:*"ps -aq odoo worker reader") echo roles ;;
    compose:*"restart door") ;;
    ps:*"--filter name="*) ;;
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
    monkeypatch.setenv("CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("MOUNT_ROOT", str(tmp_path))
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


@pytest.mark.parametrize("mode", [(), ("--new",)])
def test_manual_production_upgrade_cannot_select_another_image(installed_control: Path, mode: tuple[str, ...]) -> None:
    result = upgrade(*mode, "sha256:" + "2" * 64)
    assert result.returncode != 0
    assert "cannot change the recorded image" in result.stderr
    assert not list((installed_control / "offline-backups").glob("upgrade-*"))
    assert (installed_control / "calls").read_text().splitlines() == ["compose ps -aq odoo"]


@pytest.mark.parametrize("shows_closed", [True, False])
def test_the_door_stays_up_during_an_update_only_if_it_refuses_a_write(*, shows_closed: bool, installed_control: Path) -> None:
    executable(installed_control / "bin/curl", f"echo {503 if shows_closed else 401}")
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


def test_sign_in_setup_that_loses_the_database_can_be_run_again(tmp_path: Path) -> None:
    lost = tmp_path / "odoo-bin"
    lost.write_text("from psycopg2 import OperationalError\nraise OperationalError('server closed the connection unexpectedly')\n")
    wrapper = UPGRADE.with_name("production") / "sign-in-python"
    result = subprocess.run([sys.executable, wrapper, lost], capture_output=True, text=True, check=False)  # noqa: S603
    assert result.returncode == os.EX_TEMPFAIL
    assert "lost its database connection" in result.stderr
