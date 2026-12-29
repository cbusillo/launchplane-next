import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_production_release_branch import executable

PRODUCTION = Path(__file__).resolve().parents[1] / "deploy/odoo/production"
OLD, NEW = "1" * 40, "2" * 40


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    deploy = tmp_path / "odoo"
    (deploy / "production").mkdir(parents=True)
    (deploy / "private").mkdir()
    for name in ("control-move", "door.sh", "host_files.py"):
        shutil.copy2(PRODUCTION / name, deploy / "production" / name)
    (deploy / "production/settings.py").write_text("print('door')")
    (deploy / "compose.yaml").write_text("old build")
    (deploy / "private/production-door.conf").write_text("door\n")
    (deploy / ".env").write_text("KEPT=1\n")
    tools = tmp_path / "tools"
    tools.mkdir()
    executable(
        tools / "docker",
        """case "$*" in
    *"ps -q"*) echo web ;;
    "inspect"*) echo image ;;
    "image inspect"*) cat "$SERVING" ;;
    "run "*) [[ ! -e "$STATE.stuck" ]] || exit 1; echo "$AFTER" > "$SERVING"; rm "$STATE"; exit "$RESULT" ;;
    *config*) cat > /dev/null < /dev/null ;;
esac""",
    )
    executable(tools / "flock", '[[ ! -e "$STATE.busy" ]]')
    for name in ("sync", "systemctl", "install"):
        executable(tools / name, "exit 0")
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("SERVING", str(tmp_path / "serving"))
    monkeypatch.setenv("STATE", str(deploy / "private/control-release.json"))
    (tmp_path / "serving").write_text(OLD)
    return deploy


def replaced(server: Path) -> Path:
    files = server / "private/control-release-files"
    for kind, words in (("previous", "old build"), ("next", "new build")):
        (files / kind / "production").mkdir(parents=True)
        shutil.copy2(PRODUCTION / "host_files.py", files / kind / "production")
        for name in ("control-move", "door.sh", "settings.py"):
            shutil.copy2(server / "production" / name, files / kind / "production")
        (files / kind / "compose.yaml").write_text(words)
    (files / "revision").write_text(NEW + "\n")
    (server / "compose.yaml").write_text("new build")
    return files


def resume(server: Path) -> int:
    return subprocess.run([server / "production/control-move", "--resume"], check=False).returncode  # noqa: S603


@pytest.mark.parametrize(("after", "result", "kept"), [(NEW, 0, "new build"), (OLD, 1, "old build")])
def test_the_servers_files_follow_the_build_that_serves_after_a_release(
    server: Path, monkeypatch: pytest.MonkeyPatch, after: str, result: int, kept: str
) -> None:
    files = replaced(server)
    (server / "private/control-release.json").write_text('{"working_image": "sha256:' + "3" * 64 + '"}')
    monkeypatch.setenv("AFTER", after)
    monkeypatch.setenv("RESULT", str(result))

    assert resume(server) == result
    assert (server / "compose.yaml").read_text() == kept
    assert (server / ".env").read_text() == "KEPT=1\n"
    assert not files.exists()


def test_the_new_files_stay_while_a_release_still_needs_them(server: Path) -> None:
    files = replaced(server)
    state = server / "private/control-release.json"
    state.write_text('{"working_image": "sha256:' + "3" * 64 + '"}')
    Path(f"{state}.stuck").touch()

    assert resume(server) == 1
    assert (server / "compose.yaml").read_text() == "new build"
    assert files.exists()


def test_files_put_in_place_before_a_release_was_saved_go_back_at_boot(server: Path) -> None:
    replaced(server)
    assert resume(server) == 0
    assert (server / "compose.yaml").read_text() == "old build"


def test_a_half_made_copy_of_the_files_never_replaces_the_servers_own(server: Path) -> None:
    files = replaced(server)
    (files / "revision").unlink()
    (server / "compose.yaml").write_text("old build")
    shutil.rmtree(files / "previous/production")

    assert resume(server) == 0
    assert (server / "compose.yaml").read_text() == "old build"
    assert (server / "production/control-move").exists()
    assert not files.exists()


def test_a_release_changes_nothing_while_an_emergency_repair_holds_the_site(server: Path) -> None:
    files = replaced(server)
    Path(f"{server}/private/control-release.json.busy").touch()

    assert resume(server) == os.EX_TEMPFAIL
    assert (server / "compose.yaml").read_text() == "new build"
    assert files.exists()
