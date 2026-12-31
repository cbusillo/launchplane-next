from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any
from unittest.mock import MagicMock

import pytest
from docker.errors import APIError, ImageNotFound
from requests import ReadTimeout

from launchplane import host_images
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.host_images import LEAVING, HostImages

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


@contextmanager
def removal_under_way(client: MagicMock, outcome: Callable[[], None]) -> Generator[None]:
    client.images.get.return_value.attrs = fetched(LONG_AGO)
    removing, finish = Event(), Event()

    def remove(_image: str) -> None:
        removing.set()
        assert finish.wait(5)
        outcome()

    client.images.remove.side_effect = remove
    with ThreadPoolExecutor() as threads:
        cleanup = threads.submit(images_on(client).remove, OLD, lambda: False)
        assert removing.wait(5)
        try:
            yield
        finally:
            finish.set()
            wait([cleanup])


def test_a_move_never_counts_on_an_image_that_is_being_removed() -> None:
    client = MagicMock()

    def disappear() -> None:
        client.images.get.side_effect = ImageNotFound("gone")

    with ThreadPoolExecutor() as threads:
        with removal_under_way(client, disappear):
            look = threads.submit(images_on(client).has_image, OLD)
            assert not wait([look], timeout=0.2).done
        assert look.result(5) is False


def test_a_look_takes_an_image_back_while_the_records_are_still_read() -> None:
    client = MagicMock()
    client.images.get.return_value.attrs = fetched(LONG_AGO)
    looks: list[bool] = []

    def read_records() -> bool:
        with ThreadPoolExecutor() as threads:
            looks.append(threads.submit(images_on(client).has_image, OLD).result(2))
        return False

    assert not images_on(client).remove(OLD, read_records)
    assert looks == [True]
    client.images.remove.assert_not_called()


def test_a_look_never_waits_longer_than_its_limit_nor_counts_on_the_image(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_images, "LONGEST_WAIT", 0.1)
    client = MagicMock()
    with removal_under_way(client, lambda: None), ThreadPoolExecutor() as threads:
        assert not threads.submit(images_on(client).has_image, OLD).result(2)


@pytest.mark.parametrize("answer", [True, OSError("The records did not answer.")])
def test_an_image_that_stays_leaves_no_mark(answer: bool | OSError) -> None:
    client = MagicMock()
    client.images.get.return_value.attrs = fetched(LONG_AGO)
    with suppress(ContainerHostError, OSError):
        assert not images_on(client).remove(OLD, MagicMock(side_effect=[answer]))
    assert not LEAVING


def test_only_a_look_for_the_image_being_removed_waits() -> None:
    client = MagicMock()
    with removal_under_way(client, lambda: None), ThreadPoolExecutor() as threads:
        assert threads.submit(images_on(client).has_image, SERVING).result(2)


def test_a_removal_docker_refuses_lets_the_waiting_look_go_on() -> None:
    client = MagicMock()

    def refuse() -> None:
        reason = "conflict: the image is in use"
        raise APIError(reason)

    with ThreadPoolExecutor() as threads:
        with removal_under_way(client, refuse):
            look = threads.submit(images_on(client).has_image, OLD)
        assert look.result(5)
    assert not LEAVING


def test_an_image_is_fetched_again_when_docker_did_not_say_it_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    client.images.get.return_value.attrs = fetched(LONG_AGO)
    client.images.remove.side_effect = ReadTimeout("no reply")
    images, pull = images_on(client), MagicMock()
    monkeypatch.setattr(images, "pull", pull)
    with pytest.raises(ContainerHostError):
        images.remove(OLD, lambda: False)
    assert not images.has_image(OLD)
    images.ensure(OLD)
    pull.assert_called_once()
    assert images.has_image(OLD)
    assert not LEAVING


def test_the_next_look_settles_an_image_docker_did_not_answer_for() -> None:
    client = MagicMock()
    client.images.get.return_value.attrs = fetched(LONG_AGO)
    client.images.remove.side_effect = ReadTimeout("no reply")
    with pytest.raises(ContainerHostError):
        images_on(client).remove(OLD, lambda: False)
    assert not images_on(client).remove(OLD, lambda: True)
    assert images_on(client).has_image(OLD)
    assert not LEAVING
