import json
from pathlib import Path
from subprocess import CalledProcessError
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from tests import journey
from tests.journey import cleanup_call, retry_package_cleanup
from tests.journey_api import Receipt
from tests.journey_git import FixtureGit
from tests.journey_host import BedHost


def test_cleanup_refuses_other_guest_with_the_reused_number() -> None:
    host = SimpleNamespace(
        owns_guest=True,
        guest=305,
        name="lp-tb304-lp-journey-expected-host",
        pool="fixture-pool",
        require_booking=Mock(),
        active_tasks=Mock(return_value=[]),
        pbs_change=Mock(),
        remote=Mock(),
    )
    host.inventory = Mock(return_value=[{"vmid": host.guest, "name": "another-run", "pool": host.pool, "tags": "lp-throwaway"}])
    with pytest.raises(RuntimeError):
        BedHost.remove(cast(BedHost, host))
    host.pbs_change.assert_not_called()
    host.remote.assert_not_called()


def test_cleanup_receipt_keeps_the_failed_control_command() -> None:
    errors: list[str] = []
    refused = Mock(side_effect=CalledProcessError(1, ["fixture-control", "remove"]))
    cleanup_call(refused, errors, "remove fixture records")
    assert errors and "fixture-control" in errors[0]


def test_verification_does_not_run_while_proxmox_is_writing_an_archive() -> None:
    host = SimpleNamespace(
        guest=305,
        active_tasks=lambda: [{"type": "vzdump"}],
        archives=Mock(),
        pbs_change=Mock(),
    )
    BedHost.verify_archives(cast(BedHost, host))
    host.pbs_change.assert_not_called()


@pytest.mark.parametrize("same_head", [True, False])
def test_lost_merge_reply_recognizes_only_this_runs_checked_head(same_head: bool) -> None:
    fixture = SimpleNamespace(
        changes={3},
        revisions={"own-head"},
        read=Mock(
            return_value={"merged": True, "merge_commit_sha": "landed", "head": {"sha": "own-head" if same_head else "other-head"}}
        ),
    )
    assert FixtureGit.owns_merge(cast(FixtureGit, fixture), "landed") == same_head
    assert ("landed" in fixture.revisions) == same_head


@pytest.mark.parametrize("settled", [True, False])
def test_package_retry_requires_readback_and_uses_the_last_fixture(
    settled: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous = tmp_path / "previous.jsonl"
    events: list[tuple[str, dict[str, str | list[str]]]] = [
        ("fixture publishing", {"commit": "other-revision"}),
        ("teardown", {"product": "lp-journey-bbbbbbbbbbbb-odoo", "errors": []}),
        ("guest and backup readback", {"left": []}),
        ("Odoo readback", {"remaining": [] if settled else ["product"]}),
        ("fixture refs and PR readback", {"branches": []}),
        ("fixture publishing", {"commit": "fixture-revision"}),
        ("teardown", {"product": "lp-journey-aaaaaaaaaaaa-site", "errors": ["package refused"]}),
    ]
    previous.write_text("".join(json.dumps({"step": step, "answer": answer}) + "\n" for step, answer in events))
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
