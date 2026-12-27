import json
from pathlib import Path
from subprocess import CalledProcessError
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests import bed, bed_odoo, journey
from tests.journey import cleanup_call, retry_package_cleanup
from tests.journey_api import Receipt
from tests.journey_git import FixtureGit
from tests.journey_host import TAG, BedHost


def test_retirement_retries_an_incomplete_inventory_before_selecting_data(monkeypatch: pytest.MonkeyPatch) -> None:
    product = "fixture"
    data = {"product": product, "lane": "testing", "data_set": "original", "copy_of": None}
    incomplete: dict[str, object] = {"host_errors": {"scratch": "timeout"}, "data_sets": []}
    monkeypatch.setattr(bed, "ask", Mock(side_effect=[(200, incomplete), (200, {"data_sets": [data]})]))
    retire = Mock(return_value=(200, {}))
    monkeypatch.setattr(bed_odoo, "retire", retire)

    bed_odoo.retire_with_its_data(product, "testing")

    retire.assert_called_once_with(product, "testing", data["data_set"])


def test_cleanup_refuses_other_guest_with_the_reused_number(monkeypatch: pytest.MonkeyPatch) -> None:
    host = object.__new__(BedHost)
    host.owns_guest = True
    host.executor_active = False
    host.guest = 305
    host.name = "lp-tb304-lp-journey-expected-host"
    host.pool = "fixture-pool"
    remote, pbs = Mock(), Mock()
    foreign = [{"vmid": host.guest, "name": "another-run", "pool": host.pool, "tags": "lp-throwaway"}]
    monkeypatch.setattr(host, "require_booking", Mock())
    monkeypatch.setattr(host, "active_tasks", Mock(return_value=[]))
    monkeypatch.setattr(host, "inventory", Mock(return_value=foreign))
    monkeypatch.setattr(host, "pbs_change", pbs)
    monkeypatch.setattr(host, "remote", remote)
    with pytest.raises(RuntimeError):
        host.remove()
    pbs.assert_not_called()
    remote.assert_not_called()


def test_teardown_waits_for_the_fixture_verifier_before_deleting_the_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    host = object.__new__(BedHost)
    host.owns_guest = True
    host.executor_active = False
    host.guest = 319
    host.name = "fixture"
    host.pool = "fixture-pool"
    host.started = {}
    host.checked = set()
    host.receipt = Mock()
    guest = {"vmid": host.guest, "name": host.name, "pool": host.pool, "tags": TAG, "status": "stopped"}
    archive = {"ctime": 23}
    locked = RuntimeError("unable to acquire snapshot lock")
    remove = Mock(side_effect=[locked, locked, None])
    monkeypatch.setattr(host, "require_booking", Mock())
    monkeypatch.setattr(host, "active_tasks", Mock(return_value=[]))
    monkeypatch.setattr(host, "inventory", Mock(side_effect=[[guest], [guest], [guest], []]))
    monkeypatch.setattr(host, "archives", Mock(side_effect=[[archive], [archive], [archive], []]))
    monkeypatch.setattr(host, "remote", Mock())
    monkeypatch.setattr("tests.journey_host.sleep", Mock())
    monkeypatch.setattr(host, "pbs_change", remove)
    host.remove()
    remove.assert_called_with("delete", "snapshots", archive["ctime"])
    assert not host.owns_guest


def test_retirement_keeps_waiting_for_a_slow_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    host = object.__new__(BedHost)
    host.require_booking = Mock()
    elapsed = 0.0
    backup_duration = 180

    def advance(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    host.active_tasks = Mock(side_effect=lambda: [{"type": "vzdump"}] if elapsed < backup_duration else [])
    retire = Mock(return_value=True)
    monkeypatch.setattr("tests.journey_host.monotonic", lambda: elapsed)
    monkeypatch.setattr("tests.journey_host.sleep", advance)

    host.wait_to_retire(retire)

    retire.assert_called_once()
    assert elapsed >= backup_duration


def test_cleanup_receipt_keeps_the_failed_control_command() -> None:
    errors: list[str] = []
    refused = Mock(side_effect=CalledProcessError(1, ["fixture-control", "remove"]))
    cleanup_call(refused, errors, "remove fixture records")
    assert errors and "fixture-control" in errors[0]


def test_verification_does_not_run_while_proxmox_is_writing_an_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    host = object.__new__(BedHost)
    host.guest = 305
    archives = Mock(return_value=[])
    pbs = Mock()
    monkeypatch.setattr(host, "active_tasks", Mock(return_value=[{"type": "vzdump"}]))
    monkeypatch.setattr(host, "archives", archives)
    monkeypatch.setattr(host, "pbs_change", pbs)
    host.verify_archives()
    archives.assert_not_called()
    pbs.assert_not_called()


@pytest.mark.parametrize("same_head", [True, False])
def test_lost_merge_reply_recognizes_only_this_runs_checked_head(same_head: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = object.__new__(FixtureGit)
    fixture.changes = {3}
    fixture.revisions = {"own-head"}
    result = {"merged": True, "merge_commit_sha": "landed", "head": {"sha": "own-head" if same_head else "other-head"}}
    monkeypatch.setattr(fixture, "read", Mock(return_value=result))
    assert fixture.owns_merge("landed") == same_head
    assert ("landed" in fixture.revisions) == same_head


@pytest.mark.parametrize("settled", [True, False])
def test_package_retry_requires_readback_and_uses_the_last_fixture(
    settled: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous = tmp_path / "previous.jsonl"
    empty: list[str] = []
    remaining: list[str] = [] if settled else ["product"]
    events = [
        {"step": "fixture publishing", "answer": {"commit": "other-revision"}},
        {"step": "teardown", "answer": {"product": "lp-journey-bbbbbbbbbbbb-odoo", "errors": empty}},
        {"step": "guest and backup readback", "answer": {"left": empty}},
        {"step": "Odoo readback", "answer": {"remaining": remaining}},
        {"step": "fixture refs and PR readback", "answer": {"branches": empty}},
        {"step": "fixture publishing", "answer": {"commit": "fixture-revision"}},
        {"step": "teardown", "answer": {"product": "lp-journey-aaaaaaaaaaaa-site", "errors": ["package refused"]}},
    ]
    previous.write_text("".join(json.dumps(event) + "\n" for event in events))
    fixture = SimpleNamespace(revisions=set[str](), remove_package=Mock())
    prepare = Mock(return_value=fixture)
    monkeypatch.setattr(journey, "FixtureGit", prepare)
    helper = tmp_path / "gh"
    receipt = Receipt(tmp_path / "next.jsonl")
    settings = {"odoo_repo": "owner/lp-journey-odoo", "site_repo": "owner/lp-journey-site"}
    if not settled:
        with pytest.raises(RuntimeError):
            retry_package_cleanup(helper, settings, previous, receipt)
        prepare.assert_not_called()
        return
    retry_package_cleanup(helper, settings, previous, receipt)
    prepare.assert_called_once_with(helper, settings["site_repo"], "lp-journey-aaaaaaaaaaaa-site", receipt)
    assert fixture.revisions == {"fixture-revision"}
    fixture.remove_package.assert_called_once()
