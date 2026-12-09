import os
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from launchplane.overlay_copy import Overlay, copy_state, merge_native, metadata, parts_of, prepare_native, seal_all

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="OverlayFS extended attributes require Linux.")


def test_second_volume_resumes_after_the_first_volume_was_merged(tmp_path: Path) -> None:
    overlay = Overlay(tmp_path / "original" / "plain", tmp_path / "candidate")
    for name in ("database", "files"):
        base = overlay.base / name
        base.mkdir(parents=True)
        (base / "unchanged").write_text("preserved")
        (base / "obsolete").write_text("superseded")
        (base / "directory").mkdir()
        (base / "directory" / "obsolete").write_text("hidden by replacement")
    (overlay.base.parent / "owner").write_text("fixture/production")
    prepare_native(overlay, "fixture/production", ["database", "files"])
    database, files = parts_of(overlay)
    prepare_changes(database, tmp_path / "database-expected")
    prepare_changes(files, tmp_path / "files-expected")
    snapshot = "checked-fixture"
    for part in (database, files):
        expected = tmp_path / f"{part.base.name}-expected"
        part.save({"snapshot": snapshot, "expected": part.digest(expected), "finished": False})
    seal_all(overlay, snapshot)

    merge = Overlay.merge

    def interrupt_after_database(part: Overlay, snapshot: str) -> None:
        merge(part, snapshot)
        if part == database:
            raise InterruptedError

    with patch.object(Overlay, "merge", interrupt_after_database), pytest.raises(InterruptedError):
        merge_native(overlay)
    assert not (database.base / "obsolete").exists()
    assert (files.base / "obsolete").exists()

    merge_native(overlay)

    for part in (database, files):
        assert (part.base / "unchanged").read_text() == "preserved"
        assert not (part.base / "obsolete").exists()
        assert sorted(child.name for child in (part.base / "directory").iterdir()) == ["replacement"]
        assert (part.base / "linked").stat().st_ino == (part.base / "changed").stat().st_ino
        assert os.getxattr(part.base / "changed", "user.fixture") == b"preserved"
    assert copy_state(overlay) == "merged"


def prepare_changes(part: Overlay, expected: Path) -> None:
    deleted = part.upper / "obsolete"
    deleted.touch()
    set_attribute(deleted, "user.overlay.whiteout", b"y")
    changed = part.upper / "changed"
    changed.write_text("accepted")
    set_attribute(changed, "user.fixture", b"preserved")
    os.link(changed, part.upper / "linked")
    replacement = part.upper / "directory"
    replacement.mkdir()
    set_attribute(replacement, "user.overlay.opaque", b"y")
    (replacement / "replacement").write_text("accepted directory")

    shutil.copytree(part.base, expected)
    (expected / "obsolete").unlink()
    shutil.copy2(changed, expected / "changed")
    os.link(expected / "changed", expected / "linked")
    shutil.rmtree(expected / "directory")
    (expected / "directory").mkdir()
    shutil.copy2(replacement / "replacement", expected / "directory" / "replacement")
    metadata(changed, expected / "changed")
    metadata(replacement, expected / "directory")
    metadata(part.upper, expected)


def set_attribute(path: Path, name: str, value: bytes) -> None:
    if sys.platform != "linux":
        raise AssertionError("Overlay attributes must be written on Linux.")
    os.setxattr(path, name, value)
