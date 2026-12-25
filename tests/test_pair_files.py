from hashlib import sha1
from pathlib import Path

import pytest

from launchplane.pair_files import PairError, verify_attachments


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
