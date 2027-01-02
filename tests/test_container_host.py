import json
import shutil
import time
from collections.abc import Sequence
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from ipaddress import IPv4Address
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Literal, NoReturn, cast
from unittest.mock import Mock, patch

import pytest
from docker.errors import APIError, NotFound
from docker.models.containers import Container
from requests import ReadTimeout, Response

from launchplane import container_host, job_egress, overlay_copy, storage
from launchplane.act import INVENTORY_SECONDS
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost, PartStopped
from launchplane.data_set import RULES_AS_READ, RULES_FILE, login_of
from launchplane.docker_answers import (
    LANE_LABEL,
    CommandResult,
    ContainerHostError,
    ContainerHostRefused,
    Listed,
    LoginRemovalRefused,
    container_summaries,
    details_by_name,
    on_host_from,
)
from launchplane.host_secrets import SECRET_VARIABLES_LABEL, logins_held
from launchplane.instance import (
    LANE_NETWORK,
    LAUNCHPLANE_ORIGIN_VARIABLE,
    RELEASE_COMMIT_VARIABLE,
    SITE_LANE_VARIABLE,
    DataSet,
    DataSetDatabase,
    DataSetUse,
    HostNetwork,
    InstanceState,
    LaneBuild,
    Mount,
    OdooJobs,
    OnHost,
    ProxySeen,
    Reading,
    Unread,
    live_network,
    odoo_private_mount,
)
from launchplane.job_egress import EGRESS_STAMP, egress_name, egress_revision
from launchplane.judge import Kind, judge
from launchplane.legacy_import import LEGACY_SOURCE
from launchplane.product import Product
from launchplane.proxy import PROXY
from launchplane.secret_scan import CONFIG, COPY_CONFIG, COPY_MODULE, COPY_SCANNER
from launchplane.sizing import MIB, Limit
from launchplane.steps import Update
from launchplane.test_settings import TestEndpoint as Endpoint
from tests import odoo_probe
from tests.odoo_probe import holds
from tests.pretend_host import GENERATION
from tests.recording_docker import ExecResult, RecordingContainer, RecordingDocker, RecordingNetwork

DATA_SET_LABELS = {"launchplane.product": "shop", "launchplane.lane": "testing", "launchplane.data-set": "d1"}
QUIET_OPTIONS = {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}
TARGET = LaneBuild(product="shop", lane="testing", build="shop:a")
DATA_SET_NETWORK = "launchplane-data-d1"
DATABASE = "shop-testing-database-d1"
LINK = DataSetUse("d1", DATA_SET_NETWORK, DATABASE)
STARTED = "2026-11-15T20:00:00.000000001Z"


def test_a_testing_credential_is_scoped_to_its_lane_and_registered_for_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LAUNCHPLANE_TEST_SETTINGS_DIR", str(tmp_path))
    host = ContainerHost(RecordingDocker().as_client(), "test")
    private = tmp_path / TARGET.product / TARGET.lane
    private.mkdir(parents=True)
    value = "invented integration credential"
    (private / "approved").write_text(value)
    assert host.read_testing_secrets(TARGET, {"SETTING": "approved"}) == {"SETTING": value}
    assert value in host.secrets_seen()
    (private / "other").symlink_to(private.parent / "other" / "credential")
    with pytest.raises(ContainerHostRefused, match="outside"):
        host.read_testing_secrets(TARGET, {"SETTING": "other"})


@pytest.mark.parametrize(
    ("lane", "says"),
    [("production", "prod"), ("testing", "testing"), ("preview-7", "preview"), ("prod", "preview"), ("PRODUCTION", "preview")],
)
def test_every_part_of_a_site_says_its_own_lane_and_only_test_sites_learn_where_launchplane_is(
    lane: str, says: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LAUNCHPLANE_NOTICE_ORIGIN", "https://launchplane.example")
    docker = RecordingDocker()
    host = database_made(docker)
    host.logins = Mock(make=Mock(return_value={}), given_to=Mock(return_value={}))
    target = TARGET.model_copy(update={"lane": lane, "run": replace(TARGET.run, environment={SITE_LANE_VARIABLE: "prod"})})
    host.start_instance(target, WEB, None)
    host.start_background_service(target, WEB, None, ["work"])
    update = f"{WEB}-update"
    host.read_testing_secrets = Mock(return_value={SITE_LANE_VARIABLE: "prod"})
    secrets = {SITE_LANE_VARIABLE: "lane"} if lane == "testing" else {}
    host.run_once(Update(target, update, LINK, ("update",), setting_secrets=secrets))

    parts = (WEB, f"{WEB}-background-service", update)
    assert {given_to(docker, part)[SITE_LANE_VARIABLE] for part in parts} == {says}
    assert host.site_lane_said_by(WEB) == says
    told = {given_to(docker, part).get(LAUNCHPLANE_ORIGIN_VARIABLE) for part in parts}
    assert told == {"https://launchplane.example" if lane in ("testing", "preview-7") else None}


@pytest.mark.parametrize("kept", ["a" * 40, None])
def test_every_part_gets_the_commit_of_the_build_it_runs_also_when_a_site_goes_back(kept: str | None) -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    host.logins = Mock(make=Mock(return_value={}), given_to=Mock(return_value={}))
    newer = TARGET.model_copy(update={"build": "site@sha256:" + "2" * 64})
    host.commit_of = {newer.build: "b" * 40, TARGET.build: kept}.get
    for target, web, commit in ((newer, "newer", "b" * 40), (TARGET, "back", kept)):
        host.start_instance(target, web, None)
        host.start_background_service(target, web, None, ["work"])
        host.run_once(Update(target, f"{web}-update", LINK, ("update",)))
        given = [given_to(docker, part) for part in (web, f"{web}-background-service", f"{web}-update")]
        # An empty word would count as a wrong commit.
        said = {} if commit is None else {RELEASE_COMMIT_VARIABLE: commit}
        assert [{name: each[name] for name in each if name == RELEASE_COMMIT_VARIABLE} for each in given] == [said] * 3


def test_a_private_job_setting_cannot_replace_the_lane_a_site_says(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", str(tmp_path))
    folder = tmp_path / TARGET.product / "production"
    folder.mkdir(parents=True)
    (folder / "lane").write_text("testing")
    jobs = OdooJobs(lane="production", settings={SITE_LANE_VARIABLE: "lane"})
    target = TARGET.model_copy(update={"lane": "production", "run": replace(TARGET.run, jobs=jobs)})
    docker = RecordingDocker()
    host = database_made(docker)
    host.logins = Mock(make=Mock(return_value={}), given_to=Mock(return_value={}))
    host.start_instance(target, WEB, LINK)
    host.start_background_service(target, WEB, replace(LINK, files="files"), ["work"], GENERATION)
    word = given_to(docker, BACKGROUND_SERVICE)[SITE_LANE_VARIABLE]
    assert word == "prod"
    assert word not in host.read_secrets()


def test_a_bundle_selection_without_files_does_not_mount_a_volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAUNCHPLANE_ODOO_SETTINGS_DIR", str(tmp_path))
    host = ContainerHost(RecordingDocker().as_client(), "test")
    target = TARGET.model_copy(update={"lane": "production", "run": replace(TARGET.run, odoo_bundle="selected")})
    options = host.instance_options(target, "production-instance", None, GENERATION, "web")

    with host.with_odoo_private_mount(options, target) as mounted:
        assert mounted is options
    with pytest.raises(ContainerHostRefused):
        host.odoo_private_values(target, validate_empty=True)


def test_web_and_production_jobs_read_the_same_selected_private_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAUNCHPLANE_ODOO_SETTINGS_DIR", str(tmp_path / "versions"))
    monkeypatch.setenv("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", str(tmp_path / "legacy"))
    legacy = tmp_path / "legacy" / TARGET.product / "production"
    legacy.mkdir(parents=True)
    (legacy / "account").write_text("fixture-before")
    jobs = OdooJobs(lane="production", settings={"ACCOUNT": "account", "JOB_ONLY": "job-key"})
    (legacy / "job-key").write_text("fixture-jobs")

    use = DataSetUse(data_set="d1", network="network-d1", database_container="db-d1", files="files-d1")
    host = ContainerHost(RecordingDocker().as_client(), "test")
    run = replace(TARGET.run, odoo_secret_names=("account",), jobs=jobs)
    target = TARGET.model_copy(update={"lane": "production", "run": run})
    assert host.options_for_odoo_jobs(target, "jobs", use, GENERATION, [], jobs).environment["ACCOUNT"] == "fixture-before"

    legacy.rename(tmp_path / "old-files")
    monkeypatch.setattr(host.images, "ensure", Mock())
    for selected, account in (("earlier", "fixture-first"), ("latest", "fixture-next"), ("earlier", "fixture-first")):
        version = tmp_path / "versions" / TARGET.product / selected
        version.mkdir(parents=True, exist_ok=True)
        (version / "account").write_text(account)
        (version / "job-key").write_text("fixture-kept")
        target = target.model_copy(update={"run": replace(run, odoo_bundle=selected)})
        host.prepare_build(target)
        options = host.options_for_odoo_jobs(target, "jobs", use, GENERATION, [], jobs)
        assert host.odoo_private_values(target) == {"account": account.encode()}
        assert options.environment["ACCOUNT"] == account
        assert options.environment["JOB_ONLY"] == "fixture-kept"
        assert options.labels[SECRET_VARIABLES_LABEL] == "ACCOUNT,JOB_ONLY"
        assert account in host.secrets_seen()


def test_only_a_plain_websites_production_gets_its_private_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAUNCHPLANE_ODOO_SETTINGS_DIR", str(tmp_path / "versions"))
    monkeypatch.setenv("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", str(tmp_path / "operator"))
    website = Product(production_settings={"MAIL_KEY": "mail"})
    delivered = {"operator": tmp_path / "operator" / TARGET.product / "production", "saved": tmp_path / "versions" / TARGET.product}
    delivered["operator"].mkdir(parents=True)
    (delivered["operator"] / "mail").write_text("fixture-operator\n")
    (delivered["saved"] / "next").mkdir(parents=True)
    (delivered["saved"] / "next" / "mail").write_text("fixture-saved")

    def start(where: str, version: str | None) -> tuple[dict[str, str], frozenset[str]]:
        docker = RecordingDocker()
        host = ContainerHost(docker.as_client(), "test")
        monkeypatch.setattr(host.images, "ensure", Mock())
        run = website.model_copy(update={"odoo_bundle": version}).run_for(where)
        target = TARGET.model_copy(update={"lane": where, "run": run})
        host.prepare_build(target)
        host.start_instance(target, WEB, None)
        return given_to(docker, WEB), ContainerHost(docker.as_client(), "test").read_secrets()

    for bundle, value in ((None, "fixture-operator"), ("next", "fixture-saved")):
        environment, secrets = start("production", bundle)
        assert environment["MAIL_KEY"] == value
        assert value in secrets
    for lane in ("testing", "preview-1"):
        environment, secrets = start(lane, None)
        assert "MAIL_KEY" not in environment
        assert not secrets


def test_each_part_of_a_website_with_a_database_gets_only_its_own_files_from_one_version_and_testing_never_a_live_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    website = Product.model_validate(
        {
            "database": {"image": "postgres:18"},
            "production_settings": {"KEY": "site", "ADDRESS": "address"},
            "background_service": {"command": ["work"], "production_settings": {"KEY": "job"}},
        }
    )
    for setting, folder, words in (
        ("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", "production", "operator"),
        ("LAUNCHPLANE_ODOO_SETTINGS_DIR", "next", "saved"),
        ("LAUNCHPLANE_TEST_SETTINGS_DIR", "testing", "test"),
    ):
        monkeypatch.setenv(setting, str(tmp_path / words))
        files = tmp_path / words / TARGET.product / folder
        files.mkdir(parents=True)
        for name in ("site", "job", "address"):
            (files / name).write_text(f"{words}-{name}")
    (tmp_path / "test" / TARGET.product / "testing" / "address").unlink()

    def start(lane: str, bundle: str | None) -> tuple[dict[str, str], ...]:
        docker = RecordingDocker()
        host = database_made(docker)
        host.logins = Mock(make=Mock(return_value={}), given_to=Mock(return_value={}))
        monkeypatch.setattr(host.images, "ensure", Mock())
        run = website.model_copy(update={"odoo_bundle": bundle}).run_for(lane)
        target = TARGET.model_copy(update={"lane": lane, "run": run})
        host.prepare_build(target)
        host.start_instance(target, WEB, LINK)
        host.start_background_service(target, WEB, LINK, ["work"], GENERATION)
        parts = [given_to(docker, part) for part in (WEB, BACKGROUND_SERVICE)]
        assert {part["KEY"] for part in parts if "KEY" in part} <= ContainerHost(docker.as_client(), "test").read_secrets()
        return tuple({key: part[key] for key in ("KEY", "ADDRESS") if key in part} for part in parts)

    for version, words in ((None, "operator"), ("next", "saved")):
        web = {"KEY": f"{words}-site", "ADDRESS": f"{words}-address"}
        assert start("production", version) == (web, {"KEY": f"{words}-job"})
        assert start("testing", version) == ({"KEY": "test-site"}, {"KEY": "test-job"})
        assert start("preview-1", version) == ({}, {})
    (tmp_path / "saved" / TARGET.product / "next" / "job").unlink()
    with pytest.raises(ContainerHostRefused, match="job"):
        start("production", "next")


@pytest.mark.parametrize("use", [None, LINK], ids=["no database", "database"])
def test_a_websites_destination_check_gets_the_key_no_visitor_network_and_only_its_declared_way_out(
    use: DataSetUse | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LAUNCHPLANE_ODOO_SETTINGS_DIR", str(tmp_path))
    files = tmp_path / TARGET.product / "next"
    files.mkdir(parents=True)
    (files / "job").write_text("fixture-job")
    docker = RecordingDocker()
    host = database_made(docker)
    host.logins = Mock(make=Mock(return_value={}))
    monkeypatch.setattr(host, "ensure_egress", Mock(return_value="way-out"))
    made: list[container_host.RunOptions] = []
    create = host.create

    def note_and_create(asked: container_host.RunOptions) -> Container:
        made.append(asked)
        return create(asked)

    monkeypatch.setattr(host, "create", note_and_create)
    run = replace(TARGET.run, odoo_bundle="next", private_variables={"JOB_KEY": "job"})
    target = TARGET.model_copy(update={"lane": "production", "run": run})
    endpoint = Endpoint(hostname="mail.example")
    step = Update(target, f"{WEB}-destination-0", use, ("check",), GENERATION)
    step = replace(step, testing_endpoints=(endpoint,), private_destination="job")

    assert host.run_once(step).output == ""

    [options] = made
    assert options.environment["JOB_KEY"] == "fixture-job"
    assert set(options.networks) == {*([use.network] if use else []), "way-out"}
    assert options.command == ["check"]
    assert "remove" in docker.containers.by_name[step.container].calls
    host.run_once(replace(step, testing_endpoints=()))
    assert set(made[-1].networks) == {use.network if use else container_host.NO_NETWORK}


def test_a_missing_private_value_stops_a_plain_website_before_anything_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LAUNCHPLANE_ODOO_SETTINGS_DIR", str(tmp_path / "versions"))
    monkeypatch.setenv("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", str(tmp_path / "operator"))
    (tmp_path / "versions" / TARGET.product / "next").mkdir(parents=True)
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "test")
    monkeypatch.setattr(host.images, "ensure", Mock())
    for bundle in (None, "next"):
        website = Product(production_settings={"MAIL_KEY": "mail"}, odoo_bundle=bundle)
        target = TARGET.model_copy(update={"lane": "production", "run": website.run_for("production")})
        with pytest.raises(ContainerHostRefused, match="mail"):
            host.prepare_build(target)


def test_a_hosts_restart_does_not_expose_logs_from_a_private_odoo_container(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "test")
    mounted = Mock(labels={container_host.ODOO_PRIVATE_VOLUME: "owned-private-volume"})
    plain = Mock(labels={})
    plain.logs.return_value = b"normal diagnostic"
    monkeypatch.setattr(host, "find_container", {"mounted": mounted, "plain": plain}.get)

    assert host.read_log_tail("mounted") == ""
    assert host.read_log_tail("plain") == "normal diagnostic"
    mounted.logs.assert_not_called()


@pytest.mark.parametrize("private", [False, True])
def test_new_testing_routes_are_loaded_before_the_network_is_returned(private: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    docker = RecordingDocker()
    service = "source"
    address = IPv4Address("10.23.0.10")
    endpoints = (Endpoint(hostname="source.example", address=address if private else None, private=private),)

    def resolve(_endpoint: Endpoint) -> tuple[IPv4Address, ...]:
        return (address,)

    monkeypatch.setattr(job_egress, "addresses_for", resolve)
    name = egress_name(service)
    proxy = RecordingContainer(name, {EGRESS_STAMP: egress_revision(endpoints)}, [], {})
    proxy.answers = [ExecResult(1), ExecResult(0)]
    docker.containers.by_name[name] = proxy
    sleeps: list[float] = []
    host = ContainerHost(docker.as_client(), "test", sleep=sleeps.append)
    check = proxy.exec_run

    def probe(command: list[str]) -> ExecResult:
        assert proxy.status == "running"
        return check(command)

    monkeypatch.setattr(proxy, "exec_run", probe)

    assert host.ensure_egress(service, endpoints) == name
    assert sleeps
    assert not proxy.answers


@pytest.mark.parametrize(("lane", "connected"), [("testing", True), ("preview-7", True), ("production", False), ("", False)])
def test_only_a_test_site_is_connected_to_an_approved_testing_service(
    monkeypatch: pytest.MonkeyPatch, lane: str, connected: bool
) -> None:
    docker = RecordingDocker()
    site = RecordingContainer("site", {LANE_LABEL: lane}, [], {})
    docker.containers.by_name["site"] = site
    host = ContainerHost(docker.as_client(), "test")
    opened = Mock(return_value=egress_name("site"))
    monkeypatch.setattr(host, "ensure_egress", opened)
    route = Mock()
    monkeypatch.setattr(host.client.networks, "get", Mock(return_value=route), raising=False)
    if connected:
        host.connect_testing_website("site", ())
    else:
        with pytest.raises(ContainerHostRefused):
            host.connect_testing_website("site", ())
    assert opened.called == route.connect.called == connected


def network(
    internal: bool, options: dict[str, str] | None, name: str = DATA_SET_NETWORK, labels: dict[str, str] | None = None
) -> dict[str, object]:
    return {"Name": name, "Internal": internal, "Options": options, "Labels": DATA_SET_LABELS if labels is None else labels}


def container(name: str, part: str, networks: list[str], mounts: Sequence[object] = ()) -> dict[str, object]:
    return {
        "Names": [f"/{name}"],
        "Image": "postgres:18-alpine",
        "State": "running",
        "Labels": DATA_SET_LABELS | {"launchplane.part": part},
        "NetworkSettings": {"Networks": {each: {} for each in networks}},
        "Mounts": list(mounts),
    }


def background_service_details(name: str, running: bool = True, restarting: bool = False, exit_code: int = 0) -> dict[str, object]:
    state = {"Running": running, "Restarting": restarting, "Paused": False, "StartedAt": STARTED, "ExitCode": exit_code}
    return {"Name": f"/{name}", "Config": {"Env": []}, "State": state}


def stopped(listed: dict[str, object]) -> dict[str, object]:
    return listed | {"State": "exited"}


def test_reading_one_lane_keeps_other_networks_without_reading_their_data_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "test")
    other = network(True, QUIET_OPTIONS, "another-data-network", DATA_SET_LABELS | {"launchplane.lane": "production"})
    monkeypatch.setattr(host, "list_networks", lambda: [network(True, QUIET_OPTIONS), other])

    found = host.read_for_move((TARGET.product, TARGET.lane))

    [pair] = found.data_sets
    assert (pair.product, pair.lane) == (TARGET.product, TARGET.lane)
    assert {entry.name for entry in found.networks} == {DATA_SET_NETWORK, other["Name"]}


def read(
    containers: Sequence[object],
    networks: Sequence[object] = (),
    volumes: Sequence[object] = (),
    described: Sequence[object] = (),
    system_time: str = "2026-11-15T20:00:00Z",
) -> OnHost:
    found = Listed(container_summaries(list(containers)), details_by_name(list(described)))
    return on_host_from(found, list(networks), {"Volumes": list(volumes)}, {"SystemTime": system_time})


def test_inventory_keeps_private_mounts_without_counting_them_as_data_set_volumes() -> None:
    site = "web-d1"
    private = odoo_private_mount(site)
    web = container(
        site,
        "web",
        [],
        mounts=[
            {
                "Type": "volume",
                "Name": private.source,
                "Source": private.source,
                "Destination": private.path,
                "RW": False,
            }
        ],
    )
    volume = {
        "Name": private.source,
        "Driver": "local",
        "Labels": {"launchplane.product": "shop", container_host.ODOO_PRIVATE_VOLUME: site},
    }
    files = {"Name": "files-d1", "Driver": "local", "Labels": DATA_SET_LABELS | {"launchplane.part": "files"}}

    found = read([web], volumes=[volume, files])

    [instance] = found.instances
    assert private in instance.mounts
    [data] = found.data_sets
    assert data.files == ("files-d1",)
    with pytest.raises(ContainerHostError, match=r"no launchplane\.data-set label"):
        read([web], volumes=[volume | {"Name": "unowned-private"}])


def test_reopening_keeps_the_cluster_and_progress_across_a_restart() -> None:
    saved = "database 42|1.0|99"
    assert container_host.can_reopen_database(saved, "database 42|2.0|100")
    assert container_host.can_reopen_database(saved, "database 42|2.0|99")
    assert not container_host.can_reopen_database(saved, "database 42|2.0|98")
    assert not container_host.can_reopen_database(saved, "database 43|2.0|100")
    assert not container_host.can_reopen_database(saved, "another 42|2.0|100")
    assert not container_host.can_reopen_database("database 1.0|0/63", "database 42|2.0|100")


def test_control_upgrade_can_resume_an_old_position_only_on_the_same_database_process() -> None:
    saved = "database 1.0|1/63"
    offset = 2**32 + 99
    unchanged = f"database 42|1.0|{offset}"
    written = f"database 42|1.0|{offset + 1}"
    assert container_host.position_at_switch(saved, unchanged) == unchanged
    assert container_host.position_at_switch(saved, written) != written
    assert container_host.can_reopen_database(saved, written)
    assert not container_host.can_reopen_database(saved, f"database 42|1.0|{offset - 1}")
    assert not container_host.can_reopen_database(saved, f"other 42|1.0|{offset}")
    assert not container_host.can_reopen_database(saved, f"database 42|2.0|{offset}")


def test_a_stopped_database_is_read_with_how_it_exited_so_a_killed_one_is_told_from_a_clean_stop() -> None:
    listed: list[object] = [
        stopped(container("database-clean", "database", [])),
        stopped(container("database-killed", "database", [])),
    ]
    described: list[object] = [
        background_service_details("database-clean", running=False),
        background_service_details("database-killed", running=False, exit_code=137),
    ]
    [found] = read(listed, described=described).data_sets
    assert {database.container: database.exit_code for database in found.databases} == {"database-clean": 0, "database-killed": 137}


@pytest.mark.parametrize(("command", "has_room"), [(None, False), (["postgres"], False), (Limit(1000, 2048 * MIB).postgres(), True)])
def test_a_stopped_database_is_read_with_its_size_and_its_room_for_open_files(command: list[str] | None, has_room: bool) -> None:
    details = background_service_details(DATABASE, running=False)
    details |= {"Config": {"Env": [], "Cmd": command}, "HostConfig": {"NanoCpus": 10**9, "Memory": 2048 * MIB}}
    [found] = read([stopped(container(DATABASE, "database", []))], described=[details]).data_sets
    assert [(server.has_file_room, server.limit) for server in found.databases] == [(has_room, Limit(1000, 2048 * MIB))]


def test_a_stopped_database_docker_lists_but_does_not_describe_is_an_error_not_one_that_stopped_cleanly() -> None:
    with pytest.raises(ContainerHostError, match="did not describe it"):
        read([stopped(container("database-d1", "database", []))])


def test_a_database_is_given_longer_to_stop_than_a_part_before_docker_kills_it() -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    host.start_instance(TARGET, "shop-testing-1", None)
    host.stop_part("shop-testing-1")
    host.stop_database(DATABASE)
    assert docker.containers.by_name["shop-testing-1"].calls[-1] == "stop within 30 s"
    assert docker.containers.by_name[DATABASE].calls[-1] == "stop within 60 s"


def data_sets_read(containers: Sequence[object], networks: Sequence[object], volumes: Sequence[object]) -> list[DataSet]:
    return read(containers, networks, volumes).data_sets


def test_a_data_set_is_read_from_its_network_volume_and_database_together() -> None:
    volume = {"Name": "launchplane-data-d1-database", "Labels": DATA_SET_LABELS}
    assert data_sets_read([container(DATABASE, "database", [DATA_SET_NETWORK])], [network(True, QUIET_OPTIONS)], [volume]) == [
        DataSet(
            product="shop",
            lane="testing",
            data_set="d1",
            networks=(HostNetwork(name=DATA_SET_NETWORK, is_quiet=True),),
            volumes=("launchplane-data-d1-database",),
            databases=(
                DataSetDatabase(
                    container=DATABASE, state=InstanceState.RUNNING, networks=(DATA_SET_NETWORK,), image="postgres:18-alpine"
                ),
            ),
        )
    ]


def test_a_refused_restore_delete_does_not_hide_a_later_successful_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "test")
    storage_reader = Mock(restore_attempts=Mock(return_value=["refused", "removed"]))
    monkeypatch.setattr(host, "lane_storage", Mock(return_value=storage_reader))
    monkeypatch.setattr(host, "read_for_move", Mock(return_value=OnHost([], [], [])))
    monkeypatch.setattr(host, "fence_file_scrub", Mock())
    delete = Mock(side_effect=[ContainerHostRefused("the database did not stop"), None])
    monkeypatch.setattr(host, "delete_data_set", delete)
    recorded = Mock()

    removed = host.discard_restores("shop", "preview-4", GENERATION, on_result=recorded)

    assert removed == {"removed"}
    assert [call.args for call in recorded.call_args_list] == [("refused", "the database did not stop"), ("removed", None)]
    assert delete.call_count == 2


def test_a_helper_docker_cannot_answer_about_is_named_and_does_not_hide_a_later_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    client.api.containers.side_effect = [[container("busy_name", "web", []) | {"Image": storage.OVERLAY_IMAGE, "Id": "1f0c"}], []]
    client.api.remove_container.side_effect = ReadTimeout("Read timed out.")
    host = ContainerHost(client, "test")
    attempts = Mock(restore_attempts=Mock(return_value=["stuck", "removed"]))
    monkeypatch.setattr(host, "lane_storage", Mock(return_value=attempts))
    monkeypatch.setattr(host, "read_for_move", Mock(return_value=OnHost([], [], [])))
    monkeypatch.setattr(host, "delete_data_set", Mock())
    recorded = Mock()
    assert host.discard_restores("shop", "testing", GENERATION, on_result=recorded) == {"removed"}
    assert recorded.call_args_list[0].args == ("stuck", "Removing the earlier helper busy_name on test failed: Read timed out.")
    client.containers.list.assert_not_called()
    client.api.remove_container.assert_called_once_with("1f0c", force=True)


def test_a_storage_helper_docker_says_has_ended_is_not_waited_for_again() -> None:
    helper = Mock(status="exited", attrs={"State": {"ExitCode": 0}})
    helper.wait.side_effect = [ReadTimeout(), AssertionError("It was waited for again.")]
    helper.logs.return_value = b"kept"
    assert storage.complete_storage_command(helper, "reading") == "kept"


def test_an_unstamped_volume_keeps_its_unknown_owner_alongside_a_stamped_network() -> None:
    volume = {"Name": "retained", "Labels": DATA_SET_LABELS}
    stamped = network(True, QUIET_OPTIONS, labels=DATA_SET_LABELS | {"launchplane.generation": GENERATION})
    [observed] = data_sets_read([], [stamped], [volume])
    assert (observed.generation, observed.other_generations) == (GENERATION, (None,))


def test_a_container_is_read_with_what_it_really_has_mounted_whatever_its_labels_say() -> None:
    volume = {"Type": "volume", "Name": "another-volume", "Source": "/var/lib/docker/volumes/another-volume/_data"}
    bind = {"Type": "bind", "Source": "/etc", "Destination": "/host-etc"}
    mounted = [volume | {"Destination": "/var/lib/postgresql"}, bind]
    on_host = read([container(DATABASE, "database", [], mounted), container("shop-testing-1", "web", [], [bind])])
    assert on_host.data_sets[0].databases[0].mounts == (
        Mount(source="/etc", path="/host-etc"),
        Mount(source="another-volume", path="/var/lib/postgresql"),
    )
    assert on_host.instances[0].mounts == (Mount(source="/etc", path="/host-etc"),)


def test_two_databases_carrying_one_data_sets_labels_are_both_read_not_folded_into_one() -> None:
    [found] = data_sets_read([container(name, "database", []) for name in ("database-b", "database-a")], [], [])
    assert [database.container for database in found.databases] == ["database-a", "database-b"]


NOT_QUIET = {
    "a bridge that is not internal": network(False, QUIET_OPTIONS),
    "an internal network that still reaches the host": network(True, {}),
    "an internal network with no options at all": network(True, None),
}


@pytest.mark.parametrize("answer", NOT_QUIET.values(), ids=NOT_QUIET.keys())
def test_a_data_set_network_that_lets_an_instance_reach_out_reads_as_not_quiet(answer: dict[str, object]) -> None:
    assert data_sets_read([], [answer], [])[0].networks[0].is_quiet is False


def test_an_instance_is_read_with_every_network_it_is_attached_to_not_a_summary_of_them() -> None:
    on_host = read([container("shop-testing-1", "web", [LANE_NETWORK, "launchplane-data-d2", "bridge"])])
    assert on_host.instances[0].networks == ("bridge", "launchplane-data-d2", LANE_NETWORK)


def test_a_background_service_is_read_with_how_long_it_has_run_by_dockers_own_clock() -> None:
    described: list[object] = [
        background_service_details("a-background-service"),
        background_service_details("b-background-service", running=False),
    ]
    containers: list[object] = [
        container("a-background-service", "background-service", []),
        container("b-background-service", "background-service", []),
    ]
    background_services = read(containers, described=described, system_time="2026-11-15T20:00:02.5Z").background_services
    assert {background_service.container: background_service.running_for_seconds for background_service in background_services} == {
        "a-background-service": pytest.approx(2.5),
        "b-background-service": None,
    }


def test_a_background_service_docker_calls_running_while_it_waits_to_restart_has_not_run_at_all() -> None:
    described: list[object] = [background_service_details("a-background-service", restarting=True)]
    background_services = read(
        [container("a-background-service", "background-service", [])], described=described, system_time="2026-11-15T20:00:09Z"
    ).background_services
    assert background_services[0].running_for_seconds is None


def test_a_background_service_docker_lists_but_does_not_describe_is_an_error_not_a_background_service_of_unknown_age() -> None:
    with pytest.raises(ContainerHostError, match="did not describe it"):
        read([container("a-background-service", "background-service", [])], described=[], system_time="2026-11-15T20:00:02Z")


def test_a_database_and_a_background_service_are_not_read_as_instances() -> None:
    containers: list[object] = [container("db", "database", []), container("a-background-service", "background-service", [])]
    on_host = read(containers, described=[background_service_details("a-background-service")], system_time="2026-11-15T20:00:02Z")
    assert (on_host.instances, [found.container for found in on_host.background_services]) == ([], ["a-background-service"])


def test_a_background_service_is_read_with_the_data_set_it_says_it_runs_against() -> None:
    background_services = read(
        [container("a-background-service", "background-service", [])], described=[background_service_details("a-background-service")]
    ).background_services
    assert [background_service.data_set for background_service in background_services] == ["d1"]


VOLUME = "launchplane-data-d1-database"
SET_UP = "/docker-entrypoint-initdb.d/launchplane.sh"
WEB = "shop-testing-aaaaaaaaaaaa"
BACKGROUND_SERVICE = f"{WEB}-background-service"


def database_made(docker: RecordingDocker) -> ContainerHost:
    host = ContainerHost(docker.as_client(), "test")
    host.create_database("shop", "testing", "d1", DATA_SET_NETWORK, VOLUME, "postgres:18-alpine")
    return host


def test_private_scan_installs_its_binary_and_shared_rules_before_start_and_removes_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "scanner"
    binary.write_bytes(b"fixture executable")
    monkeypatch.setattr(container_host, "GITLEAKS", binary)
    docker = RecordingDocker()
    host = database_made(docker)
    docker.containers.by_name[DATABASE].answers = [
        ExecResult(0, json.dumps(RULES_AS_READ).encode()),
        ExecResult(0, b"[]"),
        ExecResult(0),
    ]
    check = Update(TARGET, f"{WEB}-scrub-check", LINK, ("check",), GENERATION, secret_scan=True)

    assert host.run_once(check).exit_code == 0

    installed = docker.containers.by_name[check.container]
    files = {
        str(COPY_SCANNER): binary.read_bytes(),
        str(COPY_CONFIG): CONFIG.read_bytes(),
        str(COPY_MODULE): CONFIG.with_name("secret_scan.py").read_bytes(),
    }
    assert installed.files == files
    assert all(installed.calls.index(f"write {name}") < installed.calls.index("start") for name in files)
    assert installed.removed


@pytest.mark.parametrize("stage", ["clean", "check"])
def test_a_websites_check_is_read_to_its_first_line_and_its_cleaner_not_at_all(
    monkeypatch: pytest.MonkeyPatch, stage: Literal["clean", "check"]
) -> None:
    printed = ["accounts.email", *map(str, range(100))]

    def logs(_container: object, *, stderr: bool = True, tail: int = 0) -> bytes:
        assert stage == "check"
        return "\n".join([*printed, *(["a warning"] if stderr else [])][-tail:]).encode()

    monkeypatch.setattr(RecordingContainer, "logs", logs)
    docker = RecordingDocker()
    host = database_made(docker)
    docker.containers.by_name[DATABASE].answers = [
        ExecResult(0, json.dumps(RULES_AS_READ).encode()),
        ExecResult(0, b"[]"),
        ExecResult(0),
    ]
    step = Update(TARGET, f"{WEB}-{stage}", LINK, (stage,), GENERATION, website_copy=stage)
    assert host.run_once(step).output.splitlines() == (printed if stage == "check" else [])


def given_to(docker: RecordingDocker, holder: str) -> dict[str, str]:
    return dict(entry.split("=", 1) for entry in docker.containers.by_name[holder].environment)


LOGIN = {"PGUSER": "i_aaaaaaaaaaaa", "PGPASSWORD": "a-password-of-the-instance"}


def holding_a_login(docker: RecordingDocker, holder: str) -> None:
    labels = DATA_SET_LABELS | {SECRET_VARIABLES_LABEL: "PGPASSWORD"}
    docker.containers.create(
        "shop:a", name=holder, labels=labels, environment=LOGIN, volumes={}, restart_policy={"Name": ""}
    ).start()


def test_a_password_made_for_a_lane_is_known_as_a_secret_before_docker_is_given_it_so_no_other_worker_can_write_it() -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "test")
    create = docker.containers.create
    known_when_given: list[bool] = []

    def create_and_look(_image: str, _command: list[str] | None = None, **options: object) -> RecordingContainer:
        given = cast("dict[str, str]", options["environment"])
        known_when_given.extend(value in host.secrets_seen() for name, value in given.items() if name.endswith("PASSWORD"))
        return create(_image, _command, **options)

    docker.containers.create = create_and_look
    host.create_database("shop", "testing", "d1", DATA_SET_NETWORK, VOLUME, "postgres:18-alpine")
    docker.containers.by_name[DATABASE].answers = [
        ExecResult(0, json.dumps(RULES_AS_READ).encode()),
        ExecResult(0, b"[]"),
        ExecResult(0),
    ]
    host.start_instance(TARGET, WEB, LINK)
    assert known_when_given == [True, True]


def test_an_instance_is_stamped_with_the_generation_that_made_it_and_read_back_with_it() -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "test")
    host.start_instance(TARGET, WEB, None, GENERATION)
    host.start_instance(TARGET, "shop-testing-bbbbbbbbbbbb", None)
    assert {each.container: each.generation for each in host.read().instances} == {
        WEB: GENERATION,
        "shop-testing-bbbbbbbbbbbb": None,
    }


def test_a_generation_label_that_is_no_generation_is_read_as_unread_and_makes_only_that_instance_wrong() -> None:
    marked = container("web", "web", []) | {"Labels": DATA_SET_LABELS | {"launchplane.generation": "41"}}
    [instance] = read([marked]).instances
    judged = judge(
        Reading(datetime.now(UTC), ProxySeen(runs=True, back_soon_runs=True), read([marked])).lane("shop", "testing"),
        Product(),
        None,
    )
    assert instance.generation == Unread(
        asked="Which generation made web", why="its label launchplane.generation, 2 characters long, is not a generation"
    )
    assert [(finding.subject, finding.shown) for finding in judged.of_kind(Kind.STAMP_UNREAD)] == [("web", "wrong")]


def refused_network(why: str) -> APIError:
    refusal = Response()
    refusal.status_code = 400
    return APIError("400 Client Error", response=refusal, explanation=why)


def test_a_look_for_free_networks_says_plainly_when_there_is_none_and_leaves_none_behind() -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "test")
    docker.networks.create("launchplane-data-d1")
    create_network, full = docker.networks.create, "all predefined address pools have been fully subnetted"

    def create_one(name: str, **options: object) -> None:
        if len(docker.networks.made) == 2:
            raise refused_network(full)
        create_network(name, **options)

    docker.networks.create = create_one
    with pytest.raises(ContainerHostRefused, match=r"^The server has no private network left\.$"):
        host.network_room(2)
    assert [*docker.networks.made] == ["launchplane-data-d1"]
    docker.networks.create = Mock(side_effect=refused_network("invalid option"))
    with pytest.raises(ContainerHostRefused, match="invalid option"):
        host.network_room(2)


def test_looks_that_are_cut_off_or_cannot_clean_up_never_fill_the_pool_themselves(monkeypatch: pytest.MonkeyPatch) -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "test")
    with monkeypatch.context() as broken:
        broken.setattr(RecordingNetwork, "remove", Mock(side_effect=refused_network("the network is busy")))
        for _ in range(3):
            with pytest.raises(ContainerHostRefused, match="busy"):
                host.network_room(2)
        assert len(docker.networks.made) == 2, "Nothing is added to what could not be removed."
    host.network_room(2)
    assert not docker.networks.made, "The next look on the server clears them, whichever site it is for."


def test_a_copy_holds_a_network_from_before_its_site_closes_until_its_own_takes_the_place(monkeypatch: pytest.MonkeyPatch) -> None:
    docker = RecordingDocker()

    def volume(_name: str, *, driver_opts: object, labels: object, **_options: object) -> Mock:
        return Mock(attrs={"Options": driver_opts, "Labels": labels})

    monkeypatch.setattr(docker, "volumes", Mock(create=volume), raising=False)
    host = ContainerHost(docker.as_client(), "test")
    host.storage = Mock(volume_options=Mock(return_value={}))
    create_network, room = docker.networks.create, 1

    def create(name: str, **options: object) -> None:
        if len(docker.networks.made) == room:
            raise refused_network("all predefined address pools have been fully subnetted")
        create_network(name, **options)

    docker.networks.create = create
    for files in (False, True):
        host.create_data_set_volume("shop", "production", "copy", files, "live", GENERATION, release_copy=True)
    assert [*docker.networks.made] == ["launchplane-held-copy"]
    with pytest.raises(ContainerHostRefused, match="no private network left"):
        host.create_data_set_volume("shop", "testing", "other", False, "source", GENERATION, release_copy=True)
    host.create_data_set_volume("shop", "testing", "kept", False, "source", GENERATION)
    assert [*docker.networks.made] == ["launchplane-held-copy"], "A copy nothing will run on needs none."
    host.create_data_set_network("shop", "production", "copy", GENERATION)
    assert [*docker.networks.made] == ["launchplane-data-copy"], "The last one on the server was kept for it."
    room = 2
    host.create_data_set_volume("shop", "testing", "other", False, "source", GENERATION, release_copy=True)
    host.delete_data_set(DataSet.model_construct(data_set="other", networks=(), databases=(), volumes=(), files=()))
    assert [*docker.networks.made] == ["launchplane-data-copy"], "A copy that is deleted gives its place back."


def test_two_executors_that_find_the_proxy_missing_both_finish_on_the_helpers_docker_created() -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "test")
    create_container = docker.containers.create
    create_network = docker.networks.create
    conflict = Response()
    conflict.status_code = 409

    def network_created_by_peer(name: str, **options: object) -> None:
        create_network(name, **options)
        raise APIError("Network already exists", response=conflict)

    def proxy_created_by_peer(_image: str, _command: list[str] | None = None, **options: object) -> RecordingContainer:
        create_container(_image, _command, **options)
        raise APIError("Container name already in use", response=conflict)

    docker.networks.create = network_created_by_peer
    docker.containers.create = proxy_created_by_peer
    host.ensure_helper(PROXY)
    assert docker.containers.get(PROXY.container).status == "running"
    assert sorted(docker.networks.made) == sorted(PROXY.networks)


def test_a_helper_name_reserved_before_docker_can_describe_it_keeps_the_request_retryable() -> None:
    docker = RecordingDocker()
    conflict = Response()
    conflict.status_code = 409

    def reserve_name(_image: str, _command: list[str] | None = None, **_options: object) -> RecordingContainer:
        raise APIError("Container name already in use", response=conflict)

    docker.containers.create = reserve_name
    with pytest.raises(ContainerHostError) as pending:
        ContainerHost(docker.as_client(), "test").ensure_helper(PROXY)
    assert not isinstance(pending.value, ContainerHostRefused)


def test_a_new_database_gets_its_set_up_before_it_first_starts_and_refuses_every_address_until_it_has_run() -> None:
    docker = RecordingDocker()
    database_made(docker)
    database = docker.containers.by_name[DATABASE]
    assert database.calls == [f"write {SET_UP}", "start"]
    assert RULES_FILE in database.files[SET_UP].decode()
    assert given_to(docker, DATABASE)["POSTGRES_HOST_AUTH_METHOD"] == "reject"


def test_the_longest_product_and_lane_names_still_give_two_instances_logins_postgresql_does_not_cut_into_one() -> None:
    longest = f"{'p' * 31}-{'l' * 31}"
    logins = {login_of(f"{longest}-aaaaaaaaaaaa"), login_of(f"{longest}-bbbbbbbbbbbb")}
    assert (len(logins), max(map(len, logins)) <= 63) == (2, True)


def test_no_command_run_in_the_database_server_to_make_a_login_carries_the_password_the_instance_is_given() -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    server = docker.containers.by_name[DATABASE]
    server.answers = [ExecResult(0, json.dumps(RULES_AS_READ).encode()), ExecResult(0, b"[]"), ExecResult(0)]
    host.start_instance(TARGET, WEB, LINK)
    given, run_in_the_server = given_to(docker, WEB), " ".join(server.calls)
    assert (given["PGUSER"], server.answers) == ("i_aaaaaaaaaaaa", [])
    assert ("--set=verifier=SCRAM-SHA-256$4096:" in run_in_the_server, given["PGPASSWORD"] in run_in_the_server) == (True, False)


def test_a_background_service_is_given_the_login_its_instance_holds_and_none_is_made_for_it() -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    holding_a_login(docker, WEB)
    asked_of_the_server = list(docker.containers.by_name[DATABASE].calls)
    host.start_background_service(TARGET, WEB, LINK, ["work"])
    assert {name: given_to(docker, BACKGROUND_SERVICE)[name] for name in LOGIN} == LOGIN
    assert docker.containers.by_name[DATABASE].calls == asked_of_the_server


@pytest.mark.parametrize("allocate", [False, True])
def test_release_copy_login_cleanup_keeps_the_earlier_instances_login(allocate: bool) -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    holding_a_login(docker, WEB)
    source = "source"
    earlier = docker.containers.by_name[WEB]
    earlier.labels["launchplane.data-set"] = source
    host.stop_part(WEB)
    server = docker.containers.by_name[DATABASE]
    login = LOGIN["PGUSER"]
    orphan = "i_retired"
    listed = ExecResult(0, json.dumps([login, orphan]).encode())
    before = len(server.calls)
    if allocate:
        server.answers = [ExecResult(0, json.dumps(RULES_AS_READ).encode()), listed, ExecResult(0), ExecResult(0)]
        host.start_instance(TARGET, "shop-testing-bbbbbbbbbbbb", replace(LINK, release_copy_of=source))
    else:
        server.answers = [listed, ExecResult(0)]
        assert host.remove_unheld_logins(DATABASE, release_copy_of=source) is None

    removals = [call for call in server.calls[before:] if "DROP ROLE" in call]
    assert len(removals) == 1 and removals[0].endswith(f"--set=login={orphan}")


def test_a_background_service_whose_instance_holds_no_login_is_not_started() -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    host.start_instance(TARGET, WEB, None)
    with pytest.raises(ContainerHostError, match="holds no database login"):
        host.start_background_service(TARGET, WEB, LINK, ["work"])
    assert BACKGROUND_SERVICE not in docker.containers.by_name


def database_read(docker: RecordingDocker, *answers: ExecResult) -> DataSetDatabase:
    docker.containers.by_name[DATABASE].answers = list(answers)
    [found] = ContainerHost(docker.as_client(), "test").read().data_sets
    return found.databases[0]


def test_a_login_is_held_by_the_container_the_one_listing_found_it_in_and_any_other_on_the_server_is_unheld() -> None:
    docker = RecordingDocker()
    database_made(docker)
    holding_a_login(docker, WEB)
    server = database_read(docker, ExecResult(0), ExecResult(0, b'["i_aaaaaaaaaaaa", "i_left_by_a_crash"]'))
    assert (server.accepts_connections, server.unheld_logins) == (True, ("i_left_by_a_crash",))


ROLES = ExecResult(0, b'["i_aaaaaaaaaaaa", "i_left", "i_left_too"]')
DROP_REFUSED = ExecResult(3, b'ERROR:  role "i_left_too" cannot be dropped because some objects depend on it')


def removals_sent(docker: RecordingDocker, *answers: ExecResult, holders_listed: bool = True) -> tuple[object, list[str]]:
    host = database_made(docker)
    holding_a_login(docker, WEB)
    database = docker.containers.by_name[DATABASE]
    database.answers, asked_before = list(answers), len(database.calls)

    def refuse(**_options: object) -> NoReturn:
        raise APIError("500 Server Error: the daemon did not list its containers")

    if not holders_listed:
        docker.containers.list = refuse
    try:
        answered: object = host.remove_unheld_logins(DATABASE)
    except ContainerHostError as error:
        answered = error
    return answered, [call.rsplit("=", 1)[1] for call in database.calls[asked_before + 1 :]]


@pytest.mark.parametrize("failure", [ConnectionResetError("reset"), TimeoutError("timeout")])
def test_a_lost_login_removal_reply_keeps_the_command_unanswered(failure: OSError) -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    database = docker.containers.by_name[DATABASE]
    database.exec_run = Mock(side_effect=[ROLES, failure])
    witness = Mock()
    with pytest.raises(ContainerHostError):
        host.remove_unheld_logins(DATABASE, witness)
    witness.sending.return_value.assert_called_once_with(None, str(failure))


def test_logins_whose_list_could_not_be_read_are_unread_and_no_removal_is_sent() -> None:
    answered, sent = removals_sent(RecordingDocker(), ExecResult(2, b"psql: could not connect"))
    assert isinstance(answered, Unread) and "could not connect" in answered.why and sent == []


def test_logins_whose_holders_could_not_be_listed_are_unread_and_never_a_server_nothing_holds() -> None:
    answered, sent = removals_sent(RecordingDocker(), ROLES, holders_listed=False)
    assert isinstance(answered, Unread) and "did not list its containers" in answered.why and sent == []


def test_only_the_logins_no_container_holds_on_the_fresh_reading_are_removed() -> None:
    assert removals_sent(RecordingDocker(), ROLES, ExecResult(0), ExecResult(0)) == (None, ["i_left", "i_left_too"])


def test_a_removal_the_server_refuses_is_a_refused_write_with_its_error_and_nothing_is_sent_after_it() -> None:
    answered, sent = removals_sent(RecordingDocker(), ROLES, ExecResult(0), DROP_REFUSED, ExecResult(0))
    assert isinstance(answered, LoginRemovalRefused) and sent == ["i_left", "i_left_too"]
    assert "did not remove the login i_left_too" in str(answered) and "some objects depend on it" in str(answered)


def test_a_removal_that_got_no_answer_from_the_server_is_neither_unread_nor_refused() -> None:
    answered, _ = removals_sent(RecordingDocker(), ROLES, ExecResult(2, b"psql: connection lost"))
    assert type(answered) is ContainerHostError


def test_a_server_whose_logins_cannot_be_read_is_read_with_why_and_never_as_having_none() -> None:
    docker = RecordingDocker()
    database_made(docker)
    server = database_read(docker, ExecResult(0), ExecResult(2, b'FATAL:  database "app" does not exist'))
    assert server.accepts_connections is True
    assert isinstance(server.unheld_logins, Unread)
    assert 'database "app" does not exist' in server.unheld_logins.why


@pytest.mark.parametrize("restored", ["refresh-fixture", "preview-fixture"])
def test_slow_storage_round_trips_leave_time_to_read_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restored: str
) -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "test", storage_root=str(storage.DATA), restricted=True)
    start = time.monotonic()
    host.inventory_deadline = start + INVENTORY_SECONDS
    budget = INVENTORY_SECONDS - container_host.ADDRESS_CHECK_RESERVE_SECONDS
    elapsed = 0.0
    late_probe = Event()

    def read_storage(_client: object, _container: str, command: list[str]) -> CommandResult:
        nonlocal elapsed
        elapsed += budget * 0.6
        action, _, *arguments = command[3:]
        captured = StringIO()
        with redirect_stdout(captured):
            overlay_copy.main([action, str(tmp_path), *arguments])
        return CommandResult(0, captured.getvalue().strip())

    def ask_database(database: DataSetDatabase, _held: set[str]) -> DataSetDatabase:
        if elapsed >= budget:
            late_probe.wait(timeout=1)
        return database.model_copy(update={"accepts_connections": True, "unheld_logins": ()})

    volumes: list[dict[str, object]] = []
    folders = (("serving", "plain", "shop/testing"), ("unowned", "plain", "another/testing"), ("copy", "view", "shop/testing"))
    for name, view, owner in folders:
        folder = tmp_path / name
        (folder / view).mkdir(parents=True)
        (folder / "owner").write_text(owner)
        volumes.append(
            {
                "Name": name,
                "Driver": "local",
                "Labels": DATA_SET_LABELS | {"launchplane.data-set": name},
                "Options": {"type": "none", "o": "bind", "device": str(storage.DATA / name / view / "database")},
            }
        )
    source = tmp_path / restored
    (source / "plain").mkdir(parents=True)
    facts = BackupFacts(
        product="shop",
        lane="production",
        data_set="original",
        generation=GENERATION,
        build="shop:a",
        settings_revision="fixture",
        files=False,
    )
    (source / "restore.json").write_text(storage.snapshot_record(Snapshot("original", "123", datetime.now(UTC), facts)))
    (tmp_path / "copy" / "parts").write_text("database")
    running_database = DataSetDatabase(container=DATABASE, state=InstanceState.RUNNING, networks=())
    serving = DataSet(
        product="shop", lane="testing", data_set="serving", volumes=("serving",), networks=(), databases=(running_database,)
    )
    unowned = serving.model_copy(update={"data_set": "unowned", "volumes": ("unowned",), "databases": ()})
    copied = unowned.model_copy(update={"data_set": "copy", "volumes": ("copy",), "copy_of": source.name})
    monkeypatch.setattr(container_host, "time", SimpleNamespace(monotonic=lambda: start + elapsed))
    monkeypatch.setattr(container_host, "on_host_from", Mock(return_value=OnHost([], [], [serving, unowned, copied])))
    monkeypatch.setattr(host, "list_marked", Mock(side_effect=[[], {"Volumes": volumes}]))
    monkeypatch.setattr(storage, "command_by_name", read_storage)
    monkeypatch.setattr(host, "asked", ask_database)
    try:
        serving_read, unowned_read, copy_read = host.read().data_sets
    finally:
        late_probe.set()

    assert serving_read.storage_ready and not unowned_read.storage_ready
    assert copy_read.storage_ready and copy_read.overlay_state == "mounted" and copy_read.testing_copy
    assert serving_read.databases[0].accepts_connections
    assert serving_read.databases[0].unheld_logins == ()


def test_rechecking_a_move_reads_the_copy_with_its_source_and_sees_an_owner_change(tmp_path: Path) -> None:
    def run_overlay(_task: str, action: str, _root: str, *details: str) -> str:
        captured = StringIO()
        with redirect_stdout(captured):
            overlay_copy.main([action, str(tmp_path), *details])
        return captured.getvalue().strip()

    source = DataSet(product="shop", lane="testing", data_set="source", volumes=("source",), networks=(), databases=())
    copy = source.model_copy(update={"data_set": "copy", "volumes": ("copy",), "copy_of": source.data_set, "release_copy": True})
    (tmp_path / "copy").mkdir()
    (tmp_path / "copy" / "parts").write_text("database")
    host = ContainerHost(RecordingDocker().as_client(), "test")
    trips = Mock(side_effect=run_overlay)
    reader = storage.Storage.for_location(str(storage.DATA), trips)
    host.storage = reader
    original_options = reader.volume_options("shop", "testing", "source", "database", fresh=True)
    copy_options = reader.overlay_options("source", "copy", "database")
    volumes = {
        "Volumes": [
            {"Name": "source", "Driver": "local", "Labels": {}, "Options": original_options},
            {"Name": "copy", "Driver": "local", "Labels": {}, "Options": copy_options},
        ]
    }
    trips.reset_mock()
    [original] = host.read_storage([source], volumes)
    assert original.storage_ready
    single = trips.call_count
    trips.reset_mock()
    (tmp_path / "source" / "owner").write_text("another/testing")
    changed, candidate = host.read_storage([source, copy], volumes)
    assert not changed.storage_ready
    assert changed.storage_error is None
    assert candidate.storage_ready
    assert candidate.overlay_state == "mounted"
    assert trips.call_count == single


@pytest.mark.parametrize("failure", ["invalid receipt", "unread folder", "invalid merge receipt"])
def test_one_unread_folder_keeps_the_other_storage_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "test", storage_root=str(storage.DATA), restricted=True)
    host.inventory_deadline = time.monotonic() + INVENTORY_SECONDS
    volumes: list[dict[str, object]] = []
    items: list[DataSet] = []
    for name in ("refresh-bad", "healthy"):
        folder = tmp_path / name
        (folder / "plain").mkdir(parents=True)
        (folder / "owner").write_text("shop/testing")
        volumes.append(
            {
                "Name": name,
                "Driver": "local",
                "Labels": DATA_SET_LABELS | {"launchplane.data-set": name},
                "Options": {"type": "none", "o": "bind", "device": str(storage.DATA / name / "plain" / "database")},
            }
        )
        items.append(DataSet(product="shop", lane="testing", data_set=name, volumes=(name,), networks=(), databases=()))
    bad = tmp_path / "refresh-bad"
    if failure == "invalid merge receipt":
        (bad / "parts").write_text("database")
        (bad / "sealed").touch()
        (bad / "database").mkdir()
        (bad / "database" / "merge.json").write_text("invalid merge receipt")
        items[0] = items[0].model_copy(update={"copy_of": "healthy"})
    else:
        (bad / "restore.json").write_bytes(b"invalid receipt" if failure == "invalid receipt" else bytes([255]))

    def read_folders(_client: object, _container: str, command: list[str]) -> CommandResult:
        action, _, *arguments = command[3:]
        captured = StringIO()
        try:
            with redirect_stdout(captured):
                overlay_copy.main([action, str(tmp_path), *arguments])
        except (overlay_copy.CopyError, OSError, ValueError) as error:
            return CommandResult(1, str(error))
        return CommandResult(0, captured.getvalue())

    monkeypatch.setattr(storage, "command_by_name", read_folders)
    unread, healthy = host.read_storage(items, {"Volumes": volumes})

    assert unread.storage_error and not unread.storage_ready
    assert healthy.storage_ready and healthy.storage_error is None


@pytest.mark.parametrize("source_lane", ["production", LEGACY_SOURCE])
def test_inventory_traces_a_preview_to_its_own_live_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_lane: str
) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "test", storage_root=str(storage.DATA), restricted=True)
    testing, preview = "refresh-original", "preview-inherited"
    facts = BackupFacts(
        product="shop",
        lane=source_lane,
        data_set="live",
        generation=GENERATION,
        build="shop:one",
        settings_revision="settings",
        files=False,
        registration=31,
    )
    captured = datetime(2027, 1, 1, tzinfo=UTC)
    inherited = captured + timedelta(days=4)
    original = Snapshot("backup", "live-backup", captured, facts, received=True)
    from_testing = Snapshot(testing, "testing-copy", inherited, facts.model_copy(update={"lane": "testing", "data_set": testing}))
    for name, lane, receipt in ((testing, "testing", original), (preview, "preview-1", from_testing)):
        folder = tmp_path / name
        (folder / "plain").mkdir(parents=True)
        (folder / "owner").write_text(f"shop/{lane}")
        (folder / "restore.json").write_text(storage.snapshot_record(receipt))
    options: dict[str, dict[str, str] | None] = {
        name: {"type": "none", "o": "bind", "device": str(storage.DATA / name / "plain" / "database")} for name in (testing, preview)
    }
    old_data = DataSet(product="shop", lane="testing", data_set=testing, volumes=(testing,), networks=(), databases=())
    preview_data = old_data.model_copy(update={"data_set": preview, "lane": "preview-1", "volumes": (preview,)})
    assert host.read_folder_data(old_data, options, overlay_copy.read_folder(tmp_path, testing, None)).live_backup_at == captured
    assert host.read_folder_data(preview_data, options, overlay_copy.read_folder(tmp_path, preview, None)).live_backup_at == captured

    (tmp_path / testing / "restore.json").write_text("unreadable")
    unread = host.read_folder_data(preview_data, options, overlay_copy.read_folder(tmp_path, preview, None))
    assert unread.live_backup_at is None and unread.storage_ready

    source = tmp_path / testing
    (source / "restore.json").write_text(storage.snapshot_record(original))
    (source / "preview" / "plain" / "database").mkdir(parents=True)
    checked = storage.snapshot_record(from_testing)
    (source / "preview" / "receipt.json").write_text(checked)
    copied = tmp_path / "preview-with-origin"
    (copied / "incoming").mkdir(parents=True)
    (copied / "owner").write_text("shop/preview-1")

    def local_copy(*command: str) -> None:
        if command[0] == "cp":
            shutil.copytree(command[-2], command[-1])

    monkeypatch.setattr(overlay_copy, "run", local_copy)
    overlay_copy.restore_preview(source, copied, "shop/preview-1", checked)
    overlay_copy.finish_restore(copied, "shop/preview-1", checked, ("database",))
    assert (copied / "restore.json").read_text() == checked

    unwritable = tmp_path / "preview-without-origin"
    (unwritable / "incoming").mkdir(parents=True)
    (unwritable / "owner").write_text("shop/preview-1")
    overlay_copy.preview_origin_file(unwritable, testing).mkdir()
    overlay_copy.restore_preview(source, unwritable, "shop/preview-1", checked)
    overlay_copy.finish_restore(unwritable, "shop/preview-1", checked, ("database",))
    assert (unwritable / "restore.json").read_text() == checked

    shutil.rmtree(source)
    after_refresh = preview_data.model_copy(update={"data_set": copied.name, "volumes": (copied.name,)})
    options[copied.name] = {"type": "none", "o": "bind", "device": str(storage.DATA / copied.name / "plain" / "database")}
    observed = overlay_copy.read_folder(tmp_path, copied.name, None)
    assert host.read_folder_data(after_refresh, options, observed).live_backup_at == captured
    assert host.read_folder_data(after_refresh, {}, observed).live_backup_at is None


def test_bed_storage_loss_marks_one_folder_unread_and_only_pauses_its_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "test", storage_root=str(storage.DATA), restricted=True)
    items = [
        DataSet(product="shop", lane="testing", data_set=name, volumes=(name,), networks=(), databases=())
        for name in ("clone", "source")
    ]
    options: dict[str, dict[str, str] | None] = {}
    for item in items:
        device = storage.DATA / item.data_set / "plain" / "database"
        options[item.data_set] = {"type": "none", "o": "bind", "device": str(device)}
    seen = overlay_copy.FolderRead("shop/testing", None, "")
    monkeypatch.setattr(holds, "HOLDS", tmp_path)
    monkeypatch.setattr(odoo_probe, "pause", holds.consume)
    target = "testing.shop.test"
    for point in ("lose-inventory", "reread-inventory"):
        (tmp_path / point).write_text(f"{target}/{items[0].data_set}")
    observe = odoo_probe.lose_inventory(ContainerHost.read_folder_data)

    with odoo_probe.working.set(target):
        unread, sibling = [observe(host, item, options, seen) for item in items]
        assert not unread.storage_ready and unread.storage_error
        assert sibling.storage_ready and sibling.storage_error is None
        assert (tmp_path / "reread-inventory").exists()
        restored = observe(host, items[0], options, seen)

    assert (tmp_path / "reread-inventory.reached").exists()
    assert restored.storage_ready and restored.storage_error is None


def test_a_bed_storage_loss_reaches_the_storage_read_of_a_whole_look(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = ContainerHost(RecordingDocker().as_client(), "test", storage_root=str(storage.DATA), restricted=True)
    clone = DataSet(product="shop", lane="testing", data_set="clone", volumes=("clone",), networks=(), databases=())
    folders = Mock(return_value=[overlay_copy.FolderRead("shop/testing", None, "")])
    monkeypatch.setattr(container_host, "on_host_from", Mock(return_value=OnHost([], [], [clone])))
    monkeypatch.setattr(container_host, "ThreadPoolExecutor", odoo_probe.LaneThreads)
    monkeypatch.setattr(storage.Storage, "inventory_folders", folders)
    monkeypatch.setattr(ContainerHost, "read_folder_data", odoo_probe.lose_inventory(ContainerHost.read_folder_data))
    monkeypatch.setattr(holds, "HOLDS", tmp_path)
    (tmp_path / "lose-inventory").write_text("testing.shop.test/clone")

    with odoo_probe.working.set("testing.shop.test"):
        [lost] = host.read().data_sets
        [reread] = host.read().data_sets

    assert lost.storage_error and reread.storage_error is None


@pytest.mark.parametrize("failure_before_read", [True, False])
def test_an_inventory_group_failure_keeps_completed_groups_without_further_reads(
    monkeypatch: pytest.MonkeyPatch, failure_before_read: bool
) -> None:
    items = [
        DataSet(product="shop", lane="testing", data_set=name, volumes=(), networks=(), databases=())
        for name in ("first", "second", "third")
    ]
    error = ContainerHostError("No more storage observations")
    observed = json.dumps([{"owner": "shop/testing", "state": None, "receipt": ""}])
    read = Mock(side_effect=[observed, error])
    check_time = Mock(side_effect=[None, error if failure_before_read else None])
    monkeypatch.setattr(storage, "INVENTORY_FOLDERS_PER_READ", 1)
    reader = storage.Storage.for_location(str(storage.DATA), read)

    first, second, third = reader.inventory_folders(items, check_time)

    assert (first.owner, first.error) == ("shop/testing", None)
    assert second.error == third.error == str(error)
    assert read.call_count == (1 if failure_before_read else 2)


def test_a_server_that_does_not_accept_connections_is_not_asked_for_its_logins() -> None:
    docker = RecordingDocker()
    database_made(docker)
    server = database_read(docker, ExecResult(2))
    assert (server.accepts_connections, server.unheld_logins, len(docker.containers.by_name[DATABASE].calls)) == (False, None, 4)


def test_a_database_that_never_accepts_connections_is_an_error_after_its_deadline() -> None:
    docker = RecordingDocker()
    database_made(docker)
    seconds, waits_before_the_test_gives_up = iter(range(1000)), iter([None] * 200)
    host = ContainerHost(
        docker.as_client(), "test", sleep=lambda _seconds: next(waits_before_the_test_gives_up), clock=lambda: next(seconds)
    )
    with pytest.raises(ContainerHostError, match="did not accept connections within 60 s"):
        host.await_database(DATABASE)


def test_a_background_service_that_keeps_starting_again_fails_its_watch() -> None:
    docker = RecordingDocker()
    docker.api.system_times = iter(["2026-11-15T20:00:00.5Z"] * 100)
    clock = iter(range(1000))
    host = ContainerHost(docker.as_client(), "test", sleep=lambda _seconds: None, clock=lambda: next(clock))
    with pytest.raises(PartStopped, match="keeps starting again"):
        host.await_background_service("shop-testing-1-background-service", 3)


def test_nothing_is_attached_to_a_lanes_network_that_exists_and_is_not_quiet() -> None:
    docker = RecordingDocker()
    docker.networks.made[LANE_NETWORK] = network(True, {}, name=LANE_NETWORK, labels={})
    with pytest.raises(ContainerHostError, match="not quiet"):
        ContainerHost(docker.as_client(), "test").start_instance(TARGET, "shop-testing-1", None)
    assert docker.containers.by_name == {}


@pytest.mark.parametrize("left", [WEB, BACKGROUND_SERVICE])
def test_a_secret_is_read_from_whatever_still_holds_it_whichever_containers_are_gone(left: str) -> None:
    docker = RecordingDocker()
    holding_a_login(docker, WEB)
    holding_a_login(docker, BACKGROUND_SERVICE)
    for name, holder in docker.containers.by_name.items():
        holder.removed = name != left
    assert ContainerHost(docker.as_client(), "test").read_secrets() == {LOGIN["PGPASSWORD"]}


def test_the_password_a_database_was_first_started_with_is_read_as_a_secret_though_its_set_up_removes_it() -> None:
    docker = RecordingDocker()
    database_made(docker)
    restarted_launchplane = ContainerHost(docker.as_client(), "test")
    assert restarted_launchplane.read_secrets() == {given_to(docker, DATABASE)["POSTGRES_PASSWORD"]}


def test_a_secret_this_launchplane_gave_out_stays_one_after_everything_holding_it_is_gone() -> None:
    docker = RecordingDocker()
    host = database_made(docker)
    password = given_to(docker, DATABASE)["POSTGRES_PASSWORD"]
    host.retire_instance(DATABASE)
    assert (docker.containers.by_name[DATABASE].removed, host.read_secrets()) == (True, {password})


def test_a_reading_of_one_lane_lists_and_notes_only_that_lane() -> None:
    docker = RecordingDocker()
    holding_a_login(docker, WEB)
    other = DATA_SET_LABELS | {"launchplane.lane": "other", SECRET_VARIABLES_LABEL: "PGPASSWORD", "launchplane.part": "cache"}
    docker.containers.create(
        "shop:a", name="odd", labels=other, environment={"PGPASSWORD": "x"}, volumes={}, restart_policy={"Name": ""}
    )
    host = ContainerHost(docker.as_client(), "test")
    assert [instance.container for instance in host.read(("shop", "testing")).instances] == [WEB]
    assert host.secrets_seen() == {LOGIN["PGPASSWORD"]}


def test_a_secret_is_noted_before_the_reading_fails_over_the_container_that_holds_it() -> None:
    docker = RecordingDocker()
    labels = DATA_SET_LABELS | {SECRET_VARIABLES_LABEL: "PGPASSWORD", "launchplane.part": "cache"}
    docker.containers.create("shop:a", name="odd", labels=labels, environment=LOGIN, volumes={}, restart_policy={"Name": ""})
    host = ContainerHost(docker.as_client(), "test")
    with pytest.raises(ContainerHostError, match="part cache"):
        host.read()
    assert host.secrets_seen() == {LOGIN["PGPASSWORD"]}


def test_one_container_docker_will_not_describe_leaves_the_others_secrets_known() -> None:
    docker = RecordingDocker()
    docker.containers.create("shop:a", name="gone", labels=DATA_SET_LABELS, environment={})
    holding_a_login(docker, WEB)
    host = ContainerHost(docker.as_client(), "test")

    def describe(name: str) -> object:
        if name == "gone":
            raise APIError("No such container")
        return docker.api.inspect_container(name)

    with patch.object(host, "describe", side_effect=describe), pytest.raises(ContainerHostError, match="refused to describe"):
        host.read()
    assert host.secrets_seen() == {LOGIN["PGPASSWORD"]}


def test_a_password_read_to_give_to_a_background_service_is_a_secret_at_once() -> None:
    docker = RecordingDocker()
    holding_a_login(docker, WEB)
    restarted_launchplane = ContainerHost(docker.as_client(), "test")
    restarted_launchplane.start_background_service(TARGET, WEB, LINK, ["work"])
    assert restarted_launchplane.secrets_seen() == {LOGIN["PGPASSWORD"]}


def test_a_description_of_unexpected_shape_is_an_error_that_repeats_nothing_docker_answered() -> None:
    described = {"Name": "/shop-testing-1", "Config": {"Env": ["PGPASSWORD=hunter2-hunter2"]}}
    with pytest.raises(ContainerHostError, match="State: Field required") as refused:
        read([container("shop-testing-1", "web", [])], described=[described])
    assert "hunter2" not in str(refused.value)


def test_a_container_listed_and_not_described_is_an_error_not_one_that_holds_no_login() -> None:
    with pytest.raises(ContainerHostError, match="did not describe it"):
        logins_held(Listed(container_summaries([container("shop-testing-1", "web", [])]), {}))


def bot_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ContainerHost, LaneBuild]:
    monkeypatch.setenv("LAUNCHPLANE_TEST_SETTINGS_DIR", str(tmp_path))
    host = ContainerHost(RecordingDocker().as_client(), "test")
    private = tmp_path / TARGET.product / TARGET.lane
    private.mkdir(parents=True)
    bot = Product(single_instance=True, health_path="/health")
    target = TARGET.model_copy(update={"published": True, "run": bot.run, "build": f"ghcr.io/test/shop@sha256:{'a' * 64}"})
    for variable in container_host.BOT_INPUTS:
        (private / variable).write_text(f"invented-{variable}")
    return host, target


def test_bot_inputs_refuse_unpublished_builds_other_lanes_and_incomplete_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, target = bot_host(tmp_path, monkeypatch)
    private = tmp_path / target.product / target.lane
    for lane in ("production", "../testing"):
        with pytest.raises(ContainerHostRefused):
            host.bot_inputs(target.model_copy(update={"lane": lane}))
    with pytest.raises(ContainerHostRefused):
        host.bot_inputs(target.model_copy(update={"published": False}))
    (private / "AGENT_SESSION_TOKEN").unlink()
    with pytest.raises(ContainerHostRefused):
        host.bot_inputs(target)


def test_a_timeout_preparing_a_bot_volume_leaves_the_request_retryable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host, target = bot_host(tmp_path, monkeypatch)
    volumes = Mock()
    volumes.get.side_effect = ReadTimeout("scratch timed out")
    monkeypatch.setattr(host.client, "volumes", volumes, raising=False)
    with pytest.raises(ContainerHostError) as failure:
        host.prepare_build(target)
    assert not isinstance(failure.value, ContainerHostRefused)
    volumes.create.assert_not_called()


def stopped_bot(options: container_host.RunOptions) -> RecordingContainer:
    bot = RecordingContainer(
        options.container,
        options.labels,
        [f"{key}={value}" for key, value in options.environment.items()],
        {},
        status="exited",
        entrypoint=options.entrypoint,
    )
    bot.mounts = [
        {"Name": name, "Type": "volume", "Destination": destination, "RW": True} for name, destination in options.volumes.items()
    ]
    return bot


def test_production_bot_uses_only_its_own_inputs_and_cannot_restart_with_stale_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, testing = bot_host(tmp_path, monkeypatch)
    monkeypatch.setenv("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", str(tmp_path / "production-settings"))
    production = testing.model_copy(update={"lane": "production"})
    with pytest.raises(ContainerHostRefused):
        host.bot_inputs(production)
    folder = tmp_path / "production-settings" / testing.product / "production" / "initial"
    folder.mkdir(parents=True)
    for key in container_host.BOT_INPUTS:
        (folder / key).write_text(f"production-fixture-{key}")
    overrides = {"DISCORD_BLUE_AGENT_CHANNEL_ID": "17000000000000", "DISCORD_BLUE_OPERATOR_ROLE_NAME": "Fixture Operators"}
    for key, value in overrides.items():
        (folder / key).write_text(value)
    testing_values = host.bot_inputs(testing)
    private = host.bot_inputs(production)
    assert not set(private.values()).intersection(testing_values.values())
    volumes = Mock()
    volumes.get.side_effect = NotFound("empty host")

    def create(name: str, driver: str, labels: dict[str, str]) -> Mock:
        return Mock(attrs={"Name": name, "Driver": driver, "Labels": labels})

    volumes.create.side_effect = create
    monkeypatch.setattr(host.client, "volumes", volumes, raising=False)
    host.prepare_build(production)
    args, kwargs = volumes.create.call_args
    assert args == (container_host.production_bot_volume(testing.product),)
    volumes.get.side_effect = None
    volumes.get.return_value.attrs = {"Labels": kwargs["labels"], "Driver": kwargs["driver"]}
    monkeypatch.setattr(host, "bot_egress", Mock(return_value="prod-egress"))
    options = host.bot_options(production, host.instance_options(production, "older-bot", None, None))
    assert {key: options.environment[key] for key in overrides} == overrides
    assert set(overrides.values()) <= host.secrets_seen()
    earlier = stopped_bot(options)
    monkeypatch.setattr(host.client.containers, "get", Mock(return_value=earlier))
    for key in ("AGENT_SESSION_TOKEN", "DISCORD_BLUE_OPERATOR_ROLE_NAME"):
        changed = f"revised-{key}"
        path = folder / key
        saved = path.read_text()
        path.write_text(changed)
        with pytest.raises(ContainerHostRefused, match="stale bot settings") as error:
            host.start_part(earlier.name)
        assert changed not in str(error.value)
        assert host.bot_options(production, options).environment[key] == changed
        path.write_text(saved)
    (folder / "DISCORD_BLUE_OPERATOR_ROLE_NAME").unlink()
    with pytest.raises(ContainerHostRefused, match="stale bot settings"):
        host.start_part(earlier.name)
    assert not earlier.calls
    assert host.bot_inputs(testing) == testing_values

    defaults = stopped_bot(host.bot_options(production, host.instance_options(production, "with-defaults", None, None)))
    defaults.environment.append("DISCORD_BLUE_OPERATOR_ROLE_NAME=Image Default")
    monkeypatch.setattr(host.client.containers, "get", Mock(return_value=defaults))
    host.start_part(defaults.name)
    assert defaults.status == "running"


def test_one_state_volume_cannot_switch_bot_or_server_on_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host, target = bot_host(tmp_path, monkeypatch)
    private = tmp_path / target.product / target.lane
    inputs = host.bot_inputs(target)
    assert inputs["DISCORD_TOKEN"] == (private / "DISCORD_TOKEN").read_text()
    assert set(inputs.values()) <= host.secrets_seen()
    with pytest.raises(ContainerHostRefused, match="testing lane and a production lane only"):
        host.bot_inputs(target.model_copy(update={"lane": "preview-42"}))
    volumes = Mock()
    monkeypatch.setattr(host.client, "volumes", volumes, raising=False)
    volumes.get.side_effect = NotFound("empty host")

    def create_volume(name: str, driver: str, labels: dict[str, str]) -> Mock:
        volume = Mock(attrs={"Name": name, "Labels": labels, "Driver": driver})
        volumes.get.side_effect = None
        volumes.get.return_value = volume
        return volume

    volumes.create.side_effect = create_volume
    host.prepare_build(target)
    assert all(value not in str(volumes.get.return_value.attrs) for value in inputs.values())
    host.prepare_build(target)
    monkeypatch.setattr(host, "run_on_bot_state", Mock(return_value=0))
    monkeypatch.setattr(host, "ensure_egress", Mock(return_value="test-egress"))
    options = host.bot_options(target, host.instance_options(target, "earlier", None, None))
    assert options.volumes == {volumes.get.return_value.attrs["Name"]: target.run.files}
    assert options.environment["DISCORD_BLUE_STATE_DIR"] == target.run.files
    assert "test-egress" in options.networks
    earlier = RecordingContainer(
        options.container,
        options.labels,
        [f"{key}={value}" for key, value in options.environment.items()],
        {},
        status="exited",
        entrypoint=options.entrypoint,
    )
    monkeypatch.setattr(host.client.containers, "get", Mock(return_value=earlier))
    with pytest.raises(ContainerHostRefused):
        host.start_part(earlier.name)
    earlier.mounts = [
        {"Name": name, "Type": "volume", "Destination": destination, "RW": True} for name, destination in options.volumes.items()
    ]
    for key in ("DISCORD_TOKEN", "DISCORD_BLUE_GUILD_ID"):
        (private / key).write_text("different-private-value")
        with pytest.raises(ContainerHostRefused) as refusal:
            host.prepare_build(target)
        assert "different-private-value" not in str(refusal.value)
        with pytest.raises(ContainerHostRefused):
            host.start_part(earlier.name)
        assert not earlier.calls
        (private / key).write_text(inputs[key])
    bridge = private / "AGENT_SESSION_TOKEN"
    bridge.write_text("rotated-bridge")
    host.prepare_build(target)
    with pytest.raises(ContainerHostRefused):
        host.start_part(earlier.name)
    assert not earlier.calls
    bridge.write_text(inputs[bridge.name])
    earlier.environment = [f"{key}={value}" for key, value in inputs.items()]
    with pytest.raises(ContainerHostRefused):
        host.start_part(earlier.name)
    earlier.environment = [f"{key}={value}" for key, value in options.environment.items()]
    host.start_part(earlier.name)
    assert earlier.status == "running"


def run_in_shell(script: str, *arguments: str) -> int:
    import subprocess

    return subprocess.run(["sh", "-c", script, *arguments], check=False).returncode  # noqa: S603, S607


def test_every_bot_container_removes_its_saved_session_before_its_image_starts(tmp_path: Path) -> None:
    checkpoint = tmp_path / container_host.BOT_CHECKPOINT.name
    checkpoint.write_text('{"gateway": "wss://gateway-us-east1-d.discord.gg"}')
    started = tmp_path / "started"
    _, _, script = container_host.FRESH_BOT_START
    assert run_in_shell(script, str(checkpoint), "touch", str(started)) == 0
    assert not checkpoint.exists() and started.exists()


def test_a_production_bot_needs_a_file_besides_its_saved_session(tmp_path: Path) -> None:
    checkpoint = tmp_path / container_host.BOT_CHECKPOINT.name
    checkpoint.write_text("{}")
    (tmp_path / ".config" / "discord-blue").mkdir(parents=True)
    (tmp_path / ".launchplane-returned").touch()
    assert run_in_shell(container_host.HAS_BOT_FILES, str(tmp_path), str(checkpoint)) == 1
    (tmp_path / "agent-sessions.json").write_text("{}")
    assert run_in_shell(container_host.HAS_BOT_FILES, str(tmp_path), str(checkpoint)) == 0


def test_a_bot_starts_through_its_images_own_command_after_the_fresh_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host, target = bot_host(tmp_path, monkeypatch)
    monkeypatch.setattr(host, "bot_volume", Mock(return_value="private"))
    monkeypatch.setattr(host, "ensure_egress", Mock(return_value="egress"))
    options = host.bot_options(target, host.instance_options(target, "fresh", None, None))
    assert (options.entrypoint, options.command) == (
        list(container_host.FRESH_BOT_START),
        [str(container_host.BOT_CHECKPOINT), "/entry", "serve"],
    )


def test_a_stopped_bots_outdated_connection_is_replaced_but_never_a_running_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "test")
    regional = (*container_host.BOT_ENDPOINTS, Endpoint(hostname="gateway-us-east1-d.discord.gg"))
    bot = RecordingContainer("bot", {container_host.TESTING_STATE: "shop", LANE_LABEL: "testing"}, [], {}, status="running")
    live = RecordingContainer("live", {container_host.TESTING_STATE: "shop", LANE_LABEL: "production"}, [], {}, status="running")
    helper = RecordingContainer(egress_name(bot.name), {EGRESS_STAMP: egress_revision(regional)}, [], {})
    docker.containers.by_name.update({bot.name: bot, live.name: live, helper.name: helper})
    fresh = Mock(return_value=0)
    monkeypatch.setattr(host, "run_on_bot_state", fresh)
    monkeypatch.setattr(container_host, "routes_for", Mock(return_value=b"{}"))
    monkeypatch.setattr(host, "await_egress", Mock())
    with pytest.raises(ContainerHostRefused):
        host.bot_egress("shop", "testing", "private", bot.name)
    assert not helper.removed and not fresh.called
    bot.status = "exited"
    host.bot_egress("shop", "testing", "private", bot.name)
    assert helper.removed
    assert docker.containers.get(helper.name).labels[EGRESS_STAMP] == egress_revision(container_host.BOT_ENDPOINTS)


def test_a_bot_never_starts_while_its_discord_identity_runs_in_any_lane_or_product(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, target = bot_host(tmp_path, monkeypatch)
    inputs = host.bot_inputs(target)
    token, bridge = inputs["DISCORD_TOKEN"], inputs["AGENT_SESSION_TOKEN"]
    monkeypatch.setattr(host, "bot_volume", Mock(return_value="state"))
    monkeypatch.setattr(host, "bot_egress", Mock(return_value="egress"))
    other = RecordingContainer(
        "other-production-0",
        {container_host.TESTING_STATE: "other", LANE_LABEL: "production"},
        [f"DISCORD_TOKEN={token}"],
        {},
        status="running",
    )
    cast(RecordingDocker, cast(object, host.client)).containers.by_name[other.name] = other
    with pytest.raises(ContainerHostRefused, match="other-production-0 already runs with this bot's Discord identity"):
        host.bot_options(target, host.instance_options(target, "candidate", None, None))
    other.environment = ["DISCORD_TOKEN=another-identity", f"AGENT_SESSION_TOKEN={bridge}"]
    with pytest.raises(ContainerHostRefused, match="agent-session bridge token"):
        host.bot_options(target, host.instance_options(target, "candidate", None, None))
    other.environment = ["DISCORD_TOKEN=another-identity", "AGENT_SESSION_TOKEN=another-bridge"]
    host.bot_options(target, host.instance_options(target, "candidate", None, None))
    other.environment = [f"DISCORD_TOKEN={token}"]
    other.status = "exited"
    host.bot_options(target, host.instance_options(target, "candidate", None, None))


def test_a_bot_start_checks_its_identity_while_no_other_bot_can_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host, target = bot_host(tmp_path, monkeypatch)
    held: list[bool] = []

    def check(_private: dict[str, str], _starting: str) -> None:
        held.append(host.bot_starts.locked())

    monkeypatch.setattr(host, "refuse_running_identity", check)
    monkeypatch.setattr(host, "bot_volume", Mock(return_value="state"))
    monkeypatch.setattr(host, "bot_egress", Mock(return_value="egress"))
    monkeypatch.setattr(host, "run_part", Mock())
    host.start_instance(target, "candidate", None)
    assert held == [True] and not host.bot_starts.locked()


def test_restarting_another_product_never_waits_for_a_bot_start() -> None:
    from threading import Thread

    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "test")
    site = RecordingContainer("site", {}, [], {}, status="exited")
    docker.containers.by_name[site.name] = site
    with host.bot_starts:
        restart = Thread(target=host.start_part, args=(site.name,))
        restart.start()
        restart.join(timeout=5)
    assert not restart.is_alive() and site.status == "running"


def test_a_fresh_bot_volume_does_not_import_the_image_build_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host, target = bot_host(tmp_path, monkeypatch)
    create = Mock()
    monkeypatch.setattr(host.client.containers, "create", create)
    monkeypatch.setattr(host, "bot_volume", Mock(return_value="state"))
    monkeypatch.setattr(host, "bot_egress", Mock(return_value="egress"))
    options = host.bot_options(target, host.instance_options(target, "candidate", None, None))
    host.create(options)
    [mount] = create.call_args.kwargs["mounts"]
    assert mount["VolumeOptions"]["NoCopy"] and mount["Target"] == target.run.files
    assert not create.call_args.kwargs["volumes"]


def test_checking_the_previous_writer_includes_every_lane_and_skips_unrelated_products() -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "test")
    for name, lane, product in (("preview", "preview-42", "bot"), ("testing", "testing", "bot"), ("other", "testing", "shop")):
        target = TARGET.model_copy(update={"lane": lane, "product": product})
        host.create(host.instance_options(target, name, None, None))
    assert {part.container for part in host.read_for_move("bot").instances} == {"preview", "testing"}


@pytest.mark.parametrize("shared", list(container_host.BOT_IDENTITY))
def test_testing_and_production_never_start_on_one_identity_even_while_the_other_lane_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: str
) -> None:
    host, testing = bot_host(tmp_path, monkeypatch)
    monkeypatch.setenv("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", str(tmp_path / "production-settings"))
    lane = tmp_path / "production-settings" / testing.product / "production"
    for bundle in ("initial", "rotated"):
        (lane / bundle).mkdir(parents=True)
        for key in container_host.BOT_INPUTS:
            (lane / bundle / key).write_text(f"production-{bundle}-{key}")
    production = testing.model_copy(update={"lane": "production"})
    monkeypatch.setattr(host, "bot_volume", Mock(return_value="state"))
    monkeypatch.setattr(host, "bot_egress", Mock(return_value="egress"))
    host.bot_options(testing, host.instance_options(testing, "testing-bot", None, None))
    host.bot_options(production, host.instance_options(production, "production-bot", None, None))

    (lane / "rotated" / shared).write_text((tmp_path / testing.product / "testing" / shared).read_text())
    with pytest.raises(ContainerHostRefused, match="testing and production lanes") as refused:
        host.bot_options(testing, host.instance_options(testing, "testing-bot", None, None))
    assert "invented" not in str(refused.value)
    (lane / "initial" / shared).write_text((tmp_path / testing.product / "testing" / shared).read_text())
    with pytest.raises(ContainerHostRefused, match="testing and production lanes"):
        host.bot_options(production, host.instance_options(production, "production-bot", None, None))


def production_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, product: str) -> Path:
    monkeypatch.setenv("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", str(tmp_path / "production-settings"))
    bundle = tmp_path / "production-settings" / product / "production" / "initial"
    bundle.mkdir(parents=True)
    for key in container_host.BOT_INPUTS:
        (bundle / key).write_text(f"production-{key}")
    return bundle


def test_restarting_a_stopped_testing_bot_is_refused_once_production_holds_its_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, testing = bot_host(tmp_path, monkeypatch)
    bundle = production_bundle(tmp_path, monkeypatch, testing.product)
    monkeypatch.setattr(host, "bot_volume", Mock(return_value="state"))
    monkeypatch.setattr(host, "bot_egress", Mock(return_value="egress"))
    options = host.bot_options(testing, host.instance_options(testing, "testing-bot", None, None))
    resting = stopped_bot(options)
    monkeypatch.setattr(host.client.containers, "get", Mock(return_value=resting))
    (bundle / "DISCORD_TOKEN").write_text((tmp_path / testing.product / "testing" / "DISCORD_TOKEN").read_text())
    with pytest.raises(ContainerHostRefused, match="testing and production lanes"):
        host.start_part(resting.name)
    assert not resting.calls


def test_an_existing_production_bot_can_restart_with_its_previous_command_only_if_it_still_has_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, testing = bot_host(tmp_path, monkeypatch)
    production_bundle(tmp_path, monkeypatch, testing.product)
    target = testing.model_copy(update={"lane": "production"})
    monkeypatch.setattr(host, "bot_volume", Mock(return_value="state"))
    monkeypatch.setattr(host, "ensure_egress", Mock(return_value="egress"))
    files = Mock(return_value=0)
    monkeypatch.setattr(host, "run_on_bot_state", files)
    resting = stopped_bot(host.bot_options(target, host.instance_options(target, "existing", None, None)))
    resting.entrypoint = list(container_host.PREVIOUS_BOT_START)
    monkeypatch.setattr(host.client.containers, "get", Mock(return_value=resting))
    files.return_value = 1
    with pytest.raises(ContainerHostRefused, match="no bot files"):
        host.start_part(resting.name)
    assert not resting.calls
    files.return_value = 0
    host.start_part(resting.name)
    assert resting.status == "running"


def test_a_bot_container_made_before_the_fresh_start_is_never_restarted_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, testing = bot_host(tmp_path, monkeypatch)
    monkeypatch.setattr(host, "bot_volume", Mock(return_value="state"))
    monkeypatch.setattr(host, "bot_egress", Mock(return_value="egress"))
    resting = stopped_bot(host.bot_options(testing, host.instance_options(testing, "testing-bot", None, None)))
    resting.entrypoint = None
    monkeypatch.setattr(host.client.containers, "get", Mock(return_value=resting))
    with pytest.raises(ContainerHostRefused, match="would not start fresh"):
        host.start_part(resting.name)
    assert not resting.calls


def test_a_production_key_the_worker_cannot_read_or_that_is_a_link_refuses_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, testing = bot_host(tmp_path, monkeypatch)
    bundle = production_bundle(tmp_path, monkeypatch, testing.product)
    monkeypatch.setattr(host, "bot_volume", Mock(return_value="state"))
    monkeypatch.setattr(host, "bot_egress", Mock(return_value="egress"))
    (bundle / "DISCORD_TOKEN").chmod(0)
    try:
        with pytest.raises(ContainerHostRefused, match="Could not read the production settings"):
            host.bot_options(testing, host.instance_options(testing, "testing-bot", None, None))
    finally:
        (bundle / "DISCORD_TOKEN").chmod(0o600)
    (bundle / "DISCORD_TOKEN").unlink()
    (bundle / "DISCORD_TOKEN").symlink_to(tmp_path / testing.product / "testing" / "DISCORD_TOKEN")
    with pytest.raises(ContainerHostRefused, match="not a plain file"):
        host.bot_options(testing, host.instance_options(testing, "testing-bot", None, None))


def test_a_production_bot_never_connects_on_an_emptied_state_volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host, testing = bot_host(tmp_path, monkeypatch)
    monkeypatch.setenv("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", str(tmp_path / "production-settings"))
    folder = tmp_path / "production-settings" / testing.product / "production" / "initial"
    folder.mkdir(parents=True)
    for key in container_host.BOT_INPUTS:
        (folder / key).write_text(f"production-fixture-{key}")
    production = testing.model_copy(update={"lane": "production"})
    monkeypatch.setattr(host, "bot_volume", Mock(return_value="private"))
    connect = Mock(return_value="egress")
    monkeypatch.setattr(host, "ensure_egress", connect)
    monkeypatch.setattr(host, "run_on_bot_state", Mock(return_value=1))
    with pytest.raises(ContainerHostRefused, match="no bot files"):
        host.bot_options(production, host.instance_options(production, "candidate", None, None))
    connect.assert_not_called()
    monkeypatch.setattr(host, "run_on_bot_state", Mock(return_value=0))
    host.bot_options(production, host.instance_options(production, "candidate", None, None))
    assert connect.call_args.args[1] == container_host.BOT_ENDPOINTS


def test_production_jobs_use_their_pair_and_private_settings_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from launchplane.odoo import FILES_PATH, JOBS_COMMAND
    from tests.odoo_product import TK

    folder = tmp_path / "shop" / "production"
    folder.mkdir(parents=True)
    private_value = "invented-production-token"
    (folder / "feed-v1").write_text(private_value)
    monkeypatch.setenv("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", str(tmp_path))
    product = TK.model_dump(mode="json")
    product["odoo"]["production_jobs"] = {
        "settings": {"FIXTURE_TOKEN": "feed-v1"},
    }
    description = Product.model_validate(product)
    target = TARGET.model_copy(update={"lane": "production", "run": description.run_for("production")})
    use = replace(LINK, files="d1-files")
    host = ContainerHost(RecordingDocker().as_client(), "test")
    run = Mock()
    monkeypatch.setattr(host, "run_part", run)
    uplink = live_network("shop-web")
    website = Mock(attrs={"NetworkSettings": {"Networks": {uplink: {}}}})
    monkeypatch.setattr(host.client.containers, "get", Mock(return_value=website))
    egress = Mock()
    monkeypatch.setattr(host, "ensure_egress", egress)

    host.start_background_service(target, "shop-web", use, list(JOBS_COMMAND))

    options = run.call_args.args[0]
    jobs = target.run.jobs
    assert jobs is not None
    egress.assert_not_called()
    assert options.volumes == {use.files: FILES_PATH}
    assert set(options.networks) == {use.network, uplink}
    assert options.environment["FIXTURE_TOKEN"] == private_value
    assert "FIXTURE_TOKEN" in options.labels[SECRET_VARIABLES_LABEL]
    for lane in ("production", "testing", "preview-1"):
        web = host.instance_options(target.model_copy(update={"lane": lane, "run": description.run_for(lane)}), "web", use, None)
        assert "FIXTURE_TOKEN" not in web.environment
        assert uplink not in web.networks
    with pytest.raises(ContainerHostRefused):
        host.start_background_service(target.model_copy(update={"lane": "testing"}), "shop-test", use, list(JOBS_COMMAND))


@pytest.mark.parametrize("problem", ["internal", "no gateway", "none"])
def test_live_network_is_checked_and_retired_with_its_website(problem: str) -> None:
    client = Mock()
    host = ContainerHost(client, "test")
    name = "shop-production-web"
    uplink = live_network(name)
    attached: dict[str, dict[str, str]] = {}
    labels = host.instance_options(TARGET.model_copy(update={"lane": "production"}), name, None, None).labels
    web = Mock(labels=labels, attrs={"NetworkSettings": {"Networks": attached}})
    client.containers.get.return_value = web
    bridge = client.networks.get.return_value
    bridge.attrs = {"Internal": problem == "internal"}

    def connect(part: object) -> None:
        assert part is web
        attached[uplink] = {"Gateway": "" if problem == "no gateway" else "gateway"}

    bridge.connect.side_effect = connect
    if problem == "none":
        host.connect_live(name)
        host.connect_live(name)
        bridge.connect.assert_called_once_with(web)
    else:
        with pytest.raises(ContainerHostRefused, match=r"internal|gateway"):
            host.connect_live(name)

    def remove_bridge() -> None:
        web.stop.assert_called_once()
        web.remove.assert_not_called()

    bridge.remove.side_effect = remove_bridge
    host.retire_instance(name)
    web.remove.assert_called_once()
    bridge.remove.assert_called_once()
    client.networks.get.assert_called_with(uplink)
