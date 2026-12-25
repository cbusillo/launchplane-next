import shutil
from hashlib import sha1
from pathlib import Path
from unittest.mock import Mock

import pytest

from launchplane.pair_files import PairError, copy_filestore, verify_attachments


def stored(filestore: Path, content: bytes) -> tuple[str, str]:
    checksum = sha1(content, usedforsecurity=False).hexdigest()
    name = f"{checksum[:2]}/{checksum}"
    (filestore / checksum[:2]).mkdir(exist_ok=True)
    (filestore / name).write_bytes(content)
    return name, checksum


def test_the_loader_refuses_a_copy_whose_attachment_file_is_missing_or_changed(tmp_path: Path) -> None:
    rows = [stored(tmp_path, b"invoice"), stored(tmp_path, b"photo")]
    verify_attachments(tmp_path, rows)
    changed, _ = rows[0]
    (tmp_path / changed).write_bytes(b"another invoice")
    with pytest.raises(PairError, match=changed):
        verify_attachments(tmp_path, rows)
    (tmp_path / changed).unlink()
    with pytest.raises(PairError, match=changed):
        verify_attachments(tmp_path, rows)


def test_the_serving_site_can_replace_an_attachment_while_the_practice_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, target = tmp_path / "site", tmp_path / "practice" / "files" / "app"
    source.mkdir()
    captured = stored(source, b"invoice")
    copy = shutil.copyfile
    monkeypatch.setattr("os.chown", Mock())

    def copy_during_change(item: Path, destination: Path) -> None:
        copy(item, destination)
        if item == source / captured[0]:
            item.unlink()
            stored(source, b"new invoice")

    monkeypatch.setattr(shutil, "copyfile", copy_during_change)
    copy_filestore(source, target)
    verify_attachments(target, [captured])
    assert not (source / captured[0]).exists()
    assert [file.read_bytes() for file in source.glob("*/*")] == [b"new invoice"]
    later = tmp_path / "later" / "files" / "app"
    copy_filestore(source, later)
    with pytest.raises(PairError):
        verify_attachments(later, [captured])
