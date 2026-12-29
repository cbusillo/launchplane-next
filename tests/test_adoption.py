import json
from datetime import UTC, datetime
from pathlib import PurePosixPath
from unittest.mock import Mock

import pytest
from docker.errors import NotFound

from launchplane import adoption
from launchplane.adoption import (
    SWARM_SERVICE_LABEL,
    Adoption,
    backing_path,
    check_destination,
    digest,
    local_source_mount,
    observed_part,
    prepare_rehearsal,
    read_old_site,
    serving_container,
    source_parts,
    stopped_pair,
)
from launchplane.docker_answers import PRODUCT_LABEL, ContainerHostRefused
from launchplane.instance import LaneReading, LaneRoute, LoadedRoute, RouteStatus, WrittenRoute

DATABASE, WEB, JOB, IMAGE = "a" * 64, "b" * 64, "9" * 64, "sha256:" + "c" * 64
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


def test_the_site_names_its_own_database_when_the_cluster_was_set_up_with_another(
    legacy: dict[str, dict[str, object]], proof: Adoption
) -> None:
    config = legacy[WEB]["Config"]
    assert isinstance(config, dict)
    config["Env"] = ["ODOO_DB_NAME=shop"]
    pair = stopped_pair(with_data(legacy, "sha256:" + "f" * 64), proof)
    assert (pair.database, pair.filestore_path) == ("shop", PurePosixPath("/srv/legacy/files/filestore/shop"))


def website(legacy: dict[str, dict[str, object]], proof: Adoption, *env: str) -> Adoption:
    with_data(legacy, "sha256:" + "f" * 64)
    legacy[WEB] |= {"Config": {"Labels": {"com.docker.compose.project": PROJECT}, "Env": list(env)}, "Mounts": []}
    return proof.model_copy(update={"keeps_files": False})


def test_a_website_moves_the_database_its_own_address_names(legacy: dict[str, dict[str, object]], proof: Adoption) -> None:
    proof = website(legacy, proof, "DATABASE_URL=postgresql://shop:p%40ss@old-db:5432/my%20shop?schema=public")
    pair = stopped_pair(legacy, proof)
    assert (pair.database, pair.filestore_path) == ("my shop", None)


@pytest.mark.parametrize(
    "env",
    [
        (),
        ("DATABASE_URL=postgresql://shop:half#word@old-db:5432/shop",),
        ("DATABASE_URL=postgresql://shop:invented@old-db/unused?dbname=shop",),
        ("DATABASE_URL=postgresql://shop:invented@old-db/shop?host=elsewhere",),
        ("DATABASE_URL=postgresql://shop:invented@old-db/shop?host=",),
        ("DATABASE_URL=host=old-db user=shop password=invented",),
    ],
)
def test_a_website_that_names_no_database_never_moves_the_clusters_default_one(
    legacy: dict[str, dict[str, object]], proof: Adoption, env: tuple[str, ...]
) -> None:
    with pytest.raises(ContainerHostRefused, match="does not name its database"):
        stopped_pair(legacy, website(legacy, proof, *env))


@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("web files", "/app/uploads"),
        ("job files", "/app/exports"),
        ("other server", "leads to another server"),
        ("same name on a network the web is not on", "leads to another server"),
        ("", "copying started"),
    ],
)
def test_a_websites_practice_copies_nothing_it_would_lose_files_from_or_cannot_identify(
    legacy: dict[str, dict[str, object]], proof: Adoption, monkeypatch: pytest.MonkeyPatch, problem: str, reason: str
) -> None:
    server = "elsewhere" if problem == "other server" else "db"
    website(legacy, proof, f"DATABASE_URL=postgresql://shop:invented@{server}:5432/shop")
    legacy[DATABASE]["NetworkSettings"] = {"Networks": {"private": {"Aliases": ["db"]}, "shared": {}}}
    joined = ("shared",) if problem.startswith("same name") else ("shared", "private")
    legacy[WEB]["NetworkSettings"] = {"Networks": {name: {} for name in joined}}
    legacy[JOB] = legacy[WEB] | {"Id": JOB}
    if problem.endswith("files"):
        part, path = (WEB, "/app/uploads") if problem == "web files" else (JOB, "/app/exports")
        legacy[part]["Mounts"] = [{"Type": "bind", "Source": "/srv/files", "Destination": path, "RW": True}]
    for row in legacy.values():
        row["State"] = {"Status": "running", "StartedAt": "2025-12-31T00:00:00Z"}
    host = Mock()
    host.system_information.return_value = {"ID": "old-host"}
    host.client.containers.list.return_value = [Mock(id=each) for each in legacy]
    host.client.images.get.return_value.attrs = {"RepoDigests": [BUILD]}
    host.describe.side_effect = legacy.__getitem__
    storage = host.lane_storage.return_value
    storage.directory.return_value = PurePosixPath("/srv/practice")
    storage.filesystem.return_value = "device"
    profile = {"serving": {"project": PROJECT, "database": DATABASE, "web": WEB, "jobs": [JOB]}}

    def stored(command: str, *_details: str) -> str:
        return json.dumps(profile) if command == "adoption-profile" else ""

    storage.overlay.side_effect = stored
    monkeypatch.setattr(adoption, "copy_serving_pair", Mock(side_effect=ContainerHostRefused("copying started")))
    name = "site.example.invalid"
    route = LaneRoute(
        LoadedRoute("old-web", RouteStatus.ENABLED, public_host=name), WrittenRoute("old-web", WHEN, "staged", public_host=name)
    )
    with pytest.raises(ContainerHostRefused, match=reason):
        prepare_rehearsal(
            host,
            LaneReading("test-site", "production", route),
            registration=1,
            build=BUILD,
            address=f"https://{name}",
            settings="configured",
            image="postgres:18",
            keeps_files=False,
            hold=lambda: None,
        )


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


def plain_site(*, swarm: bool = False) -> tuple[Mock, Mock, LaneReading]:
    web = Mock(status="running", labels={}, attrs={"Image": IMAGE, "Mounts": [{"Destination": "/etc/site", "RW": False}]})
    web.name = "old-web.1.task" if swarm else "old-web"
    host = Mock()
    host.client.images.get.return_value.attrs = {"RepoDigests": [BUILD]}
    if swarm:
        host.client.containers.get.side_effect = NotFound("The service name is no container.")
    else:
        host.client.containers.get.return_value = web

    def listed(*, filters: dict[str, str]) -> list[Mock]:
        return [web] if filters == {"label": f"{SWARM_SERVICE_LABEL}=old-web"} else []

    host.client.containers.list.side_effect = listed
    route = LaneRoute(LoadedRoute("old-web", RouteStatus.ENABLED, port=3000), WrittenRoute("old-web", WHEN, "staged", port=3000))
    return host, web, LaneReading("site", "production", route)


@pytest.mark.parametrize("swarm", [False, True])
def test_a_plain_old_site_is_read_from_its_route_and_what_runs_there(swarm: bool) -> None:
    host, _, lane = plain_site(swarm=swarm)
    found = read_old_site(host, lane, BUILD)
    assert found is not None
    assert (found.container, found.port) == ("old-web", 3000)
    empty = LaneReading("site", "production", LaneRoute(None, None))
    assert read_old_site(host, empty, BUILD) is None


@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("files", "/app/uploads"),
        ("build", "on Testing"),
        ("stopped", "running"),
        ("managed", "running"),
        ("gone", "must be one container"),
    ],
)
def test_a_plain_takeover_refuses_an_old_site_it_would_lose_files_from_or_cannot_identify(problem: str, reason: str) -> None:
    host, web, lane = plain_site()
    if problem == "files":
        web.attrs["Mounts"].append({"Destination": "/app/uploads", "RW": True})
    elif problem == "build":
        host.client.images.get.return_value.attrs = {"RepoDigests": ["another"]}
    elif problem == "stopped":
        web.status = "exited"
    elif problem == "managed":
        web.labels[PRODUCT_LABEL] = "another-product"
    else:
        host.client.containers.get.side_effect = NotFound("gone")
        host.client.containers.list = Mock(return_value=[])
    with pytest.raises(ContainerHostRefused, match=reason):
        read_old_site(host, lane, BUILD)


def test_a_route_names_one_container_or_the_swarm_service_that_replaces_it() -> None:
    host, task, _ = plain_site(swarm=True)
    task.labels[SWARM_SERVICE_LABEL] = "old-web"
    assert serving_container(host, "old-web") is task
    host.client.containers.get = Mock(return_value=task)
    with pytest.raises(ContainerHostRefused, match="Name the Swarm service old-web"):
        serving_container(host, str(task.name))
    host.client.containers.list = Mock(return_value=[task, Mock()])
    with pytest.raises(ContainerHostRefused, match="runs one here"):
        serving_container(host, "old-web")
