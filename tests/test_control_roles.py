import os
import secrets
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from launchplane.container_host import ContainerHost
from launchplane.control_release import PRODUCT
from launchplane.control_roles import (
    BACKGROUND_ROLES,
    ComposeHealth,
    ControlRoleName,
    ControlRoles,
    ControlRoleScope,
    ControlScopes,
    control_background_name,
)
from launchplane.docker_answers import CommandResult
from launchplane.instance import (
    LANE_NETWORK,
    DataSet,
    DataSetUse,
    HostNetwork,
    InstanceState,
    LaneBuild,
    LaneReading,
    LaneRoute,
    LoadedRoute,
    Mount,
    RouteStatus,
    RunningBackgroundService,
    RunningInstance,
    WrittenRoute,
    new_generation,
)
from launchplane.judge import Condition, Judgement, Kind, Work, judge
from launchplane.maintenance import resume_jobs
from launchplane.odoo import FILES_PATH
from launchplane.plan import background_service_step
from launchplane.product import Product
from launchplane.steps import BackgroundServiceRefused, StartBackgroundService, StartStopped, Stop

OPERATIONS = "/run/launchplane-operations"
EXECUTOR = "/run/launchplane/executor-tls"
GUEST_ACCESS = "/run/launchplane/guest-access"
PRODUCTION_SETTINGS = "/run/launchplane/production-settings"


@pytest.mark.parametrize("data_compose", ["production/default-control-data.yaml", "production/control-data.yaml"])
def test_the_shared_move_preserves_the_installed_control_role_access(data_compose: str) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("requires Docker Compose to render the installed control roles")
    deployment = Path(__file__).resolve().parents[1] / "deploy/odoo"
    rendered = subprocess.run(  # noqa: S603
        [
            docker,
            "compose",
            "--env-file",
            "/dev/null",
            "-f",
            "compose.yaml",
            "-f",
            "production/compose.yaml",
            "config",
            "--no-env-resolution",
            "--format",
            "json",
        ],
        cwd=deployment,
        env=os.environ | {"LAUNCHPLANE_DOOR_CONFIG": "fixture", "LAUNCHPLANE_CONTROL_DATA_COMPOSE": data_compose},
        capture_output=True,
        check=True,
        text=True,
    )
    profile = ControlRoles.model_validate_json(rendered.stdout)
    registry_value = secrets.token_hex(8)
    registry_value += "$fixture"
    profile.services.worker.environment["LAUNCHPLANE_REGISTRY_PASSWORD"] = registry_value.replace("$", "$$")
    host = ContainerHost(Mock(), "fixture", storage_root="")
    host.system_information = Mock(return_value={"NCPU": 4, "MemTotal": 8 << 30, "MemoryLimit": True})
    host.control_roles = profile
    product = Product.model_validate(
        {
            "database": {"image": "postgres:18"},
            "odoo": {
                "repository": "fixture/control",
                "workflow": "ci.yml",
                "image": "registry.example.invalid/control",
                "addons_path": ["/opt/project/addons"],
                "modules": ["launchplane"],
            },
        }
    )
    target = LaneBuild(product=PRODUCT, lane="production", build="control:fixture", run=product.run_for("production"))
    use = DataSetUse("control", "control-database", "postgres", "control-files")
    instance = "control-web"
    with (
        patch.object(host, "run_part") as start,
        patch.object(host, "connect_control_role") as connect,
        patch.object(host, "find_container", return_value=None),
    ):
        host.start_instance(target, instance, use)
        host.start_background_service(target, instance, use, [])

    connect.assert_called_once_with(instance, "odoo")
    web, worker, reader, jobs = (entry.args[0] for entry in start.call_args_list)
    assert "--workers=9" in web.command
    assert jobs.container == control_background_name(instance, "jobs")
    assert "--max-cron-threads=1" in jobs.command
    assert jobs.scoped_mounts == web.scoped_mounts
    assert worker.container == control_background_name(instance, "worker")
    assert reader.container == control_background_name(instance, "reader")
    assert "lane_worker" in worker.command
    assert "--host-operations" not in worker.command
    assert "lane_worker" in reader.command
    assert "--host-operations" in reader.command
    assert worker.restart == profile.services.worker.restart
    for role in (web, worker, reader, jobs):
        [data] = role.volumes.values()
        assert not any(Path(mount.path).is_relative_to(data) for mount in role.scoped_mounts)
        assert not any(mount.path.endswith("docker.sock") for mount in role.scoped_mounts)
    web_mounts, worker_mounts, reader_mounts = (
        {mount.path: mount for mount in role.scoped_mounts} for role in (web, worker, reader)
    )
    assert web_mounts[OPERATIONS].read_only
    assert EXECUTOR not in web_mounts
    assert not worker_mounts[OPERATIONS].read_only
    assert worker_mounts[GUEST_ACCESS].read_only
    assert worker_mounts[PRODUCTION_SETTINGS].read_only
    assert not reader_mounts[OPERATIONS].read_only
    assert reader_mounts[EXECUTOR].read_only
    assert GUEST_ACCESS not in reader_mounts
    assert PRODUCTION_SETTINGS not in reader_mounts
    assert "LAUNCHPLANE_REGISTRY_PASSWORD" not in web.environment
    assert worker.environment["LAUNCHPLANE_REGISTRY_PASSWORD"] == registry_value
    assert "LAUNCHPLANE_REGISTRY_PASSWORD" not in reader.environment


def test_the_control_move_starts_a_missing_role_even_when_the_others_run() -> None:
    instance = "control-web"
    target = LaneBuild(product=PRODUCT, lane="production", build="control:fixture")
    worker = RunningBackgroundService(
        product=PRODUCT,
        lane=target.lane,
        build=target.build,
        container=control_background_name(instance, "worker"),
        state=InstanceState.RUNNING,
        networks=(),
        running_for_seconds=10,
        instance=instance,
    )
    reader, jobs = (worker.model_copy(update={"container": control_background_name(instance, role)}) for role in ("reader", "jobs"))
    lane = LaneReading(PRODUCT, "production", LaneRoute(None, None), background_services=(worker,))
    scope = ControlRoleScope(mounts=(), networks=())
    judged = Judgement(
        lane, Work.MOVE, Condition.UNDER_WAY, (), {}, control_roles=ControlScopes({"worker": scope, "reader": scope, "jobs": scope})
    )
    start = StartBackgroundService(target, instance, None, (), None)

    assert background_service_step(judged, start, ()) == start
    without_jobs = replace(judged, lane=replace(lane, background_services=(reader, worker)))
    assert background_service_step(without_jobs, start, ()) == start
    both = replace(judged, lane=replace(lane, background_services=(reader, worker, jobs)))
    assert background_service_step(both, start, ()) is None
    failure = BackgroundServiceRefused(reader.container, "The host reader could not start.")
    refused = background_service_step(both, start, (failure,))
    assert isinstance(refused, Stop)
    assert refused.reason == failure.report


def test_the_adopted_control_web_may_only_use_its_installed_outside_network() -> None:
    scope = ControlRoleScope(mounts=(), networks=("installed-control",))
    web = RunningInstance(
        product=PRODUCT,
        lane="production",
        build="control:fixture",
        container="control-web",
        state=InstanceState.RUNNING,
        networks=(LANE_NETWORK, *scope.networks),
    )
    route = LaneRoute(LoadedRoute(web.container, RouteStatus.ENABLED), WrittenRoute(web.container, datetime.now(UTC)))
    networks = {LANE_NETWORK: True, "installed-control": False, "outside": False}
    lane = LaneReading(PRODUCT, "production", route, instances=(web,), network_quiet=networks)
    scopes = ControlScopes({"odoo": scope})

    assert not judge(lane, Product(), Work.MOVE, control_roles=scopes).of_kind(Kind.MISPLACED)
    other = web.model_copy(update={"networks": (*web.networks, "outside")})
    assert judge(replace(lane, instances=(other,)), Product(), Work.MOVE, control_roles=scopes).of_kind(Kind.MISPLACED)


def test_an_earlier_control_build_can_be_copied_and_returned_after_a_role_mount_changes() -> None:
    before = Mount(source="operations", path=OPERATIONS, read_only=True)
    after = Mount(source="operations-new-path", path=OPERATIONS, read_only=True)
    web = RunningInstance(
        product=PRODUCT,
        lane="production",
        build="control:earlier",
        container="control-web",
        state=InstanceState.RUNNING,
        networks=(LANE_NETWORK,),
        mounts=(before,),
    )
    route = LaneRoute(LoadedRoute(web.container, RouteStatus.ENABLED), WrittenRoute(web.container, datetime.now(UTC)))
    lane = LaneReading(PRODUCT, "production", route, instances=(web,), network_quiet={LANE_NETWORK: True})
    current: dict[ControlRoleName, ControlRoleScope] = {"odoo": ControlRoleScope(mounts=(after,), networks=())}

    assert not judge(lane, Product(), Work.MOVE, control_roles=ControlScopes(current, web)).of_kind(Kind.MISPLACED)
    assert judge(lane, Product(), Work.END_MAINTENANCE, control_roles=ControlScopes(current)).of_kind(Kind.MISPLACED)


def test_a_control_reader_can_finish_loading_before_its_health_check_passes() -> None:
    host = ContainerHost(Mock(), "fixture", sleep=Mock(), storage_root="")
    check = ComposeHealth(test=["CMD", "read-socket"], interval="2s", timeout="3s", retries=3)
    answers = [CommandResult(exit_code=1, output="still loading"), CommandResult(exit_code=0, output="")]
    with patch.object(host, "run_in", side_effect=answers) as probe:
        host.await_control_role("control-reader", "reader", check)
    assert probe.call_count == len(answers)


def test_a_control_return_restarts_its_existing_roles_after_the_profile_changes() -> None:
    product = Product.model_validate(
        {
            "database": {"image": "postgres:18"},
            "odoo": {
                "repository": "fixture/control",
                "workflow": "ci.yml",
                "image": "registry.example.invalid/control",
                "addons_path": ["/opt/project/addons"],
                "modules": ["launchplane"],
            },
        }
    )
    data_network, previous_network = "control-data", "earlier-control"
    files = Mount(source="control-files", path=FILES_PATH)
    web = RunningInstance(
        product=PRODUCT,
        lane="production",
        build="control:earlier",
        container="control-web",
        state=InstanceState.RUNNING,
        networks=(LANE_NETWORK, data_network, previous_network),
        data_set="control-data",
        mounts=(files,),
        generation=new_generation(),
        settings_revision=product.settings_revision,
    )
    roles = tuple(
        RunningBackgroundService(
            product=PRODUCT,
            lane=web.lane,
            build=web.build,
            container=control_background_name(web.container, name),
            state=InstanceState.STOPPED,
            instance=web.container,
            networks=(data_network, previous_network),
            data_set=web.data_set,
            running_for_seconds=None,
            mounts=(files, Mount(source="earlier", path=OPERATIONS)),
        )
        for name in BACKGROUND_ROLES
    )
    route = LaneRoute(LoadedRoute(web.container, RouteStatus.ENABLED), WrittenRoute(web.container, datetime.now(UTC)))
    data = DataSet(
        product=PRODUCT,
        lane=web.lane,
        data_set="control-data",
        networks=(HostNetwork(name=data_network, is_quiet=True),),
        volumes=(),
        databases=(),
        files=(files.source,),
    )
    lane = LaneReading(
        PRODUCT,
        "production",
        route,
        instances=(web,),
        background_services=roles,
        data_sets=(data,),
        network_quiet={LANE_NETWORK: True, data_network: True, previous_network: False},
    )
    scopes = ControlScopes({"odoo": ControlRoleScope(mounts=(Mount(source="new", path=OPERATIONS),), networks=())}, earlier=web)
    judged = judge(lane, product, Work.END_MAINTENANCE, control_roles=scopes)

    step = resume_jobs(judged, product, ())
    assert isinstance(step, StartStopped)
    assert step.container in {role.container for role in roles}


def test_an_earlier_build_is_checked_as_it_was_installed_when_a_release_goes_back() -> None:
    def roles(check: str) -> Mock:
        role = Mock(networks=(), healthcheck=ComposeHealth(test=["CMD", check], interval="1s", timeout="1s", retries=1))
        return Mock(role=Mock(return_value=role))

    client = Mock()
    client.containers.get.return_value.attrs = {"Image": "earlier", "NetworkSettings": {"Networks": {}}}
    host = ContainerHost(client, "fixture", storage_root="")
    host.control_roles, host.earlier_control_roles = roles("only-in-the-new-build"), roles("installed")
    part = Mock(status="running", attrs={"Image": "earlier"})
    earlier = Mock(container="earlier-web", networks=())
    with patch.object(host, "find_container", return_value=part), patch.object(host, "run_in") as run_in:
        host.prove_control_roles("earlier-web", earlier=earlier)
        assert {call.args[1][-1] for call in run_in.call_args_list} == {"installed"}
        run_in.reset_mock()
        host.prove_control_roles("new-web", earlier=earlier)
        assert {call.args[1][-1] for call in run_in.call_args_list} == {"only-in-the-new-build"}
