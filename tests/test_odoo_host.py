import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import Mock

import pytest
from docker.errors import ImageNotFound
from requests import ConnectionError

from launchplane.container_host import RUN_ONCE_DEADLINE_SECONDS, ContainerHost
from launchplane.data_set import RULES_AS_READ
from launchplane.docker_answers import EVENTS_LABEL, CommandResult, ContainerHostError, ContainerHostRefused, RollbackAddonsMissing
from launchplane.instance import SITE_LANE_VARIABLE, DataSet, DataSetUse, LaneBuild
from launchplane.odoo import FILES_PATH, UPDATE_DEADLINE_SECONDS, Odoo
from launchplane.proxy import CheckFailed
from launchplane.steps import ReadOdooUpdate, Update
from launchplane.storage import DATA, Storage
from tests.odoo_product import BUILD_A, TK
from tests.pretend_host import GENERATION
from tests.recording_docker import ExecResult, RecordingContainer, RecordingDocker, as_docker_client
from tests.test_container_host import (
    DATA_SET_LABELS,
    DATA_SET_NETWORK,
    DATABASE,
    QUIET_OPTIONS,
    TARGET,
    WEB,
    database_made,
    network,
    read,
)
from tests.test_container_host import container as listed
from tests.test_proxy import ProxyHost, ticking

DATABASE_VOLUME, FILES_VOLUME = "launchplane-data-d1-database", "launchplane-data-d1-files"
FILES_LABELS = DATA_SET_LABELS | {"launchplane.part": "files"}
ON_D1 = DataSetUse("d1", DATA_SET_NETWORK, DATABASE, FILES_VOLUME)
DIGEST = "sha256:" + "a" * 64
BUILD = f"ghcr.io/cbusillo/odoo-tenant-tk@{DIGEST}"
OTHER_IMAGE = "sha256:" + "b" * 64
CHECK = TK.check(WEB).command


def test_a_files_volume_is_read_as_the_data_sets_files_and_never_as_a_second_database_volume() -> None:
    volumes = [{"Name": DATABASE_VOLUME, "Labels": DATA_SET_LABELS}, {"Name": FILES_VOLUME, "Labels": FILES_LABELS}]
    [found] = read([listed(DATABASE, "database", [DATA_SET_NETWORK])], [network(True, QUIET_OPTIONS)], volumes).data_sets
    assert (found.volumes, found.files) == ((DATABASE_VOLUME,), (FILES_VOLUME,))


@dataclass
class Volumes:
    made: dict[str, dict[str, str]] = field(default_factory=dict[str, dict[str, str]])

    def create(self, name: str, driver: str, driver_opts: dict[str, str], labels: dict[str, str]) -> SimpleNamespace:
        assert driver == "local"
        self.made[name] = labels
        return SimpleNamespace(attrs={"Options": driver_opts, "Labels": labels})

    def get(self, name: str) -> object:
        return SimpleNamespace(remove=lambda: self.made.pop(name))


class DockerWithVolumes(RecordingDocker):
    def __init__(self) -> None:
        super().__init__()
        self.volumes = Volumes()


def test_the_files_volume_is_marked_as_files_and_the_database_volume_is_made_as_it_always_was() -> None:
    docker = DockerWithVolumes()
    host = ContainerHost(docker.as_client(), "test")
    host.storage = Storage(str(DATA), lambda *_arguments: "")
    host.create_data_set_volume("shop", "testing", "d1")
    host.create_data_set_volume("shop", "testing", "d1", files=True)
    assert docker.volumes.made == {DATABASE_VOLUME: DATA_SET_LABELS, FILES_VOLUME: FILES_LABELS}


def test_deleting_a_data_set_deletes_its_files_with_its_database() -> None:
    docker = DockerWithVolumes()
    host = ContainerHost(docker.as_client(), "test")
    host.storage = Storage(str(DATA), lambda *_arguments: "")
    host.create_data_set_volume("shop", "testing", "d1")
    host.create_data_set_volume("shop", "testing", "d1", files=True)
    found = DataSet(product="shop", lane="testing", data_set="d1", networks=(), volumes=(DATABASE_VOLUME,), databases=())
    host.delete_data_set(found.model_copy(update={"files": (FILES_VOLUME,)}))
    assert docker.volumes.made == {}


def start(host: ContainerHost, target: LaneBuild, use: DataSetUse | None) -> None:
    host.start_instance(target, WEB, use)


# What Docker was asked to make the one part from, as `run` asks the host for it.
def made_from(
    target: LaneBuild,
    use: DataSetUse | None,
    run: Callable[[ContainerHost, LaneBuild, Any], object] = start,
    docker: RecordingDocker | None = None,
) -> tuple[list[str] | None, dict[str, object]]:
    docker = docker or RecordingDocker()
    host = database_made(docker)
    docker.containers.by_name[DATABASE].answers = [
        ExecResult(0, json.dumps(RULES_AS_READ).encode()),
        ExecResult(0, b"[]"),
        ExecResult(0),
    ]
    create, asked = docker.containers.create, list[tuple[list[str] | None, dict[str, object]]]()

    def create_and_keep(_image: str, _command: list[str] | None = None, **options: object) -> RecordingContainer:
        asked.append((_command, options))
        return create(_image, _command, **options)

    docker.containers.create = create_and_keep
    run(host, target, use)
    return asked[0]


def test_an_odoo_instance_is_started_by_the_kinds_command_as_its_user_on_its_files_with_its_settings_and_its_login() -> None:
    command, options = made_from(TARGET.model_copy(update={"run": TK.run}), ON_D1)
    given = cast("dict[str, str]", options["environment"])
    assert (command, options["user"]) == (list(TK.run.command), "ubuntu")
    assert cast("dict[str, str]", options["labels"])[EVENTS_LABEL] == "true"
    assert options["volumes"] == {FILES_VOLUME: {"bind": FILES_PATH, "mode": "rw"}}
    assert (given["ODOO_MAX_CRON_THREADS"], given["PGUSER"], bool(given["PGPASSWORD"])) == ("0", "i_aaaaaaaaaaaa", True)


def test_a_build_that_starts_by_itself_is_given_no_command_user_or_volume_also_on_a_data_set_with_files() -> None:
    command, options = made_from(TARGET, ON_D1)
    assert (command, options["user"], options["volumes"]) == (None, None, {})
    login = {"PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD"}
    assert set(cast("dict[str, str]", options["environment"])) == login | {SITE_LANE_VARIABLE}


UPDATE = list(Odoo.update_command(("tk_website",)))
UPDATER = f"{WEB}-update"


def update(host: ContainerHost, target: LaneBuild, use: DataSetUse) -> CommandResult:
    return host.run_once(Update(target, UPDATER, use, (*UPDATE,), GENERATION))


def test_the_update_is_run_by_the_build_as_its_instance_runs_on_the_data_set_s_network_alone_and_is_never_started_again() -> None:
    command, options = made_from(TARGET.model_copy(update={"run": TK.run}), ON_D1, update)
    given = cast("dict[str, str]", options["environment"])
    assert (command, options["user"], options["restart_policy"]) == (UPDATE, "ubuntu", {"Name": "no"})
    assert (options["network"], list(cast("dict[str, object]", options["networking_config"]))) == (
        DATA_SET_NETWORK,
        [DATA_SET_NETWORK],
    )
    assert options["volumes"] == {FILES_VOLUME: {"bind": FILES_PATH, "mode": "rw"}}
    assert (given["ODOO_MAX_CRON_THREADS"], given["PGUSER"], bool(given["PGPASSWORD"])) == ("0", "i_update", True)
    assert cast("dict[str, str]", options["labels"])["launchplane.generation"] == GENERATION


@pytest.mark.parametrize("exit_code", [0, 124])
def test_what_is_run_once_is_waited_for_to_its_end_answers_with_its_exit_code_and_is_then_removed(
    exit_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker, answered = RecordingDocker(), list[CommandResult]()

    def exit_with_the_code(waited_for: RecordingContainer, timeout: int) -> dict[str, int]:
        waited_for.calls.append(f"wait {timeout} s")
        return {"StatusCode": exit_code}

    def update_and_keep(host: ContainerHost, target: LaneBuild, use: DataSetUse) -> None:
        answered.append(update(host, target, use))

    monkeypatch.setattr(RecordingContainer, "wait", exit_with_the_code)
    made_from(TARGET, ON_D1, update_and_keep, docker)
    ran = docker.containers.by_name[UPDATER]
    assert ([each.exit_code for each in answered], ran.removed) == ([exit_code], True)
    assert ran.calls == ["start", f"wait {RUN_ONCE_DEADLINE_SECONDS} s", "logs 20", "stop within 30 s", "remove"]


def test_what_runs_the_update_is_marked_and_read_as_an_update_and_not_as_a_web_part() -> None:
    _, options = made_from(TARGET, ON_D1, update)
    assert cast("dict[str, str]", options["labels"])["launchplane.part"] == "update"
    update_listed = listed(UPDATER, "update", [DATA_SET_NETWORK]) | {"State": "running"}
    [found] = read([update_listed], [network(True, QUIET_OPTIONS)], []).instances
    assert (found.container, found.is_update) == (UPDATER, True)


def test_how_often_docker_started_a_container_again_is_read_from_docker() -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    docker.containers.by_name[DATABASE].restart_count = 2
    assert host.restarts(DATABASE) == 2


def test_an_update_ends_itself_before_the_host_stops_waiting_for_what_is_run_once() -> None:
    assert UPDATE[:2] == ["timeout", str(UPDATE_DEADLINE_SECONDS)]
    assert UPDATE_DEADLINE_SECONDS < RUN_ONCE_DEADLINE_SECONDS


@pytest.mark.parametrize(
    ("lane", "rollback"),
    [("production", "live"), ("production", "copy"), ("production", None), ("testing", None), ("testing", "copy")],
)
def test_missing_installed_addons_are_refused_before_the_pause(lane: str, rollback: Literal["live", "copy"] | None) -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    docker.containers.by_name[DATABASE].answers = [ExecResult(0, b'["retained_addon", "later_addon"]')]
    reader = Mock()
    reader.wait.return_value = {"StatusCode": 0}
    reader.logs.return_value = b'{"updates": ["retained_addon"], "missing": ["later_addon"]}'
    docker.containers.create = Mock(return_value=reader)
    target = TARGET.model_copy(update={"lane": lane, "run": TK.run})
    action = ReadOdooUpdate(target, DATABASE, rollback=rollback)

    if (lane, rollback) == ("production", "copy"):
        assert host.read_odoo_update(action).modules == ("retained_addon",)
    elif rollback == "live":
        with pytest.raises(RollbackAddonsMissing, match=r"later_addon.*hotfix that keeps"):
            host.read_odoo_update(action)
    else:
        with pytest.raises(ContainerHostRefused, match=r"later_addon.*Put them back.*uninstall them in a release"):
            host.read_odoo_update(action)
    reader.remove.assert_called_once_with(force=True)


@pytest.mark.parametrize(
    ("build", "installed_on_the_copy", "readers"),
    [
        (BUILD_A.build, ("crm", "shop"), 1),
        (BUILD_A.build, ("crm", "shop", "shop_sale"), 2),
        ("site:rebuilt-under-this-tag", ("crm", "shop"), 2),
    ],
)
def test_the_build_is_read_again_only_when_its_code_or_the_installed_addons_could_differ(
    build: str, installed_on_the_copy: tuple[str, ...], readers: int
) -> None:
    host, containers, serving = addon_reading(build, ("crm", "shop"), installed_on_the_copy)
    before = host.read_odoo_update(serving)
    on_copy = host.read_odoo_update(replace(serving, before=before))
    assert on_copy.modules == tuple(name for name in installed_on_the_copy if name.startswith("shop"))
    assert containers.call_count == readers


def test_an_addon_installed_since_the_first_reading_and_missing_from_the_build_is_still_refused() -> None:
    host, _containers, serving = addon_reading(BUILD_A.build, ("crm", "shop"), ("crm", "lost_addon", "shop"))
    before = host.read_odoo_update(serving)
    with pytest.raises(ContainerHostRefused, match="missing installed addons: lost_addon"):
        host.read_odoo_update(replace(serving, before=before))


# A build whose own addons are those named shop. It has crm from Odoo, and nothing named lost.
def addon_reading(build: str, *installed: tuple[str, ...]) -> tuple[ContainerHost, Mock, ReadOdooUpdate]:
    docker = RecordingDocker()
    host = database_made(docker)
    docker.containers.by_name[DATABASE].answers = [ExecResult(0, json.dumps(names).encode()) for names in installed]

    def reader(_build: str, command: list[str], **_options: object) -> Mock:
        names = json.loads(command[-1])
        found = {"updates": [n for n in names if n.startswith("shop")], "missing": [n for n in names if n.startswith("lost")]}
        return Mock(wait=Mock(return_value={"StatusCode": 0}), logs=Mock(return_value=json.dumps(found).encode()))

    docker.containers.create = Mock(side_effect=reader)
    target = TARGET.model_copy(update={"build": build, "run": TK.run})
    return host, docker.containers.create, ReadOdooUpdate(target, DATABASE)


def test_an_unreadable_live_addon_list_does_not_suppress_the_rollback_copy_check() -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    docker.containers.by_name[DATABASE].answers = [ExecResult(1), ExecResult(1)]
    target = TARGET.model_copy(update={"lane": "production", "run": TK.run})
    assert host.read_odoo_update(ReadOdooUpdate(target, DATABASE, rollback="live")).modules is None
    with pytest.raises(ContainerHostError, match="Reading installed addons"):
        host.read_odoo_update(ReadOdooUpdate(target, DATABASE, rollback="copy"))


@dataclass
class Images:
    by_reference: dict[str, str]
    asked: list[str] = field(default_factory=list[str])
    connection_lost: bool = False

    def get(self, reference: str) -> object:
        self.asked.append(reference)
        if self.connection_lost:
            raise ConnectionError("Connection aborted: the remote end closed the connection without a response")
        if reference not in self.by_reference:
            raise ImageNotFound(f"No such image: {reference}")
        return SimpleNamespace(id=self.by_reference[reference])


# The image the one instance is read to run that is not its build's, where the host has `images` and it runs `image`.
def other_image_read(build: str, image: str, images: dict[str, str], *, lost: bool = False) -> tuple[str | None, list[str]]:
    docker = RecordingDocker()
    ContainerHost(docker.as_client(), "test").start_instance(TARGET.model_copy(update={"build": build}), WEB, None)
    on_host = Images(images, connection_lost=lost)

    def listed_running_the_image(**options: object) -> list[dict[str, Any]]:
        return [each | {"ImageID": image} for each in docker.api.containers(**options)]

    client = SimpleNamespace(
        api=SimpleNamespace(
            containers=listed_running_the_image,
            networks=docker.api.networks,
            volumes=docker.api.volumes,
            inspect_container=docker.api.inspect_container,
        ),
        images=on_host,
    )
    [instance] = ContainerHost(as_docker_client(client), "test").read().instances
    return instance.other_image, on_host.asked


def test_an_instance_is_read_as_its_build_only_while_it_runs_the_image_the_host_has_for_that_digest() -> None:
    assert other_image_read(BUILD, DIGEST, {BUILD: DIGEST}) == (None, [BUILD])
    assert other_image_read(BUILD, OTHER_IMAGE, {BUILD: DIGEST}) == (OTHER_IMAGE, [BUILD])


def test_an_instance_whose_builds_digest_the_host_no_longer_has_is_not_read_as_that_build() -> None:
    assert other_image_read(BUILD, DIGEST, {})[0] == DIGEST


def test_a_connection_to_docker_lost_while_an_instances_image_is_looked_up_leaves_the_host_unread() -> None:
    with pytest.raises(
        ContainerHostError, match="Reading the image of the build of shop-testing-aaaaaaaaaaaa on test failed"
    ) as lost:
        other_image_read(BUILD, DIGEST, {BUILD: DIGEST}, lost=True)
    assert not isinstance(lost.value, ContainerHostRefused)


def test_a_build_named_by_a_tag_is_not_held_to_an_image_since_a_tag_moves() -> None:
    assert other_image_read("shop:a", OTHER_IMAGE, {"shop:a": DIGEST}) == (None, [])


class InstanceAndProxyHost(ProxyHost):
    def __init__(self, answers: list[bool], check: CommandResult) -> None:
        super().__init__({}, answers=answers)
        self.check = check
        self.run_in_the_instance: list[list[str]] = []

    def run_in(self, container: str, command: list[str]) -> CommandResult:
        if container != "site-t2":
            return super().run_in(container, command)
        self.run_in_the_instance.append(command)
        return self.check


def test_the_check_of_its_kind_is_run_in_the_instance_once_it_has_answered_steadily() -> None:
    host = InstanceAndProxyHost([False, True, True, True], CommandResult(0, ""))
    ticking(host, steady_seconds=2, check_deadline_seconds=100).check_instance("site-t2", "/web/login", CHECK)
    assert host.run_in_the_instance == [list(CHECK)]


def test_an_instance_that_answers_and_fails_the_check_of_its_kind_fails_with_what_the_check_said() -> None:
    host = InstanceAndProxyHost([True] * 5, CommandResult(1, "The database app does not have these modules installed: crm."))
    with pytest.raises(
        CheckFailed, match="site-t2 answers the proxy, and the check of its kind, run in it, failed: The database app"
    ):
        ticking(host, steady_seconds=2, check_deadline_seconds=100).check_instance("site-t2", "/web/login", CHECK)


def test_the_check_of_its_kind_is_not_run_in_an_instance_that_never_answers() -> None:
    host = InstanceAndProxyHost([False] * 10, CommandResult(0, ""))
    with pytest.raises(CheckFailed, match="Connection refused"):
        ticking(host, steady_seconds=2, check_deadline_seconds=3).check_instance("site-t2", "/web/login", CHECK)
    assert host.run_in_the_instance == []
