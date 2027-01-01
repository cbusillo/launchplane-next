import subprocess
from base64 import b64decode
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from launchplane.assistant import FILE_START, read_chat_file
from launchplane.docker_answers import CommandResult, ContainerHostError

STORED = f"ab/{'0' * 40}"


def start_of(path: Path, most: int) -> bytes:
    ran = subprocess.run(["/bin/sh", "-c", FILE_START, "sh", str(most), str(path)], capture_output=True, check=True)  # noqa: S603
    assert not ran.stderr
    return b64decode(ran.stdout)


def test_a_file_is_read_up_to_the_limit_and_a_missing_one_gives_nothing(tmp_path: Path) -> None:
    picture = tmp_path / "-n picture"
    picture.write_bytes(bytes(range(256)) * 40)

    assert start_of(picture, 20_000) == picture.read_bytes()
    assert start_of(picture, 100) == picture.read_bytes()[:100]
    assert start_of(tmp_path / "gone", 100) == b""


@pytest.mark.parametrize("found", ["", "../../etc/passwd", f"{STORED}/../../x", f"{STORED}\nmore"])
def test_only_a_name_odoo_gives_its_stored_files_is_opened(found: str) -> None:
    host: Any = Mock()
    host.run_in.return_value = CommandResult(0, found)

    assert read_chat_file((host, "web", "database"), 4, 7, 100) == ""
    assert [call.args[0] for call in host.run_in.call_args_list] == ["database"]


def test_a_site_that_cannot_be_read_is_not_taken_for_a_missing_file() -> None:
    host: Any = Mock()
    host.run_in.side_effect = [CommandResult(0, STORED), CommandResult(1, "")]

    with pytest.raises(ContainerHostError):
        read_chat_file((host, "web", "database"), 4, 7, 100)
