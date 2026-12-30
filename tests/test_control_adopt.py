import os
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from deploy.odoo import host_access
from launchplane import control_adopt
from launchplane.docker_answers import CommandResult, ContainerHostRefused
from tests.test_production_release_branch import executable

ADOPT = Path(__file__).resolve().parents[1] / "deploy/odoo/production/adopt-control"


@pytest.mark.parametrize(
    ("closed", "arguments", "adopted", "reason"),
    [
        ('{"generation": "another release"}', [], True, "Finish it first"),
        ("", [], False, "Finish it first"),
        ("opening", ["--undo"], True, "may have started and written"),
        (None, [], True, "already adopted"),
        (None, ["--undo"], True, "already adopted"),
        (None, ["--undo"], False, "No unfinished adoption"),
        (None, [], False, "already holds a managed control site"),
    ],
)
def test_adoption_never_touches_a_control_site_that_may_hold_new_writes(
    tmp_path: Path, closed: str | None, arguments: list[str], *, adopted: bool, reason: str
) -> None:
    deploy = tmp_path / "deploy"
    for folder in ("production", "private/release-status", "offline-backups"):
        (deploy / folder).mkdir(parents=True)
    if closed is not None:
        (deploy / "private/release-status/closed").write_text(closed)
    fence = ":production/adopted.yaml" if adopted else ""
    (deploy / ".env").write_text(f"COMPOSE_FILE=compose.yaml:production/compose.yaml{fence}\n")
    tools = tmp_path / "tools"
    tools.mkdir()
    called = tmp_path / "called"
    executable(tools / "flock", "exit 0")
    executable(
        tools / "systemctl", 'case "$*" in *ActiveState*) echo inactive ;; *UnitFileState*) echo disabled ;; *) exit 9 ;; esac'
    )
    executable(
        tools / "docker", 'case "$1" in ps|volume) echo launchplane-data-adopted-control-database ;; *) touch "$CALLED" ;; esac'
    )
    settings = os.environ | {"PATH": f"{tools}:{os.environ['PATH']}", "CALLED": str(called)}
    command = deploy / "production/adopt-control"
    shutil.copy2(ADOPT, command)
    shutil.copy2(ADOPT.with_name("door.sh"), command.parent)

    result = subprocess.run([command, *arguments], capture_output=True, env=settings, text=True, check=False)  # noqa: S603

    assert result.returncode == 1
    assert reason in result.stderr
    assert not called.exists()


def test_adoption_copies_nothing_while_the_installed_site_still_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control_adopt, "read_container", Mock(return_value={}))
    host = Mock(find_container=Mock(return_value=Mock(status="running")))
    with pytest.raises(ContainerHostRefused, match="still running"):
        control_adopt.stopped_control_pair(host, "database", "web")


def test_a_refused_adoption_says_which_check_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    for step in ("clear", "stopped_control_pair", "place_pair", "update_pair"):
        monkeypatch.setattr(control_adopt, step, Mock())
    why = "The database does not store these fields as this build reads them: a.b."
    host, proxy = Mock(run_in=Mock(return_value=CommandResult(1, why))), Mock()
    with pytest.raises(ContainerHostRefused, match=re.escape(why)):
        control_adopt.adopt(host, proxy, control_adopt.InstalledSite("build", "host", "database", "web"))
    proxy.switch.assert_not_called()


def test_host_renewal_follows_the_control_site_after_adoption(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = {"ps": b"control-web\n", "inspect": b"control-data\n", "exec": b"paired|tcp://host:2376\n"}
    asked: list[tuple[str, ...]] = []

    def checked(*command: str, why: str) -> bytes:
        assert why
        asked.append(command[len(host_access.DOCKER) :])
        return replies[asked[-1][0]]

    monkeypatch.setattr(host_access, "checked", checked)

    assert host_access.roles() == ["control-web", "control-web-background-service"]
    assert host_access.attached() == [("paired", "tcp://host:2376")]
    assert asked[-1][1] == "launchplane-production-database-control-data"


@pytest.mark.parametrize("running", [b"earlier\ncandidate\n", b"candidate\n"])
def test_host_renewal_waits_while_a_control_release_is_unfinished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, running: bytes
) -> None:
    (tmp_path / "private/release-status").mkdir(parents=True)
    (tmp_path / "private/release-status/closed").touch()
    monkeypatch.setattr(host_access, "CONTROL", tmp_path)
    monkeypatch.setattr(host_access, "checked", Mock(return_value=running))
    with pytest.raises(host_access.RenewalFailed, match="tried again"):
        host_access.roles()
