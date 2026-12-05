from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import requests

from tests import backup_fixture
from tests.backup_fixture import BackupPair, Bed, verify_pair


def resolve(_host: str) -> str:
    return "192.0.2.1"


def bed(number: int) -> Bed:
    return Bed(f"http://lp-tb{number}.shiny:8701", f"lp-control-tb{number}", f"lp-scratch-tb{number}", f"lp-tb{number}-host.shiny")


@pytest.mark.parametrize(
    "setting,value",
    [
        ("url", "https://production.shiny"),
        ("control", "production-control"),
        ("scratch", "production-scratch"),
        ("address", "production-scratch.shiny"),
    ],
)
@pytest.mark.parametrize("primary", [True, False])
def test_pair_refuses_a_nonallocated_setting(setting: str, value: str, primary: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    def prove(shell: list[str], command: str) -> str:
        number = int(shell[0][-3:])
        scratch = "scratch" in shell[0]
        return f"lp-tb{number}{'-host' if scratch else ''}\n192.0.2.1\nguests/lp-beds/tb{number + scratch}"

    monkeypatch.setattr(backup_fixture, "on_bed", prove)
    monkeypatch.setattr(backup_fixture.socket, "gethostbyname", resolve)
    first, second = bed(300), bed(302)
    verify_pair(first, second)
    with pytest.raises(ValueError):
        verify_pair(
            replace(first, **{setting: value}) if primary else first, second if primary else replace(second, **{setting: value})
        )


@pytest.mark.parametrize("helper", ["lp-control-tb300", "lp-scratch-tb300", "lp-control-tb302", "lp-scratch-tb302"])
def test_matching_helper_name_without_the_delegated_root_is_refused(helper: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def prove(shell: list[str], command: str) -> str:
        number = int(shell[0][-3:])
        scratch = "scratch" in shell[0]
        root = "guests/production" if shell[0] == helper else f"guests/lp-beds/tb{number + scratch}"
        return f"lp-tb{number}{'-host' if scratch else ''}\n192.0.2.1\n{root}"

    monkeypatch.setattr(backup_fixture, "on_bed", prove)
    monkeypatch.setattr(backup_fixture.socket, "gethostbyname", resolve)
    with pytest.raises(ValueError, match="delegated root"):
        verify_pair(bed(300), bed(302))


def test_listener_must_reject_a_client_without_a_certificate(monkeypatch: pytest.MonkeyPatch) -> None:
    def ping(*args: object, **kwargs: object) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response._content = b"OK"  # pyright: ignore[reportPrivateUsage]
        return response

    monkeypatch.setattr(requests.Session, "get", ping)
    with TemporaryDirectory(prefix="launchplane-backup-") as directory:
        pair = BackupPair(bed(300), bed(302), Path(directory), False)
        with pytest.raises(RuntimeError, match="without a certificate"):
            pair.verify_listener(pair.primary)


def test_two_copies_of_one_bed_are_not_a_pair() -> None:
    with pytest.raises(ValueError, match="distinct"):
        verify_pair(bed(300), bed(300))


@pytest.mark.parametrize("discard", [False, True])
def test_only_manual_cleanup_reactivates_the_previous_settings(discard: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    restored: list[Bed] = []
    commands: list[str] = []

    def run(shell: list[str], command: str) -> str:
        commands.append(command)
        return "owned" if "echo owned" in command else "configured" if "echo configured" in command else ""

    monkeypatch.setattr(backup_fixture, "on_bed", run)
    with TemporaryDirectory(prefix="launchplane-backup-") as directory:
        # clean removes the directory; TemporaryDirectory tolerates that.
        pair = BackupPair(bed(300), bed(302), Path(directory), discard)
        pair.clean(restored.append)
        assert restored == ([] if discard else list(pair.beds))
        assert any("cp " in command for command in commands) is not discard
        assert sum("rm -rf executor-tls/production" in command for command in commands) == 2
