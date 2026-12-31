from datetime import UTC, datetime, timedelta
from threading import Event, Thread
from typing import Any
from unittest.mock import MagicMock

import pytest
from docker.errors import APIError, ImageNotFound

from launchplane.docker_answers import ContainerHostRefused
from launchplane.host_images import HostImages

SHOP = "registry.example/shop"
OLD, SERVING, STOPPED = (f"{SHOP}@sha256:{letter * 64}" for letter in "abc")
LONG_AGO = datetime.now(UTC) - timedelta(days=3)


def images_on(client: MagicMock) -> HostImages:
    return HostImages(client, "tcp://images.example:2376", MagicMock())


def fetched(when: datetime) -> dict[str, Any]:
    return {"Metadata": {"LastTagTime": when.isoformat()}}


def container(image_id: str, state: str) -> dict[str, Any]:
    return {
        "Names": [f"/{state}"],
        "Image": image_id,
        "ImageID": image_id,
        "State": state,
        "Labels": {},
        "NetworkSettings": {"Networks": {}},
        "Mounts": [],
    }


def test_only_unused_images_of_the_named_repositories_are_offered() -> None:
    client = MagicMock()
    client.api.images.return_value = [
        {"Id": "old", "RepoDigests": [OLD]},
        {"Id": "serving", "RepoDigests": [SERVING]},
        {"Id": "asleep", "RepoDigests": [STOPPED]},
        {"Id": "database", "RepoDigests": ["postgres@sha256:" + "d" * 64]},
        {"Id": "neighbour", "RepoDigests": [f"{SHOP}-tools@sha256:" + "e" * 64]},
        {"Id": "built here", "RepoDigests": None},
    ]
    client.api.containers.return_value = [container("serving", "running"), container("asleep", "exited")]
    assert images_on(client).unused({SHOP}) == [OLD]
    client.api.containers.assert_called_once_with(all=True)


@pytest.mark.parametrize(("when", "needed", "removed"), [(LONG_AGO, False, True), (LONG_AGO, True, False), (None, False, False)])
def test_an_image_goes_only_when_nothing_needs_it_and_it_was_not_just_fetched(
    when: datetime | None, needed: bool, removed: bool
) -> None:
    client = MagicMock()
    client.images.get.return_value.attrs = fetched(when or datetime.now(UTC) - timedelta(minutes=5))
    assert images_on(client).remove(OLD, lambda: needed) is removed
    assert client.images.remove.call_args_list == ([((OLD,),)] if removed else [])


def test_a_second_run_finds_the_image_gone_and_says_nothing() -> None:
    client = MagicMock()
    client.images.get.side_effect = ImageNotFound("gone")
    assert not images_on(client).remove(OLD, lambda: False)


def test_an_image_docker_keeps_is_a_refusal_the_caller_can_pass_over() -> None:
    client = MagicMock()
    client.images.get.return_value.attrs = fetched(LONG_AGO)
    client.images.remove.side_effect = APIError("conflict: the image is in use")
    with pytest.raises(ContainerHostRefused, match="in use"):
        images_on(client).remove(OLD, lambda: False)


def test_a_move_never_counts_on_an_image_that_is_being_removed() -> None:
    client = MagicMock()
    client.images.get.return_value.attrs = fetched(LONG_AGO)
    present, removing, finish, looked = Event(), Event(), Event(), Event()
    present.set()

    def remove(_image: str) -> None:
        removing.set()
        assert finish.wait(5)
        present.clear()

    def look() -> None:
        answers.append(images_on(client).has_image(OLD))
        looked.set()

    def find(_image: str) -> MagicMock:
        if not present.is_set():
            missing = "gone"
            raise ImageNotFound(missing)
        return MagicMock()

    answers: list[bool] = []
    client.images.remove.side_effect = remove
    cleanup = Thread(target=images_on(client).remove, args=(OLD, lambda: False))
    cleanup.start()
    assert removing.wait(5)
    client.images.get.side_effect = find
    move = Thread(target=look)
    move.start()
    assert not looked.wait(0.2)
    finish.set()
    move.join(5)
    cleanup.join(5)
    assert answers == [False]
