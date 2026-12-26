from unittest.mock import Mock, patch

import pytest

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.power import WebPower, read_power
from launchplane.restart import Restart
from launchplane.sizing import MIB, ODOO_BASE_MIB, Limit, OdooSize
from launchplane.telling import Witness

LIMITED = WebPower(workers=1, memory_mib=2048, used_mib=2048, cpu_millis=4000, cpu_count=8, room_mib=32768)
UNLIMITED = LIMITED.model_copy(update={"memory_mib": 0, "used_mib": 700, "cpu_millis": 0})
UNEVEN = LIMITED.model_copy(update={"workers": 8, "memory_mib": 4096, "cpu_millis": 16000, "room_mib": 7168})
TINY = LIMITED.model_copy(update={"memory_mib": ODOO_BASE_MIB + 1})


@pytest.mark.parametrize("power", [LIMITED, UNEVEN, TINY])
def test_a_suggestion_adds_memory_without_shrinking_what_each_page_had(power: WebPower) -> None:
    size = power.suggested
    assert size
    before = OdooSize.within(Limit(0, power.memory_mib * MIB), None, power.workers).hard
    after = OdooSize.within(Limit(0, size.memory_mib * MIB), None, size.workers).hard
    assert size.memory_mib > power.memory_mib
    assert after >= before


def test_a_suggestion_uses_spare_processors_for_more_pages_and_keeps_chosen_workers() -> None:
    size = LIMITED.suggested
    assert size
    assert size.workers > LIMITED.workers
    kept = LIMITED.model_copy(update={"workers": 6, "cpu_millis": 1000}).suggested
    assert kept
    assert kept.workers == 6


@pytest.mark.parametrize("room", [0, 1500, 2048])
def test_a_server_without_room_is_full_and_offers_nothing(room: int) -> None:
    power = LIMITED.model_copy(update={"room_mib": room})
    assert power.is_full
    assert power.suggested is None


def test_an_unlimited_site_is_not_told_its_roomy_server_is_full() -> None:
    power = UNLIMITED.model_copy(update={"cpu_count": 1})
    assert power.suggested is None
    assert not power.is_full
    assert UNLIMITED.suggested


def test_the_largest_suggestion_is_one_a_restart_accepts() -> None:
    size = LIMITED.model_copy(update={"memory_mib": 600 * 1024, "room_mib": 1300 * 1024}).suggested
    assert size
    assert Restart(workers=size.workers, memory_mib=size.memory_mib)


def serving_host(room: Limit, used: Limit) -> ContainerHost:
    client = Mock()
    client.containers.get.return_value.attrs = {"Id": "web", "Config": {"Cmd": ["odoo", "--workers=2", "--workers=3"]}}
    client.containers.get.return_value.stats.return_value = {}
    host = ContainerHost(client, "fixture", storage_root="")
    capacity = {"NCPU": 8, "MemTotal": 16384 * MIB, "MemoryLimit": True, "SwapLimit": True}
    patch.object(host, "system_information", return_value=capacity).start()
    patch.object(host, "deployment_capacity", return_value=(room, [(used, False)])).start()
    return host


def test_the_offered_size_passes_the_check_made_before_the_restart() -> None:
    host = serving_host(Limit(8000, 8192 * MIB), Limit(1000, 3000 * MIB))
    with patch.object(host, "observed_sizing", return_value={"web": Limit(4000, 4096 * MIB)}):
        power = read_power(host, "web")
    size = power.suggested
    assert power.workers == 3
    assert size
    host.deployment_room(size.parts(database=False)[0], Witness(), first=False, replacing="web")
    with pytest.raises(ContainerHostRefused):
        host.deployment_room(Limit(0, (power.room_mib + 1) * MIB), Witness(), first=False, replacing="web")


def test_a_limit_the_server_does_not_enforce_is_not_presented_as_real() -> None:
    host = serving_host(Limit(8000, 8192 * MIB), Limit(0, 0))
    with patch.object(host, "observed_sizing", return_value={"web": None}), pytest.raises(ContainerHostError):
        read_power(host, "web")
