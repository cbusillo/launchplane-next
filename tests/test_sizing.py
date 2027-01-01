from datetime import UTC, datetime
from unittest.mock import Mock, patch

import pytest
from docker.errors import NotFound
from pydantic import ValidationError
from requests.exceptions import JSONDecodeError, ReadTimeout

from launchplane.container_host import ContainerHost, PreviewRoom
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.docker_sizing import ConfiguredLimit, UsageSample, observed_limit
from launchplane.instance import LaneBuild
from launchplane.product import Product
from launchplane.sizing import DATABASE_OPEN_FILES, MIB, ODOO_BASE_MIB, POSTGRES, Limit, OdooSize, Size
from launchplane.steps import Outcome
from launchplane.storage import Storage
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


@pytest.mark.parametrize("limit", [None, Limit(1000, 2048 * MIB)])
def test_a_database_with_or_without_a_size_has_room_for_its_open_files(limit: Limit | None) -> None:
    docker = RecordingDocker()
    with patch.object(docker.containers, "create", wraps=docker.containers.create) as made:
        ContainerHost(docker.as_client(), "sizing-test").create_database(
            "shop", "testing", "data", "net", "volume", "postgres", limit=limit
        )
    (_, command), options = made.call_args
    [files] = options["ulimits"]
    assert (files.name, files.soft, files.hard) == ("nofile", DATABASE_OPEN_FILES, DATABASE_OPEN_FILES)
    assert command[: len(POSTGRES)] == list(POSTGRES)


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


def server_with(*containers: tuple[str, str, bool, int]) -> ContainerHost:
    found: list[Mock] = []
    for number, (lane, part, running, mib) in enumerate(containers):
        product, name = lane.split("/")
        labels = {"launchplane.product": product, "launchplane.lane": name, "launchplane.part": part}
        state = {"StartedAt": f"2026-12-28T10:00:0{number}.123456789Z"}
        caps = {"Memory": mib * MIB, "NanoCpus": 10**8}
        found.append(Mock(id=str(number), labels=labels, running=running, attrs={"State": state, "HostConfig": caps}))
    client = Mock()
    client.api.info.return_value = {"NCPU": 4, "MemTotal": 10240 * MIB, "MemoryLimit": True}

    def listed(*, all: bool = False, **_options: object) -> list[Mock]:
        return [each for each in found if all or each.running]

    client.containers.list.side_effect = listed
    return ContainerHost(client, "sizing-test")


def test_a_preview_leaves_every_other_site_room_for_its_next_version() -> None:
    testing = (("shop/testing", "web", True, 1000), ("shop/testing", "database", True, 500), ("shop/testing", "web", False, 900))
    host = server_with(*testing, ("shop/preview-1", "web", True, 700))
    room = host.room_for_previews()
    after_reserve = 10240 - 512 - 10240 * 15 // 100
    assert room.free == (after_reserve - 1500 - 700 - 1500) * MIB
    assert room.sites == {("shop", "testing"): 1500 * MIB}
    assert room.awake == {("shop", "preview-1"): (700 * MIB, datetime(2026, 12, 28, 10, 0, 3, 123456, tzinfo=UTC))}


NOTHING = JSONDecodeError("Expecting value", "", 0)
GONE = NotFound("No such container")


def room_beside(answer: Exception, *, found: str | Exception) -> PreviewRoom:
    host = server_with(("shop/testing", "web", True, 1000))
    asked = Mock(attrs={"HostConfig": {}}, labels={}, status="running")
    asked.stats.side_effect = answer

    def reload() -> None:
        if isinstance(found, Exception):
            raise found
        asked.status = found

    asked.reload.side_effect = reload
    with patch.object(host.client.containers, "list", return_value=[*host.client.containers.list(), asked]):
        return host.room_for_previews()


@pytest.mark.parametrize("found", [GONE, "removing", "exited", "dead"])
@pytest.mark.parametrize("answer", [NOTHING, GONE])
def test_a_container_that_ends_while_the_room_is_read_uses_none(answer: Exception, found: str | Exception) -> None:
    assert room_beside(answer, found=found) == server_with(("shop/testing", "web", True, 1000)).room_for_previews()


@pytest.mark.parametrize(
    ("answer", "found"),
    [
        (NOTHING, "running"),
        (JSONDecodeError("Expecting value", '{"cpu_stats": ', 14), GONE),
        (NOTHING, "restarting"),
        (NOTHING, ReadTimeout("no reply")),
        (ReadTimeout("no reply"), GONE),
    ],
)
def test_the_room_is_never_guessed_for_a_container_that_may_still_run(answer: Exception, found: str | Exception) -> None:
    with pytest.raises(ContainerHostError, match="Reading deployment capacity"):
        room_beside(answer, found=found)


def test_the_room_is_unknown_while_a_site_stands_still_even_if_its_database_runs() -> None:
    host = server_with(("shop/testing", "web", False, 1000), ("shop/testing", "database", True, 500))
    with pytest.raises(ContainerHostError, match="stopped"):
        host.room_for_previews()
    assert server_with(("shop/preview-1", "web", False, 1000)).room_for_previews().awake == {}


@pytest.mark.parametrize(("free", "full"), [(14, True), (15, False)])
def test_a_disk_is_nearly_full_when_less_is_free_than_deployments_keep(free: int, full: bool) -> None:
    storage = Storage.for_location("/srv/launchplane/data", lambda *_: f"{free} 100")
    assert storage.is_nearly_full() is full
