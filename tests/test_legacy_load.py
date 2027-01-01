import subprocess
from dataclasses import replace
from pathlib import PurePosixPath
from unittest.mock import Mock, patch

import pytest
from docker.errors import APIError, DockerException, NotFound
from requests import ReadTimeout, Response

from launchplane.docker_answers import LONGEST_PATIENCE, ContainerHostRefused, NoAnswer
from launchplane.legacy_load import (
    COPY_SERVING,
    NO_ROOM,
    SECONDS_UNTIL_MADE,
    StoppedPair,
    copy_serving_pair,
    load_stopped_pair,
    run_loader,
)
from launchplane.storage import DATA, OVERLAY_IMAGE

OLD_IMAGE, DECLARED = "sha256:" + "a" * 64, "postgres:18"
SOURCE = StoppedPair(PurePosixPath("/srv/legacy/database"), PurePosixPath("/srv/legacy/files"), "odoo", "site", OLD_IMAGE)
WORK = PurePosixPath(str(DATA)) / "adopted" / "incoming"
SERVING_DATABASE = "d" * 64


def host_whose_loaders_end(*statuses: int) -> tuple[Mock, list[tuple[str, list[str]]]]:
    host, started = Mock(), list[tuple[str, list[str]]]()
    host.lane_storage.return_value.root = str(DATA)
    host.client.containers.list.return_value = []
    host.joined, host.writable = list[str](), list[list[str]]()

    host.commands = list[str]()

    def create(image: str, command: list[str], *, mounts: list[dict[str, str]], network_mode: str, **_labels: object) -> Mock:
        loader = Mock(status="exited", attrs={"State": {"ExitCode": statuses[len(started)]}})
        loader.logs.side_effect = [b"331\n"] if statuses[len(started)] == NO_ROOM else DockerException("This host keeps no logs.")
        started.append((image, [mount["Source"] for mount in mounts]))
        host.joined.append(network_mode)
        host.commands.append(" ".join(command))
        host.writable.append([mount["Source"] for mount in mounts if not mount["ReadOnly"]])
        return loader

    host.client.containers.create.side_effect = create
    return host, started


def test_only_the_image_the_old_database_ran_is_given_the_old_cluster() -> None:
    host, started = host_whose_loaders_end(0, 0, 0)
    load_stopped_pair(host, SOURCE, DECLARED, WORK)
    assert [image for image, _ in started] == [OLD_IMAGE, DECLARED, OVERLAY_IMAGE]
    assert [str(SOURCE.database_path) in mounted for _, mounted in started] == [True, False, False]


def test_a_site_without_files_is_copied_and_loaded_from_its_database_alone() -> None:
    host, started = host_whose_loaders_end(0, 0, 0, 0, 0)
    copy = copy_serving_pair(host, replace(SOURCE, filestore_path=None), SERVING_DATABASE, WORK)
    load_stopped_pair(host, copy, DECLARED, WORK)
    assert [image for image, _ in started] == [OLD_IMAGE, OLD_IMAGE, OLD_IMAGE, DECLARED, OVERLAY_IMAGE]
    assert str(SOURCE.filestore_path) not in {source for _, mounted in started for source in mounted}
    assert not [command for command in host.commands if "ir_attachment" in command or command.endswith("/files")]


def test_a_refusal_of_an_older_declared_postgres_says_so_and_stops_before_the_files() -> None:
    host, started = host_whose_loaders_end(0, 22)
    with pytest.raises(ContainerHostRefused, match="older PostgreSQL than the site's"):
        load_stopped_pair(host, SOURCE, "postgres:16", WORK)
    assert [image for image, _ in started] == [OLD_IMAGE, "postgres:16"]


def test_the_practice_copy_only_reads_the_serving_site_and_only_its_first_step_joins_the_database_network() -> None:
    host, started = host_whose_loaders_end(0, 0, 0, 0, 0)
    copy = copy_serving_pair(host, SOURCE, SERVING_DATABASE, WORK)
    assert [image for image, _ in started] == [OLD_IMAGE, OLD_IMAGE]
    assert host.writable == [[str(WORK.parent)], [str(WORK.parent / "serving")]]
    load_stopped_pair(host, copy, DECLARED, WORK)
    assert host.joined == [f"container:{SERVING_DATABASE}", "none", "none", "none", "none"]
    assert started[2] == (OLD_IMAGE, [str(WORK), str(WORK.parent / "serving" / "database")])
    assert started[1] == (OLD_IMAGE, [str(WORK.parent / "serving")])
    assert started[4] == (OVERLAY_IMAGE, [str(WORK), str(SOURCE.filestore_path)])
    assert host.writable[4] == [str(WORK)]


def test_a_serving_database_that_gives_no_replication_copy_is_named_and_nothing_more_starts() -> None:
    host, started = host_whose_loaders_end(23)
    with pytest.raises(ContainerHostRefused, match="did not give the practice a replication copy"):
        copy_serving_pair(host, SOURCE, SERVING_DATABASE, WORK)
    assert len(started) == 1


def test_too_little_room_for_the_practice_says_how_much_is_missing() -> None:
    host, started = host_whose_loaders_end(NO_ROOM)
    with pytest.raises(ContainerHostRefused, match="needs 331 MB more free room"):
        copy_serving_pair(host, SOURCE, SERVING_DATABASE, WORK)
    assert len(started) == 1


@pytest.mark.parametrize(("database", "files"), [(400, 100), (100, 400)])
def test_only_the_larger_of_dump_and_filestore_overlaps_the_three_databases(database: int, files: int) -> None:
    peak = max(4 * database, 3 * database + files)
    room = peak + database
    probe = """
du() { printf '%s\\t/old\\n%s\\t/files\\n' "$db" "$file_size"; }
df() { printf 'header\\ndisk 0 0 %s\\n' "$free"; }
pg_basebackup() { exit 0; }
"""
    for free, expected in ((room - 1, NO_ROOM), (room, 0)):
        command = f"db={database} file_size={files} free={free}\n" + probe + COPY_SERVING
        result = subprocess.run(["/bin/bash", "-e"], input=command, text=True, check=False)
        assert result.returncode == expected


# One stage in a Docker that answers late, each time at the named point. It counts how often the stage ran.
class SlowLoader:
    def __init__(self, *late: str) -> None:
        self.late, self.status = list(late), "absent"
        self.runs, self.looks, self.made = 0, 0, 0
        self.ended_after = 0.0
        self.searches = 0
        self.attrs: dict[str, object] = {"State": {"ExitCode": 0}}

    def answer(self, point: str) -> None:
        if point in self.late:
            self.late.remove(point)
            raise ReadTimeout("Read timed out. (read timeout=5)")

    def create(self, *_image: object, **_options: object) -> SlowLoader:
        if "create, made later" in self.late:
            raise ReadTimeout("Read timed out. (read timeout=5)")
        self.answer("create, not made")
        self.made, self.status = self.made + 1, "created"
        self.answer("create")
        return self

    def get(self, _name: str) -> SlowLoader:
        self.searches += 1
        if "create, made later" in self.late and self.searches == 20:
            self.late.remove("create, made later")
            self.made, self.status = 1, "created"
        if self.status == "absent":
            raise NotFound("no such container")
        return self

    def run(self) -> None:
        self.runs, self.status = self.runs + 1, "running"

    def start(self) -> None:
        if "start, done later" not in self.late:
            self.run()
        self.answer("start")
        self.answer("start, done later")

    def reload(self) -> None:
        self.looks += 1
        if self.status == "created" and self.looks == 4:
            self.run()
        if self.looks == 8:
            self.status = "exited"
        self.answer(f"look {self.looks}")

    def remove(self, *, force: bool, v: bool) -> None:
        assert force and v
        if self.status == "going":
            self.status = "gone"
            response = Response()
            response.status_code = 409
            raise APIError("removal is already in progress", response=response)
        if self.status == "gone":
            raise NotFound("gone")
        self.status = "going" if "remove" in self.late else "gone"
        self.answer("remove")


def loaded_slowly(loader: SlowLoader) -> float:
    passed = [0.0]

    def sleep(seconds: float) -> None:
        passed.append(passed[-1] + seconds)

    host = Mock(address="test", sleep=sleep, clock=lambda: passed[-1])
    host.client.containers = loader
    try:
        run_loader(host, DECLARED, ["load"], [], WORK)
    finally:
        loader.ended_after = passed[-1]
    return passed[-1]


@pytest.mark.parametrize(
    "late",
    [
        ["create"],
        ["create, made later"],
        ["start"],
        ["start, done later"],
        ["look 5"],
        ["look 5", "look 6", "look 7"],
        ["look 8"],
        ["remove"],
    ],
    ids=" and ".join,
)
def test_a_long_load_goes_on_and_runs_once_when_an_answer_comes_late(late: list[str]) -> None:
    loader = SlowLoader(*late)
    loaded_slowly(loader)
    assert (loader.made, loader.runs, loader.status, loader.late) == (1, 1, "gone", [])


def test_a_load_ends_after_ten_minutes_without_an_answer_and_not_before() -> None:
    loader = SlowLoader(*(f"look {number}" for number in range(3, 10_000)), "remove")
    with pytest.raises(NoAnswer, match="Loading the fenced site's data on test failed"):
        loaded_slowly(loader)
    assert LONGEST_PATIENCE <= loader.ended_after <= LONGEST_PATIENCE + 5


def test_a_loader_that_was_never_made_is_waited_for_no_longer_than_a_minute() -> None:
    loader = SlowLoader("create, not made")
    with pytest.raises(NoAnswer):
        loaded_slowly(loader)
    assert (loader.made, loader.ended_after) == (0, SECONDS_UNTIL_MADE)


def test_a_refusal_during_a_load_is_not_asked_again() -> None:
    loader = SlowLoader()
    start = Mock(side_effect=APIError("no such image"))
    with patch.object(loader, "start", start), pytest.raises(ContainerHostRefused, match="no such image"):
        loaded_slowly(loader)
    start.assert_called_once()
