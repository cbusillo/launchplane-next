from datetime import UTC, datetime
from pathlib import PurePosixPath
from unittest.mock import Mock

import pytest

from launchplane.adoption import (
    Adoption,
    LegacyGroup,
    backing_path,
    check_destination,
    digest,
    local_source_mount,
    observed_part,
    rehearsal_group,
    source_parts,
    stopped_pair,
)
from launchplane.docker_answers import ContainerHostRefused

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
        registration=1,
        settings="configured",
        address="https://site.example.invalid",
        docker_host="old-host",
        destination="d" * 64,
        project=PROJECT,
        database=observed_part(legacy[DATABASE], DATABASE, PROJECT),
        web=observed_part(legacy[WEB], WEB, PROJECT),
        web_name="old-web",
        port=8069,
        route="e" * 64,
        rehearsed_at=WHEN,
        pause_seconds=10,
    )


@pytest.mark.parametrize("change", ["settings", "writer", "image", "new-writer", "restart-policy"])
def test_source_changes_refuse_the_same_live_adoption(legacy: dict[str, dict[str, object]], proof: Adoption, change: str) -> None:
    host = Mock()
    host.system_information.return_value = {"ID": "old-host"}
    host.client.containers.list.return_value = [Mock(id=DATABASE), Mock(id=WEB)]
    host.client.images.get.return_value.attrs = {"RepoDigests": [BUILD]}
    host.describe.side_effect = legacy.__getitem__
    source_parts(host, proof)

    if change == "settings":
        legacy[WEB]["Config"] = {"Labels": {"com.docker.compose.project": PROJECT}, "Env": ["EXAMPLE=changed"]}
    elif change == "writer":
        legacy[DATABASE]["State"] = {"Status": "restarting", "StartedAt": "2025-12-31T00:00:00Z"}
    elif change == "image":
        host.client.images.get.return_value.attrs = {"RepoDigests": ["old-unverified-tag"]}
    elif change == "restart-policy":
        legacy[WEB]["HostConfig"] = {"RestartPolicy": {"Name": "always"}}
    else:
        host.client.containers.list.return_value.append(Mock(id="d" * 64))
    with pytest.raises(ContainerHostRefused):
        source_parts(host, proof)


def test_the_database_cannot_be_loaded_before_every_legacy_writer_is_fenced(
    legacy: dict[str, dict[str, object]], proof: Adoption
) -> None:
    legacy[WEB]["State"] = {"Status": "running", "StartedAt": "2025-12-31T00:00:00Z"}
    with pytest.raises(ContainerHostRefused, match="writer could still run"):
        stopped_pair(legacy, proof)


def with_data(legacy: dict[str, dict[str, object]], database_image: str) -> dict[str, dict[str, object]]:
    settings = ["PGDATA=/var/lib/postgresql/data", "POSTGRES_USER=odoo", "POSTGRES_DB=site"]
    legacy[DATABASE] |= {
        "Image": database_image,
        "Config": {"Labels": {"com.docker.compose.project": PROJECT}, "Env": settings},
        "Mounts": [{"Type": "bind", "Source": "/srv/legacy/database", "Destination": "/var/lib/postgresql/data"}],
    }
    legacy[WEB]["Mounts"] = [{"Type": "bind", "Source": "/srv/legacy/files", "Destination": "/var/lib/odoo"}]
    return legacy


def test_the_old_cluster_is_loaded_by_the_image_its_own_database_ran(legacy: dict[str, dict[str, object]], proof: Adoption) -> None:
    ran = "sha256:" + "f" * 64
    pair = stopped_pair(with_data(legacy, ran), proof)
    assert (pair.image, pair.database_path, pair.login, pair.database) == (
        ran,
        PurePosixPath("/srv/legacy/database"),
        "odoo",
        "site",
    )
    del legacy[DATABASE]["Image"]
    with pytest.raises(ContainerHostRefused, match="cluster, image and filestore"):
        stopped_pair(legacy, proof)


def test_the_practice_starts_its_copy_with_the_image_the_serving_database_runs(legacy: dict[str, dict[str, object]]) -> None:
    serving, copied_with = "sha256:" + "f" * 64, "sha256:" + "9" * 64
    host = Mock()
    host.system_information.return_value = {"ID": "old-host"}
    host.client.containers.list.return_value = [Mock(id=DATABASE), Mock(id=WEB)]
    host.describe.side_effect = with_data(legacy, copied_with).__getitem__
    copy = rehearsal_group(host, LegacyGroup(project=PROJECT, database=DATABASE, web=WEB), "old-host", serving)
    assert copy.image == serving


def test_docker_mount_order_does_not_change_the_source_identity(legacy: dict[str, dict[str, object]]) -> None:
    row = legacy[WEB]
    mounts = [{"Destination": "/data", "Source": "/var/legacy/data"}, {"Destination": "/config", "Source": "/var/legacy/config"}]
    row["Mounts"] = mounts
    observed = observed_part(row, WEB, PROJECT)
    row["Mounts"] = list(reversed(mounts))
    assert observed_part(row, WEB, PROJECT) == observed


def test_a_changed_destination_invalidates_the_rehearsal(proof: Adoption) -> None:
    host = Mock()
    proof = proof.model_copy(update={"destination": digest("original-device")})
    host.lane_storage.return_value.filesystem.return_value = "original-device"
    check_destination(host, proof)
    host.lane_storage.return_value.filesystem.return_value = "new-device"
    with pytest.raises(ContainerHostRefused, match="destination storage changed"):
        check_destination(host, proof)


def test_a_stopped_bind_volume_uses_its_backing_directory() -> None:
    host = Mock()
    host.client.volumes.get.return_value.attrs = {
        "Driver": "local",
        "Options": {"type": "none", "o": "bind", "device": "/srv/legacy/database"},
    }
    observed: dict[str, object] = {"Type": "volume", "Name": "db", "Source": "/var/lib/docker/volumes/db/_data"}
    mapped = local_source_mount(host, observed)
    assert mapped["Source"] == "/srv/legacy/database"
    assert observed["Source"] == "/var/lib/docker/volumes/db/_data"


def test_a_noncanonical_legacy_mount_is_refused_during_preflight() -> None:
    part: dict[str, object] = {"Mounts": [{"Type": "bind", "Source": "/srv/example/../outside", "Destination": "/data"}]}
    with pytest.raises(ContainerHostRefused, match="absolute, local data mount"):
        backing_path(part, PurePosixPath("/data/cluster"))
