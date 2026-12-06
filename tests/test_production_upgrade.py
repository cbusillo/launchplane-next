import os
import subprocess
from pathlib import Path

import pytest

from tests.test_production_release_branch import executable

UPGRADE = Path(__file__).resolve().parents[1] / "deploy/odoo/upgrade-offline"


@pytest.fixture
def production(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tools = tmp_path / "bin"
    tools.mkdir()
    executable(tools / "flock", "")
    executable(tools / "sync", "")
    executable(
        tools / "docker",
        """
printf '%s\n' "$*" >> "$CALLS"
case "$1:$*" in
    compose:*"ps -aq odoo") echo web ;;
    compose:*"ps -aq door") echo door ;;
    image:*inspect*) printf '%s\n' "${@: -1}" ;;
    inspect:*org.opencontainers.image.revision*) printf '%s\n' "$REVISION" ;;
    inspect:*) printf '%s\n' "$SERVING" ;;
    compose:*"config --format json") printf '{"services":{"odoo":{"image":"%s"},"worker":{"image":"%s"}}}\n' "$SERVING" "$SERVING" ;;
    run:*) exit 75 ;;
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
    (tmp_path / ".env").write_text(
        f"LAUNCHPLANE_PRODUCTION_REVISION={revision}\nLAUNCHPLANE_ODOO_IMAGE={serving}\nLAUNCHPLANE_CONTROL_DATASET=tank/control\n"
    )
    return tmp_path


def upgrade(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([UPGRADE, *args], capture_output=True, text=True, check=False)  # noqa: S603


@pytest.mark.parametrize("mode", [(), ("--new",)])
def test_manual_production_upgrade_cannot_select_another_image(production: Path, mode: tuple[str, ...]) -> None:
    result = upgrade(*mode, "sha256:" + "2" * 64)
    assert result.returncode != 0
    assert "cannot change the recorded image" in result.stderr
    assert not list((production / "offline-backups").glob("upgrade-*"))
    assert (production / "calls").read_text().splitlines() == ["compose ps -aq odoo"]


def test_same_image_production_recovery_closes_the_door_before_stopping_roles(production: Path) -> None:
    result = upgrade(os.environ["SERVING"])
    assert result.returncode == 91
    assert (production / "calls").read_text().splitlines()[-2:] == ["update --restart no door", "stop door"]
    assert (production / "offline-backups/pending").exists()


def test_host_backup_wait_leaves_the_control_site_open_and_creates_no_upgrade(production: Path) -> None:
    candidate = "sha256:" + "2" * 64
    (production / "private/host-backups").mkdir(parents=True)
    result = upgrade("--release", candidate, "2" * 40, "42", str(production), os.environ["REVISION"])
    assert result.returncode == 75
    assert not list((production / "offline-backups").glob("upgrade-*"))
    assert not (production / "offline-backups/pending").exists()
    calls = (production / "calls").read_text().splitlines()
    assert f"{os.environ['SERVING']} -c from launchplane.host_backup import require_control_backup" in calls[-1]
    assert "stop door" not in calls
