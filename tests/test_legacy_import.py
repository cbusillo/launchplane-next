from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tarfile import TarInfo
from tarfile import open as tar_open

import pytest

from launchplane.legacy_import import CheckedCapture, LegacyImportError, legacy_archive, legacy_snapshot


@pytest.fixture
def staged(tmp_path: Path) -> str:
    packed = BytesIO()
    with tar_open(fileobj=packed, mode="w") as tar:
        for name in ("plain", "plain/database", "plain/files"):
            tar.addfile(TarInfo(name))
    archive = packed.getvalue()
    receipt = (
        CheckedCapture(
            registration=42,
            guest=301,
            volume="fixture:backup/ct/301/capture",
            capture=datetime.now(UTC),
            archive_sha256=sha256(archive).hexdigest(),
        )
        .model_dump_json()
        .encode()
    )
    digest = sha256(receipt).hexdigest()
    folder = tmp_path / digest
    folder.mkdir()
    (folder / "checked.json").write_bytes(receipt)
    (folder / "plain.tar").write_bytes(archive)
    return digest


def test_capture_and_data_pair_are_bound_to_the_request(tmp_path: Path, staged: str) -> None:
    first = legacy_snapshot(tmp_path, staged, "example", 42, "first")
    again = legacy_snapshot(tmp_path, staged, "example", 42, "second")
    assert first.guid == again.guid and first.created == again.created
    assert first.facts.generation != again.facts.generation
    with legacy_archive(tmp_path, again) as stream:
        assert b"".join(stream) == (tmp_path / staged / "plain.tar").read_bytes()
    with pytest.raises(LegacyImportError, match="registration"):
        legacy_snapshot(tmp_path, staged, "example", 43, "first")
    (tmp_path / staged / "checked.json").write_bytes((tmp_path / staged / "checked.json").read_bytes() + b" ")
    with pytest.raises(LegacyImportError, match="receipt has changed"):
        legacy_snapshot(tmp_path, staged, "example", 42, "first")


def test_changed_pair_is_refused_before_any_bytes_are_delivered(tmp_path: Path, staged: str) -> None:
    source = legacy_snapshot(tmp_path, staged, "example", 42, "request")
    (tmp_path / staged / "plain.tar").write_bytes(b"other database or files")
    with pytest.raises(LegacyImportError, match="no longer match"), legacy_archive(tmp_path, source):
        pytest.fail("The unverified pair was opened for delivery.")
