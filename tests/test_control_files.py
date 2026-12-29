import os
import shutil
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest

from tests.test_production_release_branch import executable

PRODUCTION = Path(__file__).resolve().parents[1] / "deploy/odoo/production"
OLD, NEW = "1" * 40, "2" * 40
HANDOFF = '{"working_image": "sha256:' + "3" * 64 + '"}'
DOCKER = """echo "$*" >> "$CALLS"
case "$*" in
    "ps -q"*) printf '%b' "$WEBS" ;;
    "compose ps -q door") echo door ;;
    *door.config*) cat "$DOOR" ;;
    "inspect"*) echo image ;;
    "image inspect"*) cat "$SERVING" ;;
    "run "*) [[ -z ${STUCK:-} ]] || exit 1; echo "$AFTER" > "$SERVING"; rm "$STATE"; exit "$RESULT" ;;
    *" up -d "*) grep -o 'DOOR_CONFIG=.*' .env | cut -d= -f2 > "$DOOR" ;;
esac"""


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    deploy = tmp_path / "odoo"
    aside = deploy / "private/control-release-files"
    for folder, words in ((deploy, "old"), (aside / "files", "new")):
        (folder / "production").mkdir(parents=True)
        for name in ("control-move", "door.sh", "host_files.py", "launchplane-control-move.service"):
            shutil.copy2(PRODUCTION / name, folder / "production" / name)
        for name in ("launchplane-odoo.service", "launchplane-host-renewal.service", "launchplane-host-renewal.timer"):
            shutil.copy2(PRODUCTION.parent / name, folder / name)
        (folder / "production/settings.py").write_text(f"print('{words} door')")
        (folder / "production/session-headers.conf").write_text("headers\n")
        (folder / "compose.yaml").write_text(words)
    (aside / "revision").write_text(NEW + "\n")
    (deploy / "private/production-door.conf").write_text("old door\n")
    (deploy / "private/production-sign-in.json").write_text('{"web_base_url": "https://control.example"}')
    (deploy / ".env").write_text("KEPT=1\n")
    tools = tmp_path / "tools"
    tools.mkdir()
    executable(tools / "docker", DOCKER)
    executable(tools / "curl", 'echo "$DOOR_ANSWER"')
    executable(tools / "flock", '[[ ! -e "$STATE.busy" ]]')
    for name in ("sync", "systemctl", "install", "mv"):
        code = 'case "$*" in */etc/systemd/*) ;; *) exec /bin/mv "$@" ;; esac' if name == "mv" else "exit 0"
        executable(tools / name, code)
    serving, door = tmp_path / "serving", tmp_path / "door"
    serving.write_text(OLD)
    door.write_text(sha256(b"old door\nheaders\n").hexdigest())
    settings = {
        "PATH": f"{tools}:{os.environ['PATH']}",
        "CALLS": str(tmp_path / "calls"),
        "SERVING": str(serving),
        "DOOR": str(door),
        "DOOR_ANSWER": NEW,
        "STATE": str(deploy / "private/control-release.json"),
        "WEBS": "web\\n",
        "AFTER": NEW,
        "RESULT": "0",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    return deploy


def resume(server: Path) -> int:
    return subprocess.run([server / "production/control-move", "--resume"], check=False).returncode  # noqa: S603


def saved(server: Path) -> Path:
    state = server / "private/control-release.json"
    state.write_text(HANDOFF)
    return state


def installed(server: Path) -> tuple[str, str]:
    return (server / "compose.yaml").read_text(), (server / "private/production-door.conf").read_text()


def test_the_servers_files_and_door_become_the_new_builds_once_it_serves(server: Path) -> None:
    saved(server)
    assert resume(server) == 0
    assert installed(server) == ("new", "new door\n")
    assert (server / ".env").read_text().startswith("KEPT=1\n")
    assert not (server / "private/control-release-files").exists()
    [made] = [line for line in Path(os.environ["CALLS"]).read_text().splitlines() if "config --format json" in line]
    assert "control-release-files/files/compose.yaml" in made


@pytest.mark.parametrize(
    "why", ["went back", "needs a person", "door still closed", "two builds run", "emergency repair", "never saved"]
)
def test_the_servers_files_stay_as_they_were_until_the_new_build_serves(
    server: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    state = server / "private/control-release.json" if why == "never saved" else saved(server)
    match why:
        case "went back":
            monkeypatch.setenv("AFTER", OLD)
            monkeypatch.setenv("RESULT", "1")
        case "needs a person":
            monkeypatch.setenv("STUCK", "1")
        case "door still closed":
            (server / "private/release-status").mkdir()
            (server / "private/release-status/closed").touch()
        case "two builds run":
            monkeypatch.setenv("WEBS", "one\\ntwo\\n")
        case "emergency repair":
            Path(f"{state}.busy").touch()
        case _:
            assert not state.exists()
    result = resume(server)
    assert installed(server) == ("old", "old door\n")
    assert (server / "private/control-release-files/revision").exists()
    assert result == {"emergency repair": os.EX_TEMPFAIL, "door still closed": 0, "never saved": 0}.get(why, 1)


def test_an_interrupted_change_of_the_servers_files_finishes_at_the_next_boot(server: Path) -> None:
    Path(os.environ["SERVING"]).write_text(NEW)
    (server / "compose.yaml").write_text("new")
    (server / "private/production-door.conf").write_text("new door\n")
    assert resume(server) == 0
    assert installed(server) == ("new", "new door\n")
    assert Path(os.environ["DOOR"]).read_text().strip() == sha256(b"new door\nheaders\n").hexdigest()


def test_a_door_that_does_not_answer_for_the_new_build_is_put_back(server: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved(server)
    monkeypatch.setenv("DOOR_ANSWER", OLD)
    assert resume(server) == 1
    assert installed(server) == ("new", "old door\n")
    assert Path(os.environ["DOOR"]).read_text().strip() == sha256(b"old door\nheaders\n").hexdigest()


def test_a_saved_release_never_runs_an_image_it_does_not_pin(server: Path) -> None:
    saved(server).write_text('{"working_image": "someone/else:latest"}')
    assert resume(server) == 1
    calls = Path(os.environ["CALLS"])
    assert not calls.exists() or "run --rm" not in calls.read_text()
