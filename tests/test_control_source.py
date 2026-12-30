from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from launchplane import control_entry, control_source
from launchplane.act import Waiting
from launchplane.control_source import SERVING_FILE, read_control_source
from launchplane.instance import InstanceState, RunningInstance

SERVING = RunningInstance(
    product="launchplane",
    lane="production",
    build="control:serving",
    container="serving",
    state=InstanceState.RUNNING,
    networks=(),
    data_set="live",
    generation="release",
    settings_revision="settings",
)


@pytest.fixture
def control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(control_source, "STATUS_DIRECTORY", tmp_path)
    monkeypatch.setattr(control_entry, "SOURCE", tmp_path / SERVING_FILE)
    monkeypatch.setattr(control_entry, "STATE", tmp_path / "control-release.json")
    control = Mock(serving=Mock(return_value=SERVING))
    control.host.system_information.return_value = {"ID": "own-server", "Name": "launchplane"}
    control.host.lane_storage.return_value.filesystem.return_value = "/dev/data"
    return control


def test_the_worker_reads_what_its_server_says_until_the_word_expires(control: Mock) -> None:
    control_entry.publish_source(control)

    now = datetime.now(UTC)
    found = read_control_source(now)
    assert found is not None
    assert (found.serving, found.docker, found.hostname, found.filesystem) == (SERVING, "own-server", "launchplane", "/dev/data")
    assert control_entry.SOURCE.stat().st_mode & 0o004, "The worker is another user."
    assert read_control_source(now + control_entry.SOURCE_LIFETIME + timedelta(seconds=1)) is None


def test_a_release_takes_the_word_back_and_none_is_given_until_it_ends(control: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    control_entry.publish_source(control)
    control_entry.STATE.touch()
    monkeypatch.setattr(control_entry, "PendingControlMove", Mock(side_effect=Waiting("The release goes on.")))
    with pytest.raises(Waiting):
        control_entry.resume(control)
    assert read_control_source(datetime.now(UTC)) is None

    control_entry.publish_source(control)
    assert read_control_source(datetime.now(UTC)) is None

    control_entry.STATE.unlink()
    control_entry.publish_source(control)
    assert read_control_source(datetime.now(UTC)) is not None
