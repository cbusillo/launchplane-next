from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path

import pytest

from launchplane import control_runner
from launchplane.act import NeedsOperator


@pytest.mark.parametrize("filename", ["release.lock", "upgrade.lock"])
def test_the_control_move_leaves_the_legacy_holder_in_charge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str) -> None:
    legacy = tmp_path / "offline-backups"
    legacy.mkdir()
    monkeypatch.setattr(control_runner, "DEPLOYMENT", tmp_path)
    with (legacy / filename).open("a") as active:
        flock(active, LOCK_EX | LOCK_NB)
        with pytest.raises(NeedsOperator, match="operation holds"), control_runner.control_turn():
            pytest.fail("The shared move ran while the legacy operation held its lock.")
    with control_runner.control_turn(), pytest.raises(NeedsOperator, match="operation holds"), control_runner.control_turn():
        pytest.fail("A second shared move ran while the first held the turn.")
