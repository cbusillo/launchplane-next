from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path

import pytest

from launchplane.act import NeedsOperator
from launchplane.control_runner import require_legacy_idle


@pytest.mark.parametrize("filename", ["release.lock", "upgrade.lock"])
def test_the_control_move_leaves_the_legacy_holder_in_charge(tmp_path: Path, filename: str) -> None:
    legacy = tmp_path / "offline-backups"
    legacy.mkdir()
    with (legacy / filename).open("a") as active:
        flock(active, LOCK_EX | LOCK_NB)
        with pytest.raises(NeedsOperator, match="operation holds"):
            require_legacy_idle(tmp_path)
    require_legacy_idle(tmp_path)
    with (legacy / filename).open("a") as released:
        flock(released, LOCK_EX | LOCK_NB)
