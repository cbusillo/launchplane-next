from datetime import UTC, datetime
from pathlib import Path
from sys import platform
from unittest.mock import Mock

import pytest

from launchplane.adoption import Adoption, check_source, observe_part
from launchplane.docker_answers import ContainerHostRefused
from launchplane.legacy_import import CheckedCapture
from launchplane.overlay_copy import CopyError, pair_digest, place_adoption

DATABASE, WEB, IMAGE = "a" * 64, "b" * 64, "sha256:" + "c" * 64
BUILD = "example.invalid/test/site@" + IMAGE
WHEN = datetime(2026, 1, 1, tzinfo=UTC)
PROJECT = "old-site"


@pytest.fixture
def legacy() -> dict[str, dict[str, object]]:
    return {
        part: {
            "Id": part,
            "Image": IMAGE,
            "Name": f"/{name}",
            "Config": {"Labels": {"com.docker.compose.project": PROJECT}},
            "HostConfig": {"RestartPolicy": {"Name": "no"}},
            "State": {
                "Status": "exited",
                "StartedAt": "2025-12-31T00:00:00Z",
                "FinishedAt": "2025-12-31T23:59:59Z",
            },
            "Mounts": [],
        }
        for part, name in ((DATABASE, "old-db"), (WEB, "old-web"))
    }


@pytest.fixture
def proof(legacy: dict[str, dict[str, object]]) -> Adoption:
    return Adoption(
        product="test-site",
        build=BUILD,
        settings="configured",
        address="https://site.example.invalid",
        docker_host="old-host",
        capture=CheckedCapture(registration=1, guest=302, volume="pbs:backup/ct/302/final", capture=WHEN, archive_sha256="f" * 64),
        project=PROJECT,
        database=observe_part(legacy.__getitem__, DATABASE, PROJECT)[0],
        web=observe_part(legacy.__getitem__, WEB, PROJECT)[0],
        web_name="old-web",
        port=8069,
        maintenance="e" * 64,
    )


@pytest.mark.parametrize("change", ["settings", "writer", "image", "new-writer", "restart-policy"])
def test_source_changes_refuse_the_same_live_adoption(legacy: dict[str, dict[str, object]], proof: Adoption, change: str) -> None:
    host = Mock()
    host.system_information.return_value = {"ID": "old-host"}
    host.client.containers.list.return_value = [Mock(id=DATABASE), Mock(id=WEB)]
    host.client.images.get.return_value.attrs = {"RepoDigests": [BUILD]}
    host.describe.side_effect = legacy.__getitem__
    check_source(host, proof)

    if change == "settings":
        legacy[WEB]["Config"] = {"Labels": {"com.docker.compose.project": PROJECT}, "Env": ["EXAMPLE=changed"]}
    elif change == "writer":
        legacy[DATABASE]["State"] = {"Status": "running"}
    elif change == "image":
        host.client.images.get.return_value.attrs = {"RepoDigests": ["old-unverified-tag"]}
    elif change == "restart-policy":
        legacy[WEB]["HostConfig"] = {"RestartPolicy": {"Name": "always"}}
    else:
        host.client.containers.list.return_value.append(Mock(id="d" * 64))
    with pytest.raises(ContainerHostRefused):
        check_source(host, proof)


@pytest.mark.skipif(platform != "linux", reason="Production staging uses Linux storage tools.")
def test_swapped_pair_does_not_publish_the_managed_copy(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    database, files = stage / "plain" / "database", stage / "plain" / "files"
    database.mkdir(parents=True)
    files.mkdir()
    (database / "lead").write_text("the last legacy lead")
    attachment = files / "lead-attachment"
    attachment.write_text("checked")
    checksum = pair_digest(stage / "plain")
    attachment.write_text("unrelated")
    target = tmp_path / "adopted"
    with pytest.raises(CopyError, match="filestore changed"):
        place_adoption(stage, target, "test-site/production", checksum)
    assert not target.exists()
    assert (database / "lead").read_text() == "the last legacy lead"


@pytest.mark.skipif(platform != "linux", reason="Production staging uses Linux storage tools.")
def test_repeated_placement_keeps_current_writes(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    database, files = stage / "plain" / "database", stage / "plain" / "files"
    database.mkdir(parents=True)
    files.mkdir()
    (database / "lead").write_text("last legacy lead")
    checksum = pair_digest(stage / "plain")
    target = tmp_path / "adopted"
    place_adoption(stage, target, "test-site/production", checksum)
    local = target / "plain" / "database" / "lead"
    local.write_text("new accepted lead")
    place_adoption(stage, target, "test-site/production", checksum)
    assert local.read_text() == "new accepted lead"
    assert (database / "lead").read_text() == "last legacy lead"
