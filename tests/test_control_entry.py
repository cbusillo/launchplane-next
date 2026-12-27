import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from launchplane import control_entry
from launchplane.act import Stopped
from launchplane.control_entry import Publication, check_publication


def test_control_candidate_must_match_its_qualified_workflow_attempt() -> None:
    publication = Publication(revision="a" * 40, run=42, attempt=2, build="control@sha256:" + "a" * 64)
    host = Mock()
    image = host.client.images.get.return_value
    image.labels = {
        "org.opencontainers.image.revision": publication.revision,
        "launchplane.run-id": str(publication.run),
        "launchplane.run-attempt": str(publication.attempt - 1),
    }
    with pytest.raises(Stopped):
        check_publication(host, publication)

    image.labels["launchplane.run-attempt"] = str(publication.attempt)
    check_publication(host, publication)


def test_control_backup_never_connects_using_a_different_guests_binding(tmp_path: Path) -> None:
    folder = tmp_path / "executor-tls" / "control"
    folder.mkdir(parents=True)
    facts = {"origin": "https://fixture.invalid", "node": "pve", "storage": "pbs", "vmid": 160, "hostname": "another-guest"}
    (folder / "guest.json").write_text(json.dumps(facts))
    with (
        patch.object(control_entry, "DEPLOYMENT", tmp_path),
        patch.object(control_entry, "gethostname", return_value="this-guest"),
        patch.object(control_entry.GuestBackup, "connect") as connect,
        pytest.raises(Stopped),
    ):
        control_entry.backup_binding()
    connect.assert_not_called()
