import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_production_release_branch import executable

PRODUCTION = Path(__file__).resolve().parents[1] / "deploy/odoo/production"
OLD, NEW = "1" * 40, "2" * 40
HANDOFF = '{"working_image": "sha256:' + "3" * 64 + '"}'
DOCKER = """active() { cat private/door/rules.conf 2>/dev/null || cat private/production-door.conf; }
echo "$*" >> "$CALLS"
if [[ $1 == run ]]; then cat > /dev/null; fi
case "$*" in
    "ps -q"*) echo web ;;
    "inspect"*) echo "sha256:$(printf '3%.0s' {1..64})" ;;
    "image inspect"*) cat "$SERVING" ;;
    "run "*" recover "*) ;;
    "run "*) [[ -z ${STUCK:-} ]] || exit 1; echo "$AFTER" > "$SERVING"; rm "$STATE"; exit "$RESULT" ;;
    *" --force-recreate door") active > "$DOOR" ;;
    *" exec -T door sh -c "*)
        if [[ -n ${UNSEEN:-} ]]; then echo other; fi
        cat private/production-door.conf production/session-headers.conf private/door/* || true ;;
    *" exec -T door pgrep "*) cat "$DOOR.workers" ;;
    *" exec -T door nginx -s reload")
        if [[ -z ${REFUSED:-} ]]; then active > "$DOOR"; echo "$RANDOM$RANDOM" > "$DOOR.workers"; fi ;;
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
    executable(tools / "curl", 'if [[ $* == *8780* ]]; then echo "$DOOR_ANSWER"; else [[ -z ${SILENT:-} ]] && cat "$SERVING"; fi')
    executable(tools / "flock", '[[ ! -e "$STATE.busy" ]]')
    executable(tools / "systemctl", 'case "$*" in *timer) echo inactive ;; *move.service) echo enabled ;; *) echo inactive ;; esac')
    for name in ("sync", "install", "mv"):
        code = 'case "$*" in */etc/systemd/*) ;; *) exec /bin/mv "$@" ;; esac' if name == "mv" else "exit 0"
        executable(tools / name, code)
    serving, door = tmp_path / "serving", tmp_path / "door"
    serving.write_text(OLD)
    door.write_text("old door\n")
    Path(f"{door}.workers").write_text("7\n8\n")
    settings = {
        "PATH": f"{tools}:{os.environ['PATH']}",
        "CALLS": str(tmp_path / "calls"),
        "SERVING": str(serving),
        "DOOR": str(door),
        "DOOR_ANSWER": NEW,
        "STATE": str(deploy / "private/control-release.json"),
        "AFTER": NEW,
        "RESULT": "0",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    return deploy


def control_move(server: Path, asked: str) -> int:
    return subprocess.run([server / "production/control-move", asked], check=False).returncode  # noqa: S603


def resume(server: Path) -> int:
    return control_move(server, "--resume")


def settings_read(calls: Path) -> list[str]:
    """Which installation each settings file handed to the driver came from."""
    made = [line for line in calls.read_text().splitlines() if "config --format json" in line]
    return ["new" if "control-release-files/files/compose.yaml" in line else "installed" for line in made]


def saved(server: Path) -> Path:
    state = server / "private/control-release.json"
    state.write_text(HANDOFF)
    return state


def installed(server: Path) -> tuple[str, str]:
    rules = server / "private/door/rules.conf"
    door = rules if rules.exists() else server / "private/production-door.conf"
    return (server / "compose.yaml").read_text(), door.read_text()


def test_the_servers_files_and_door_become_the_new_builds_once_it_serves(server: Path) -> None:
    saved(server)
    assert resume(server) == 0
    assert installed(server) == ("new", "new door\n")
    assert (server / ".env").read_text().startswith("KEPT=1\n")
    assert not (server / "private/control-release-files").exists()
    assert settings_read(Path(os.environ["CALLS"])) == ["new", "installed"]


@pytest.mark.parametrize(
    "why", ["went back", "needs a person", "door still closed", "no build answers", "emergency repair", "never saved"]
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
        case "no build answers":
            monkeypatch.setenv("SILENT", "1")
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
    (server / "private/door").mkdir()
    (server / "private/door/rules.conf").write_text("new door\n")
    (server / "private/door.before").write_text("old door\n")
    assert resume(server) == 0
    assert installed(server) == ("new", "new door\n")
    assert Path(os.environ["DOOR"]).read_text().strip() == "new door"


def test_a_door_that_does_not_answer_for_the_new_build_is_put_back(server: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved(server)
    monkeypatch.setenv("DOOR_ANSWER", OLD)
    assert resume(server) == 1
    assert installed(server) == ("new", "old door\n")
    assert Path(os.environ["DOOR"]).read_text().strip() == "old door"


@pytest.mark.parametrize("why", ["", "UNSEEN", "REFUSED"])
def test_the_door_is_replaced_only_when_it_cannot_take_the_new_rules_while_it_runs(
    server: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    saved(server)
    if why:
        monkeypatch.setenv(why, "1")
    assert resume(server) == 0
    assert Path(os.environ["DOOR"]).read_text() == "new door\n"
    assert ("--force-recreate door" in Path(os.environ["CALLS"]).read_text()) == bool(why)


def test_saved_rules_come_back_even_when_new_ones_cannot_be_written_out(server: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Path(os.environ["SERVING"]).write_text(NEW)
    (server / "private/door").mkdir()
    (server / "private/door/rules.conf").write_text("interrupted door\n")
    (server / "private/door.before").write_text("old door\n")
    (server / "private/control-release-files/files/production/settings.py").write_text("raise SystemExit(1)")
    assert resume(server) == 1
    assert installed(server)[1] == Path(os.environ["DOOR"]).read_text() == "old door\n"


def test_a_door_whose_rules_stay_the_same_is_left_alone(server: Path) -> None:
    saved(server)
    (server / "private/production-door.conf").write_text("new door\n")
    assert resume(server) == 0
    calls = Path(os.environ["CALLS"]).read_text()
    assert "nginx -s reload" not in calls
    assert "--force-recreate door" not in calls


def test_a_saved_release_never_runs_an_image_it_does_not_pin(server: Path) -> None:
    saved(server).write_text('{"working_image": "someone/else:latest"}')
    assert resume(server) == 1
    calls = Path(os.environ["CALLS"])
    assert not calls.exists() or "run --rm" not in calls.read_text()


def test_a_refused_build_never_stands_in_the_way_of_the_next_release(server: Path) -> None:
    assert control_move(server, OLD) == 0
    assert settings_read(Path(os.environ["CALLS"])) == ["installed", "installed"]


def test_asking_again_for_the_serving_build_reports_files_that_are_still_not_in_place(
    server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Path(os.environ["SERVING"]).write_text(NEW)
    monkeypatch.setenv("DOOR_ANSWER", OLD)
    assert control_move(server, NEW) == 1
    monkeypatch.setenv("DOOR_ANSWER", NEW)
    assert control_move(server, NEW) == 0
    assert installed(server) == ("new", "new door\n")
    assert not (server / "private/door.before").exists()


def test_a_new_door_is_asked_again_after_an_interruption(server: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Path(os.environ["SERVING"]).write_text(NEW)
    (server / "private/door.before").write_text("old door\n")
    (server / "private/production-door.conf").write_text("new door\n")
    monkeypatch.setenv("DOOR_ANSWER", OLD)
    assert resume(server) == 1
    assert installed(server)[1] == "old door\n"
