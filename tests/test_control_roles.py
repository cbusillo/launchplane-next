import os
import secrets
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from launchplane.container_host import ContainerHost
from launchplane.control_release import PRODUCT
from launchplane.control_roles import ControlRoles, control_background_name
from launchplane.instance import DataSetUse, InstanceState, LaneBuild, LaneReading, LaneRoute, RunningBackgroundService
from launchplane.judge import Condition, Judgement, Work
from launchplane.plan import background_service_step
from launchplane.product import Product
from launchplane.steps import StartBackgroundService

OPERATIONS = "/run/launchplane-operations"
EXECUTOR = "/run/launchplane/executor-tls"
GUEST_ACCESS = "/run/launchplane/guest-access"
PRODUCTION_SETTINGS = "/run/launchplane/production-settings"


def test_the_shared_move_preserves_the_installed_control_role_access() -> None:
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
        env=os.environ | {"LAUNCHPLANE_DOOR_CONFIG": "fixture", "LAUNCHPLANE_CONTROL_DATA_COMPOSE": ""},
        capture_output=True,
        check=True,
        text=True,
    )
    profile = ControlRoles.model_validate_json(rendered.stdout)
    registry_value = secrets.token_hex(8)
    profile.services.worker.environment["LAUNCHPLANE_REGISTRY_PASSWORD"] = registry_value
    host = ContainerHost(Mock(), "fixture", storage_root="")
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
    web, worker, reader = (entry.args[0] for entry in start.call_args_list)
    assert worker.container == control_background_name(instance, "worker")
    assert reader.container == control_background_name(instance, "reader")
    assert "lane_worker" in worker.command and "--host-operations" not in worker.command
    assert "lane_worker" in reader.command and "--host-operations" in reader.command
    assert worker.restart == profile.services.worker.restart
    for role in (web, worker, reader):
        assert set(role.volumes.values()) == {"/volumes/data"}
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


def test_the_control_move_starts_a_missing_host_reader_even_when_its_worker_runs() -> None:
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
    reader = worker.model_copy(update={"container": control_background_name(instance, "reader")})
    lane = LaneReading(PRODUCT, "production", LaneRoute(None, None), background_services=(worker,))
    judged = Judgement(lane, Work.MOVE, Condition.UNDER_WAY, (), {}, installed_control=True)
    start = StartBackgroundService(target, instance, None, (), None)

    assert background_service_step(judged, start, ()) == start
    both = replace(judged, lane=replace(lane, background_services=(reader, worker)))
    assert background_service_step(both, start, ()) is None
