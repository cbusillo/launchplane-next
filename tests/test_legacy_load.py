from pathlib import PurePosixPath
from unittest.mock import Mock

import pytest

from launchplane.docker_answers import ContainerHostRefused
from launchplane.legacy_load import StoppedPair, load_stopped_pair
from launchplane.storage import DATA, OVERLAY_IMAGE

OLD_IMAGE, DECLARED = "sha256:" + "a" * 64, "postgres:18"
SOURCE = StoppedPair(PurePosixPath("/srv/legacy/database"), PurePosixPath("/srv/legacy/files"), "odoo", "site", OLD_IMAGE)
WORK = PurePosixPath(str(DATA)) / "adopted" / "incoming"


def host_whose_loaders_end(*statuses: int) -> tuple[Mock, list[tuple[str, list[str]]]]:
    host, started = Mock(), list[tuple[str, list[str]]]()
    host.lane_storage.return_value.root = str(DATA)
    host.client.containers.list.return_value = []

    def create(image: str, _command: list[str], *, mounts: list[dict[str, str]], network_mode: str, **_labels: object) -> Mock:
        assert network_mode == "none"
        loader = Mock(status="exited")
        loader.wait.return_value = {"StatusCode": statuses[len(started)]}
        started.append((image, [mount["Source"] for mount in mounts]))
        return loader

    host.client.containers.create.side_effect = create
    return host, started


def test_only_the_image_the_old_database_ran_is_given_the_old_cluster() -> None:
    host, started = host_whose_loaders_end(0, 0, 0)
    load_stopped_pair(host, SOURCE, DECLARED, WORK)
    assert [image for image, _ in started] == [OLD_IMAGE, DECLARED, OVERLAY_IMAGE]
    assert [str(SOURCE.database_path) in mounted for _, mounted in started] == [True, False, False]


def test_a_refusal_of_an_older_declared_postgres_says_so_and_stops_before_the_files() -> None:
    host, started = host_whose_loaders_end(0, 22)
    with pytest.raises(ContainerHostRefused, match="older PostgreSQL than the site's"):
        load_stopped_pair(host, SOURCE, "postgres:16", WORK)
    assert [image for image, _ in started] == [OLD_IMAGE, "postgres:16"]
