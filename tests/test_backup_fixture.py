import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import pytest
import requests

from tests import backup_fixture, test_bed_backup
from tests.backup_fixture import BackupPair, Bed, verify_pair


def resolve(_host: str) -> str:
    return "192.0.2.1"


def bed(number: int) -> Bed:
    return Bed(
        f"http://lp-tb{number}.shiny:8701",
        f"lp-control-tb{number}",
        f"lp-scratch-tb{number}",
        f"lp-tb{number}-host.shiny",
        str(UUID(int=300)),
    )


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
        if backup_fixture.ALLOCATION in command:
            return bed(number).label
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
        if backup_fixture.ALLOCATION in command:
            return bed(number).label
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


@pytest.mark.parametrize("helper", ["lp-control-tb300", "lp-scratch-tb300", "lp-control-tb302", "lp-scratch-tb302"])
@pytest.mark.parametrize("label", ["", str(UUID(int=1))])
def test_reallocated_bed_refuses_a_stale_row(helper: str, label: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def prove(shell: list[str], command: str) -> str:
        number = int(shell[0][-3:])
        if backup_fixture.ALLOCATION in command:
            return label if shell[0] == helper else bed(number).label
        scratch = "scratch" in shell[0]
        return f"lp-tb{number}{'-host' if scratch else ''}\n192.0.2.1\nguests/lp-beds/tb{number + scratch}"

    monkeypatch.setattr(backup_fixture, "on_bed", prove)
    monkeypatch.setattr(backup_fixture.socket, "gethostbyname", resolve)
    with pytest.raises(ValueError, match=f"{helper} has a missing or different allocation label"):
        verify_pair(bed(300), bed(302))


def test_old_row_without_allocation_label_is_refused() -> None:
    with pytest.raises(ValueError, match="allocation label"):
        verify_pair(replace(bed(300), label=""), bed(302))


def test_pair_refuses_rows_from_two_allocations() -> None:
    with pytest.raises(ValueError, match="different allocation labels"):
        verify_pair(bed(300), replace(bed(302), label=str(UUID(int=1))))


@pytest.mark.parametrize("missing", ["owner", "previous"])
def test_cleanup_reports_a_missing_control_record(missing: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def run(shell: list[str], command: str) -> str:
        if shell[0] == "lp-control-tb302" and f"/{missing}" in command:
            return ""
        return "owned" if "echo owned" in command else "configured" if "echo configured" in command else ""

    monkeypatch.setattr(backup_fixture, "on_bed", run)
    with (
        TemporaryDirectory(prefix="launchplane-backup-") as directory,
        pytest.raises(RuntimeError, match="lp-control-tb302: Missing"),
    ):
        BackupPair(bed(300), bed(302), Path(directory), False).clean(lambda _: None)


def test_cleanup_retry_restores_the_peer_after_reboot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    offline: str | None = None

    def run(shell: list[str], command: str) -> str:
        if shell[0] == offline:
            raise subprocess.CalledProcessError(255, shell)
        guest = tmp_path / shell[0]
        if command.startswith("systemctl stop"):
            return ""
        command = command.replace(backup_fixture.DEPLOY, str(guest / "deploy"))
        command = command.replace("/var/lib/", f"{guest}/var/lib/").replace("/run/", f"{guest}/run/")
        return subprocess.check_output(["sh", "-ec", command], text=True).strip()  # noqa: S603, S607

    monkeypatch.setattr(backup_fixture, "on_bed", run)
    with TemporaryDirectory(prefix="launchplane-backup-") as directory:
        pair = BackupPair(bed(300), bed(302), Path(directory), False)
        for allocated in pair.beds:
            for helper in (allocated.control, allocated.scratch):
                guest = tmp_path / helper
                (guest / "var/lib").mkdir(parents=True)
                (guest / "run").mkdir()
                deploy = guest / "deploy"
                deploy.mkdir()
                (deploy / ".env").write_text("ORIGINAL=1\n")
                guard = deploy / "upgrade-offline"
                guard.write_text('#!/bin/sh\nshift; exec "$@"\n')
                guard.chmod(0o700)
        pair.acquire()
        for allocated in pair.beds:
            lease = tmp_path / allocated.control / backup_fixture.LEASE.lstrip("/")
            deploy = tmp_path / allocated.control / "deploy"
            shutil.copyfile(deploy / ".env", lease / "previous")
            (deploy / ".env").write_text("FIXTURE=1\n")
            (deploy / "executor-tls/production").mkdir(parents=True)
            for helper in (allocated.control, allocated.scratch):
                shutil.rmtree(tmp_path / helper / "run")
                (tmp_path / helper / "run").mkdir()
        restored: list[Bed] = []
        cleanup = BackupPair(pair.primary, pair.peer, pair.directory, False)
        offline = pair.peer.control
        with pytest.raises(RuntimeError, match=pair.peer.control):
            cleanup.clean(restored.append)
        assert restored == [pair.primary]
        offline = None
        BackupPair(pair.primary, pair.peer, pair.directory, False).clean(restored.append)
        assert restored == list(pair.beds)
        for allocated in pair.beds:
            deploy = tmp_path / allocated.control / "deploy"
            assert (deploy / ".env").read_text() == "ORIGINAL=1\n"
            assert not (deploy / "executor-tls/production").exists()
            for helper in (allocated.control, allocated.scratch):
                assert not (tmp_path / helper / backup_fixture.LEASE.lstrip("/")).exists()


@pytest.mark.parametrize("identity", ["", "another-instance"])
def test_restored_attachment_refuses_http_200_from_the_wrong_copy(identity: str, monkeypatch: pytest.MonkeyPatch) -> None:
    response = requests.Response()
    response.status_code = 200
    response.headers[test_bed_backup.INSTANCE_HEADER] = identity
    response._content = b"invented backup attachment"  # pyright: ignore[reportPrivateUsage]
    monkeypatch.delenv("LAUNCHPLANE_BACKUP_BROWSER_WATCH", raising=False)

    def serving(_product: str, _data_set: str) -> str:
        return "expected-instance"

    def visit(_session: requests.Session, _product: str, _path: str) -> requests.Response:
        return response

    monkeypatch.setattr(test_bed_backup, "serving_instance", serving)
    monkeypatch.setattr(test_bed_backup, "visit_testing", visit)
    with pytest.raises(AssertionError):
        test_bed_backup.watch_testing("fixture", "expected-data", "expected-instance", "Restored", attachment="1")
    response.headers[test_bed_backup.INSTANCE_HEADER] = "expected-instance"
    test_bed_backup.watch_testing("fixture", "expected-data", "expected-instance", "Restored", attachment="1")
