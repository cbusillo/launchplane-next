import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientResponse, ClientSession

from launchplane import act
from launchplane.instance import ProxySeen, WrittenRoute
from launchplane.judge import Standing
from launchplane.proxy import INSTANCE_HEADER, public_page_failure
from launchplane.record import Stands
from tests import test_updating as updating
from tests.pretend_host import GENERATION, WEB_ADDRESS, PretendProxy
from tests.pretend_record import PretendRecord
from tests.test_worker import CALLER, MOVE_B, kept_of, serving_a

if TYPE_CHECKING:
    from launchplane.instance import PageFailure


def response(container: str | None) -> MagicMock:
    reply = MagicMock(spec=ClientResponse)
    reply.status = 200
    reply.headers = {INSTANCE_HEADER: container} if container else {}
    reply.content.readexactly = AsyncMock(return_value=b"Product homepage")
    request = MagicMock()
    request.__aenter__.return_value = reply
    return request


def serve_without_header(proxy: PretendProxy, old: str) -> None:
    read = proxy.read

    def read_route() -> ProxySeen:
        seen = read()
        route = seen.written[WEB_ADDRESS]
        if isinstance(route, WrittenRoute) and route.container == old:
            return replace(seen, written={WEB_ADDRESS: replace(route, identified=False)})
        return seen

    proxy.read = read_route

    def visit(web_address: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        assert port == 80
        with patch.object(ClientSession, "get", return_value=response(None if container == old else container)):
            return asyncio.run(public_page_failure(web_address, container, AsyncMock(return_value="Product homepage"), health_path))

    proxy.why_web_address_fails = visit


def test_a_headerless_port_80_lane_answers_until_its_next_move_identifies_the_build() -> None:
    record = PretendRecord()
    worker, lanes, proxy = serving_a(record)
    serve_without_header(proxy, "a")
    [address] = lanes.read_status().web_addresses
    assert address.answers and address.sends_to_container == "a"
    assert address.standing is Standing.UNREAD and address.error and "header" in address.error
    request = record.write(MOVE_B.model_copy(update={"build": "site:a"}), CALLER, None)
    assert worker.work_next()
    kept = kept_of(record, request.id)
    [after] = lanes.read_status().web_addresses
    assert kept.stands is Stands.DONE and after.answers and after.standing is Standing.GOOD
    assert after.sends_to_container != "a"


def test_a_timeout_after_the_switch_reads_the_loaded_route_again_before_finishing() -> None:
    record = PretendRecord()
    worker, _, proxy = serving_a(record)
    observations: list[int] = []
    reads = 0
    read = proxy.read

    def count_read() -> ProxySeen:
        nonlocal reads
        reads += 1
        return read()

    proxy.read = count_read

    def visit(web_address: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        if container == "a":
            return None
        assert port == 80
        observations.append(reads)
        outcome = TimeoutError() if len(observations) == 1 else response(container)
        with patch.object(ClientSession, "get", side_effect=[outcome]):
            return asyncio.run(public_page_failure(web_address, container, AsyncMock(return_value="Product homepage"), health_path))

    proxy.why_web_address_fails = visit
    request = record.write(MOVE_B, CALLER, None)
    assert worker.work_next()
    kept = kept_of(record, request.id)
    assert kept.stands is Stands.DONE and kept.answer and kept.answer["outcome"] == "switched"
    assert kept.answer["container_receiving_visitors"] == proxy.written[WEB_ADDRESS]
    assert observations[0] < observations[1]
    assert "a" not in proxy.host.instances


def test_an_odoo_update_can_copy_the_serving_data_set_behind_a_headerless_route() -> None:
    lanes, proxy, old = updating.serving()
    serve_without_header(proxy, old)
    moved = lanes.move(updating.BUILD_B, GENERATION, 1, updating.first())
    assert moved.container_receiving_visitors == proxy.loaded_to(WEB_ADDRESS) != old
    assert updating.copy_on(proxy).data_set == moved.data_set


@pytest.mark.parametrize("switched", [True, False], ids=["committed switch", "same build"])
def test_an_unreadable_comparison_keeps_the_request_working_until_the_page_can_be_compared(
    switched: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(act, "MOST_STEPS", 10)
    record = PretendRecord()
    worker, lanes, proxy = serving_a(record)
    original = proxy.why_web_address_fails

    def visit(web_address: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        if switched and container == "a":
            return original(web_address, container, port, health_path)
        with patch.object(ClientSession, "get", return_value=response(container)):
            return asyncio.run(public_page_failure(web_address, container, AsyncMock(return_value=None), health_path))

    proxy.why_web_address_fails = visit
    request = record.write(MOVE_B if switched else MOVE_B.model_copy(update={"build": "site:a"}), CALLER, None)
    assert worker.work_next()
    kept = kept_of(record, request.id)
    [address] = lanes.read_status().web_addresses
    assert address.answers and address.standing is Standing.UNREAD
    assert kept.stands is Stands.WORKING and kept.answer is None and "a" in proxy.host.instances
    assert kept.error and address.error and address.error in kept.error
    proxy.why_web_address_fails = original
    assert worker.work_next()
    assert kept_of(record, request.id).stands is Stands.DONE
