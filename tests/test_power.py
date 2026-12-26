from unittest.mock import Mock

import pytest

from launchplane.power import WebPower, read_power
from launchplane.sizing import MIB, ODOO_BASE_MIB, Limit

LIMITED = WebPower(workers=1, memory_mib=2048, used_mib=2048, cpu_millis=4000, cpu_count=8, room_mib=32768)
UNLIMITED = LIMITED.model_copy(update={"memory_mib": 0, "used_mib": 700, "cpu_millis": 0})


@pytest.mark.parametrize("power", [LIMITED, UNLIMITED])
def test_a_suggestion_adds_pages_without_shrinking_the_memory_each_page_had(power: WebPower) -> None:
    size = power.suggested
    assert size
    assert size.workers > power.workers
    assert size.memory_mib > power.memory_mib
    assert (size.memory_mib - ODOO_BASE_MIB) // (size.workers + 1) >= power.share_mib


def test_a_suggestion_never_exceeds_the_room_or_removes_chosen_workers() -> None:
    size = LIMITED.model_copy(update={"room_mib": 3000, "workers": 6, "cpu_millis": 1000}).suggested
    assert size
    assert LIMITED.memory_mib < size.memory_mib <= 3000
    assert size.workers == 6


@pytest.mark.parametrize("room", [0, 1500, 2048, 2500])
def test_a_server_without_real_room_offers_nothing(room: int) -> None:
    assert LIMITED.model_copy(update={"room_mib": room}).suggested is None


def test_an_unlimited_site_is_not_offered_a_limit_that_adds_no_pages() -> None:
    assert UNLIMITED.model_copy(update={"room_mib": 2048}).suggested is None


def test_the_reading_uses_the_serving_command_and_leaves_its_own_use_in_the_room() -> None:
    web = Mock()
    web.attrs = {
        "Id": "web",
        "Config": {"Cmd": ["odoo", "--workers=2", "--workers=3"]},
        "HostConfig": {"Memory": 2048 * MIB, "NanoCpus": 2 * 10**9},
    }
    host = Mock()
    host.client.containers.get.return_value = web
    host.system_information.return_value = {"NCPU": 4, "MemTotal": 16384 * MIB, "MemoryLimit": True, "SwapLimit": True}
    host.room_left.return_value = Limit(1000, 6000 * MIB)
    power = read_power(host, "web")
    host.room_left.assert_called_once_with("web")
    assert (power.workers, power.memory_mib, power.room_mib) == (3, 2048, 6000)
