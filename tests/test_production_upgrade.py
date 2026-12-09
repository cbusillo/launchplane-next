import os
import shutil
import subprocess
import sys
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
    executable(tools / "findmnt", "printf '%s\\n' 'r750/subvol-control-proof'")
    executable(
        tools / "docker",
        """
printf '%s\n' "$*" >> "$CALLS"
case "$1:$*" in
    compose:*"ps -aq odoo") echo web ;;
    compose:*"ps -aq door") echo door ;;
    compose:*"ps -q db") echo db ;;
    inspect:*'.Mounts'*) echo /run/proof ;;
    image:*inspect*) printf '%s\n' "${@: -1}" ;;
    inspect:*org.opencontainers.image.revision*) printf '%s\n' "$REVISION" ;;
    inspect:*) printf '%s\n' "$SERVING" ;;
    compose:*"config --format json")
        printf '{"services":{"odoo":{"image":"%s"},"worker":{"image":"%s"}}}\n' "$SERVING" "$SERVING" ;;
    compose:*"exec -T worker /venv/bin/python - "*) exit 75 ;;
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
        f"LAUNCHPLANE_PRODUCTION_REVISION={revision}\nLAUNCHPLANE_ODOO_IMAGE={serving}\n"
        "LAUNCHPLANE_PUBLIC_ORIGIN=https://control.example\n"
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


def test_pbs_backup_wait_leaves_the_control_site_open_and_creates_no_upgrade(production: Path) -> None:
    candidate = "sha256:" + "2" * 64
    (production / "private").mkdir()
    (production / "private/production-sign-in.json").write_text("{}")
    (production / "production").mkdir()
    (production / "production/control-backup.py").touch()
    result = upgrade("--release", candidate, "2" * 40, "42", str(production), os.environ["REVISION"])
    assert result.returncode == 75
    assert not list((production / "offline-backups").glob("upgrade-*"))
    assert not (production / "offline-backups/pending").exists()
    calls = (production / "calls").read_text().splitlines()
    assert "compose exec -T worker /venv/bin/python - " in calls[-1]
    assert f"{os.environ['SERVING']} {candidate}" in calls[-1]
    assert calls[-1].endswith("r750/subvol-control-proof r750/subvol-control-proof")
    assert "stop door" not in calls


@pytest.mark.parametrize(("failure", "status"), [("connection", 75), ("invalid", 1)])
def test_private_sign_in_interruption_does_not_reject_the_revision(
    production: Path, monkeypatch: pytest.MonkeyPatch, failure: str, status: int
) -> None:
    source = UPGRADE.parent
    shutil.copy2(source / "configure-sign-in", production)
    (production / "production").mkdir()
    shutil.copy2(source / "production/settings.py", production / "production")
    shutil.copy2(source / "production/sign-in-python", production / "production")
    (production / "production/door.conf").write_text("launchplane_navigation @SITE@ @PROXY@")
    private = production / "private"
    private.mkdir()
    (private / "production-door.conf").touch()
    (private / "production-sign-in.json").write_text(
        '{"web_base_url":"https://control.example","proxy_address":"192.0.2.1",'
        '"admin_login":"admin@example.invalid","admin_name":"Proof",'
        '"authentik":{"base_url":"https://signin.example","client_id":"app","application_slug":"control"}}'
    )
    (production / "control_archive.py").touch()
    state = production / "offline-backups"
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
    (work / ".env").write_text((production / ".env").read_text())
    runner = state / "runner"
    runner.mkdir()
    (runner / "host_files.py").touch()
    odoo = production / "odoo"
    odoo.mkdir()
    (odoo / "__init__.py").touch()
    (odoo / "cli.py").write_text(
        "import os\nfrom psycopg2 import OperationalError\n"
        "def main():\n"
        "    if os.getenv('SIGN_IN_FAILURE') == 'connection': raise OperationalError('connection lost')\n"
        "    if os.getenv('SIGN_IN_FAILURE') == 'invalid': raise SystemExit('invalid sign-in')\n"
    )
    (production / "odoo-bin.source").write_text("import odoo.cli\nodoo.cli.main()\n")
    monkeypatch.setenv("TEST_PYTHON", sys.executable)
    monkeypatch.setenv("SIGN_IN_FAILURE", failure)
    executable(production / "bin/chown", "")
    executable(production / "bin/chmod", "")
    executable(
        production / "bin/docker",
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
        production / "bin/curl",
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
