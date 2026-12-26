from unittest.mock import patch

import pytest
from pydantic import ValidationError

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostRefused
from launchplane.docker_sizing import ConfiguredLimit, UsageSample, observed_limit
from launchplane.instance import LaneBuild
from launchplane.product import Product
from launchplane.sizing import MIB, ODOO_BASE_MIB, Limit, OdooSize, Size
from launchplane.steps import Outcome
from launchplane.telling import Witness
from tests.odoo_product import TK
from tests.pretend_host import EARLIER, GENERATION, Given, lanes_on
from tests.recording_docker import RecordingDocker


def test_sizing_cannot_change_a_live_settings_revision() -> None:
    resized = TK.with_lane_size({"sizing": {"cpu_millis": 2000, "memory_mib": 4096}})
    assert resized.run.limit is not None
    assert resized.settings_revision == TK.settings_revision
    assert TK.with_lane_size({}).run.limit is None


def test_legacy_events_flag_does_not_replace_a_sized_website_on_the_same_build() -> None:
    product = Product().with_lane_size({"sizing": {"cpu_millis": 1000, "memory_mib": 512}})
    proxy = Given().proxy()
    lanes = lanes_on(proxy, product)
    target = LaneBuild(product="site", lane="testing", build="same")
    serving = lanes.move(target, EARLIER, 1).container_receiving_visitors
    assert serving
    proxy.host.instances[serving] = proxy.host.instances[serving].model_copy(update={"events": True})

    repeated = lanes.move(target, GENERATION, 1)
    assert repeated.outcome == Outcome.UNCHANGED and repeated.container_receiving_visitors == serving


@pytest.mark.parametrize("mib", [1024, 2048, 4096, 16384])
def test_odoo_master_http_and_gevent_workers_fit_inside_the_applied_memory_limit(mib: int) -> None:
    size = Size(cpu_millis=8000, memory_mib=mib)
    product = TK.with_lane_size({"sizing": size.model_dump()})
    app, db = product.run.limit, product.database_limit
    assert app and db
    configured = OdooSize.within(app, db)
    assert configured.workers > 0 and 0 < configured.soft < configured.hard
    assert ODOO_BASE_MIB * MIB + (configured.workers + 1) * configured.hard <= app.memory
    assert configured.connections * (configured.workers + 2) < db.connections
    assert app.memory + db.memory == size.memory_mib * MIB
    assert product.jobs_for("testing") is None


def test_an_incomplete_or_too_small_odoo_budget_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Size.model_validate({"cpu_millis": 2000})
    with pytest.raises(ValueError, match="leave room"):
        Product.model_validate(TK.model_dump() | {"sizing": {"cpu_millis": 1000, "memory_mib": 256}})


def test_web_and_new_database_ask_docker_for_their_own_share() -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "sizing-test")
    description = TK.with_lane_size({"sizing": {"cpu_millis": 2000, "memory_mib": 4096}})
    target = LaneBuild(product="fixture", lane="testing", build="same", run=description.run)
    app, database = target.run.limit, description.database_limit
    assert app and database
    with patch.object(docker.containers, "create", wraps=docker.containers.create) as made:
        host.start_instance(target, "fixture-web", None)
        host.create_database("fixture", "testing", "data", "network", "volume", "postgres", limit=database)
        web, db = made.call_args_list
    for call, limit in ((web, app), (db, database)):
        assert call.kwargs["nano_cpus"] == limit.nano_cpus
        assert call.kwargs["mem_limit"] == call.kwargs["memswap_limit"] == limit.memory
    assert db.args[1] == database.postgres()


def test_docker_configuration_is_not_proof_of_the_kernel_limits() -> None:
    caps = ConfiguredLimit.model_validate({"NanoCpus": 750_000_000, "Memory": 2048, "MemorySwap": 2048})
    assert observed_limit(caps, "2048\n0\n75000 100000") == Limit(750, 2048)
    assert observed_limit(caps, "max\n0\n75000 100000") is None
    assert observed_limit(caps, "2048\n2048\n75000 100000") is None
    assert observed_limit(caps, "2048\n0\nmax 100000") is None
    assert observed_limit(ConfiguredLimit(), "max\nmax\nmax 100000") == Limit(0, 0)


def test_a_host_without_swap_control_cannot_report_enforced() -> None:
    host = ContainerHost(RecordingDocker().as_client(), "sizing-test")
    info = {"NCPU": 4, "MemTotal": 4096 * MIB, "MemoryLimit": True, "SwapLimit": False}
    with patch.object(host, "system_information", return_value=info):
        assert host.observed_sizing(["web"]) == {"web": None}


def test_uncapped_usage_includes_cpu_and_memory_headroom() -> None:
    sample = UsageSample.model_validate(
        {
            "cpu_stats": {"cpu_usage": {"total_usage": 800}, "system_cpu_usage": 4000},
            "precpu_stats": {"cpu_usage": {"total_usage": 700}, "system_cpu_usage": 2000},
            "memory_stats": {"usage": 512 * MIB},
        }
    ).with_headroom(4)
    assert sample.cpu_millis > 200 and sample.memory > 512 * MIB


def test_same_shortage_refuses_a_redeploy_and_warns_on_first_deploy() -> None:
    docker = RecordingDocker()
    host = ContainerHost(docker.as_client(), "sizing-test")
    demand = Limit(1000, 1024 * MIB)
    notes: list[str] = []
    witness = Witness(tell=lambda line, _error: notes.append(line))
    with patch.object(host, "deployment_capacity", return_value=(demand, [(demand, True)])):
        with pytest.raises(ContainerHostRefused, match="0 CPU and 0 MiB left"):
            host.deployment_room(demand, witness, first=False)
        host.deployment_room(demand, witness, first=True)
    assert any("first deployment" in note for note in notes)
    assert any("observed use" in note for note in notes)
    assert any("one-shot updates" in note for note in notes)


def test_a_web_replacement_only_needs_its_own_memory_after_other_reservations() -> None:
    host = ContainerHost(RecordingDocker().as_client(), "sizing-test")
    with patch.object(host, "deployment_capacity", return_value=(Limit(500, 4096 * MIB), [(Limit(500, 1024 * MIB), False)])):
        host.deployment_room(Limit(1000, 3072 * MIB), Witness(), first=False, replacing="old")
        with pytest.raises(ContainerHostRefused, match="3072 MiB"):
            host.deployment_room(Limit(1000, 4096 * MIB), Witness(), first=False, replacing="old")
