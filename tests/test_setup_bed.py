from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests import backup_fixture, bed, bed_setup


@pytest.mark.parametrize("reads", [["present"], ["", "previous-data"], ["", "", "old-website testing"]])
def test_bed_setup_refuses_leftovers_before_deployment(reads: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bed_setup.sys, "argv", ["setup-bed-tests"])
    monkeypatch.setattr(
        bed_setup.os,
        "environ",
        {
            "LAUNCHPLANE_URL": "http://bed.invalid:8701",
            "LAUNCHPLANE_SCRATCH_ADDRESS": "scratch.invalid",
        },
    )
    monkeypatch.setattr(backup_fixture, "on_bed", Mock(side_effect=reads))
    deploy = Mock()
    monkeypatch.setattr(bed_setup, "deploy", deploy)

    with pytest.raises(RuntimeError):
        bed_setup.main()

    deploy.assert_not_called()


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ((503, {"error": "Deadline expired"}), "Deadline expired"),
        ((200, {"host_errors": {"scratch": "timeout"}}), "timeout"),
    ],
)
def test_passing_tests_do_not_qualify_a_bed_with_an_incomplete_inventory(
    answer: tuple[int, dict[str, object]], reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bed_setup, "issue_bearer", Mock(return_value="fake-watch-token"))
    monkeypatch.setattr(bed_setup, "prepare_people_site", Mock())
    monkeypatch.setattr(bed_setup.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0)))
    monkeypatch.setattr(bed, "ask", Mock(return_value=answer))
    elapsed = 0.0

    def expire_deadline(_pause: float) -> None:
        nonlocal elapsed
        elapsed += 30

    monkeypatch.setattr(bed, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=expire_deadline))
    revoke = Mock()
    monkeypatch.setattr(bed_setup, "revoke_bearer", revoke)

    with pytest.raises(AssertionError, match=reason):
        bed_setup.run_tests(["control"], {}, {"LAUNCHPLANE_CONTROL_CONTAINER": "web"}, ["tests"])

    revoke.assert_called_once()
