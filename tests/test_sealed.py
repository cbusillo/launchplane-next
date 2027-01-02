import subprocess
import sys
from pathlib import Path

import pytest

from launchplane.sealed import (
    ROOT_KEY_NAME,
    CannotOpen,
    fingerprint,
    lock,
    make_root_key,
    public_half,
    read_root_key,
    root_key_from,
    unlock,
)


def test_a_locked_value_opens_only_with_the_root_key_it_was_locked_for(tmp_path: Path) -> None:
    made = make_root_key(tmp_path)
    sealed = lock(b"example value", public_half(made))
    assert unlock(sealed, read_root_key(tmp_path)) == b"example value"
    (tmp_path / "another").mkdir()
    with pytest.raises(CannotOpen):
        unlock(sealed, make_root_key(tmp_path / "another"))


def test_the_same_value_looks_different_each_time_it_is_locked(tmp_path: Path) -> None:
    public = public_half(make_root_key(tmp_path))
    assert lock(b"example value", public) != lock(b"example value", public)


def test_a_root_key_is_never_replaced_and_only_its_owner_can_read_it(tmp_path: Path) -> None:
    make_root_key(tmp_path)
    before = (tmp_path / ROOT_KEY_NAME).read_bytes()
    with pytest.raises(FileExistsError):
        make_root_key(tmp_path)
    assert (tmp_path / ROOT_KEY_NAME).read_bytes() == before
    assert (tmp_path / ROOT_KEY_NAME).stat().st_mode & 0o777 == 0o600


def test_a_copy_of_the_root_key_shows_the_same_fingerprint(tmp_path: Path) -> None:
    made = make_root_key(tmp_path)
    copied = (tmp_path / ROOT_KEY_NAME).read_bytes() + b"\n"
    said = subprocess.run(
        [sys.executable, "-m", "launchplane.sealed"], input=copied, capture_output=True, check=True
    ).stdout.decode()
    assert said.strip() == fingerprint(public_half(made))
    assert copied.decode().strip() not in said


@pytest.mark.parametrize("damaged", ["", "not base64!", "QUJD"])
def test_a_damaged_value_or_root_key_is_an_error_that_names_no_value(tmp_path: Path, damaged: str) -> None:
    with pytest.raises(CannotOpen):
        unlock(damaged, make_root_key(tmp_path))
    with pytest.raises(CannotOpen):
        root_key_from(damaged.encode())
