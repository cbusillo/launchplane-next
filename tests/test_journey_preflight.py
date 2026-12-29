import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from tests import journey_host
from tests.bed_host import Pair
from tests.journey_host import TAG, TEMPLATE_TAG, BedHost


def test_preflight_allows_an_unrelated_guest_but_refuses_an_occupied_spare(monkeypatch: pytest.MonkeyPatch) -> None:
    host = object.__new__(BedHost)
    host.node, host.pool = "bed", "beds"
    host.cc, host.scratch, host.guest = 300, 301, 305
    host.attachment = "fixture-attachment"
    host.template, host.pbs = 290, 200
    host.settings = {"pbs_name": "backup"}
    host.storage, host.datastore, host.namespace = "store", "backups", "fixtures"
    host.receipt = Mock()
    store = {"type": "pbs", "datastore": host.datastore, "namespace": host.namespace}

    def remote(command: str, *_words: str) -> str:
        return {"hostname": host.node, "pvesh": json.dumps(store)}[command]

    running = {"node": host.node, "status": "running"}
    guests = [
        {**running, "vmid": host.cc, "pool": host.pool, "tags": TAG},
        {**running, "vmid": host.scratch, "pool": host.pool, "tags": TAG},
        {**running, "vmid": host.pbs, "name": host.settings["pbs_name"]},
        {"node": host.node, "vmid": host.template, "template": True, "tags": TEMPLATE_TAG, "status": "stopped"},
        {**running, "vmid": 450},
    ]
    inventory = Mock(return_value=guests)
    wrappers = Mock()
    control = Mock()
    monkeypatch.setattr(journey_host, "on_control", control)
    monkeypatch.setattr(host, "remote", remote)
    monkeypatch.setattr(host, "inventory", inventory)
    monkeypatch.setattr(host, "archives", Mock(return_value=[]))
    monkeypatch.setattr(host, "active_tasks", Mock(return_value=[]))
    monkeypatch.setattr(host, "confirm_wrappers", wrappers)

    host.preflight()
    wrappers.assert_called_once()
    control.reset_mock()
    inventory.return_value = [*guests, {**running, "vmid": host.guest}]
    with pytest.raises(RuntimeError):
        host.preflight()
    control.assert_not_called()


@pytest.mark.parametrize("path", ["/", "/vms/104"])
def test_backup_executor_refuses_a_grant_outside_the_pool(path: str) -> None:
    host = object.__new__(BedHost)
    host.pool = "test-pool"
    host.require_booking = Mock()
    principal = f"{host.executor_account()}!executor"
    host.remote = Mock(
        return_value=json.dumps([{"ugid": principal, "path": f"/pool/{host.pool}"}, {"ugid": principal, "path": path}])
    )
    with pytest.raises(RuntimeError, match="only existing grant"):
        host.verify_executor_scope()
    host.remote.assert_called_once_with("pveum", "acl", "list", "--output-format", "json")


def test_booking_retires_the_executor_when_the_scope_probe_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    host = object.__new__(BedHost)
    host.ssh, host.host, host.pool, host.attachment = "ssh", "bed-operator", "test-pool", "test-guest"
    host.cc, host.scratch = 300, 301
    host.executor_active = False
    host.receipt = Mock()
    host.preflight = Mock()
    host.verify_executor_scope = Mock(return_value=(104, 117))
    host.verify_executor_access = Mock(side_effect=RuntimeError("scope probe refused"))
    now = 200
    expires = now + journey_host.EXECUTOR_BACKSTOP_SECONDS
    host.remote = Mock(
        side_effect=[
            '{"value":"fixture-secret"}',
            json.dumps([{"tokenid": "executor", "expire": expires}]),
            "{}",
            '[{"tokenid":"executor","expire":1}]',
        ]
    )
    control = Mock()
    monkeypatch.setattr(journey_host, "on_control", control)
    monkeypatch.setattr(journey_host, "odoo_exec", Mock(return_value="1000"))
    monkeypatch.setattr(journey_host, "book_beds", Mock(return_value=nullcontext(Mock(poll=Mock(return_value=None)))))
    monkeypatch.setattr(journey_host, "time", lambda: float(now))

    with pytest.raises(RuntimeError, match="scope probe refused"), host.booking():
        host.activate_executor()

    rotated, _, revoked, readback = host.remote.call_args_list
    assert "--regenerate" in rotated.args
    assert rotated.args[8:10] == ("--expire", str(expires))
    assert revoked.args[6:8] == ("--expire", "1")
    assert readback.args[:3] == ("pveum", "user", "token")
    installed = next(call for call in control.call_args_list if call.kwargs.get("given"))
    assert "fixture-secret" not in installed.args[0]
    assert installed.kwargs["given"] == f"{host.executor_account()}!executor=fixture-secret\n"
    assert not host.executor_active
    assert host.lock is None
    host.receipt.record.assert_any_call("bed executor token retired", {"expired": True, "file_removed": True})


@pytest.mark.parametrize("negative_response", [403, 200])
def test_worker_checks_response_status_and_refuses_access_outside_the_pool(
    negative_response: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = object.__new__(BedHost)
    host.attachment, host.origin, host.node, host.guest = "test-guest", "https://test.example", "test", 399
    host.receipt = Mock()
    execute = Mock()
    monkeypatch.setattr(journey_host, "odoo_exec", execute)
    host.verify_executor_access((104, 117))
    assert execute.call_args.args == ("worker", "/venv/bin/python", "-")

    client = Mock(headers={})
    client.get.side_effect = [nullcontext(Mock(status_code=status)) for status in (200, negative_response, 403)]
    monkeypatch.setattr(requests, "Session", lambda: nullcontext(client))
    monkeypatch.setattr(Path, "read_text", Mock(return_value="fixture-secret"))
    source = execute.call_args.kwargs["given"]
    if negative_response != 403:
        with pytest.raises(SystemExit, match="Expected executor scope HTTP 403, received HTTP 200"):
            exec(source)  # noqa: S102
        return
    exec(source)  # noqa: S102
    assert client.get.call_count == 3
    assert all(not call.kwargs["allow_redirects"] for call in client.get.call_args_list)


def test_a_control_backup_token_excludes_its_own_scratch_guest() -> None:
    host = object.__new__(BedHost)
    host.node, host.pool, host.storage = "bed", "beds", "store"
    host.cc, host.scratch, host.guest = 300, 301, 300
    host.name = "lp-tb300"
    host.settings = {"executor_denied_guests": [104, 117]}
    rows = [
        {"vmid": 300, "node": host.node, "name": host.name, "tags": TAG},
        {"vmid": 301, "node": host.node, "name": "lp-tb300-host", "tags": TAG},
        {"vmid": 104, "node": host.node},
        {"vmid": 117, "node": host.node},
    ]
    host.inventory = Mock(return_value=rows)
    host.remote = Mock(return_value=json.dumps({"members": [{"vmid": 300}, {"storage": host.storage}]}))

    assert set(host.verify_executor_guests()) == {301, 104, 117}
    host.remote.return_value = json.dumps({"members": [{"vmid": 300}, {"vmid": 301}, {"storage": host.storage}]})
    with pytest.raises(RuntimeError):
        host.verify_executor_guests()


def test_a_booked_pair_on_the_backup_host_proves_its_ownership() -> None:
    pair = Pair(300)
    configs = [json.dumps(pair.identity(guest) | {"tags": TAG}) for guest in pair.guests]
    host = object.__new__(BedHost)
    host.node = "bed"
    host.remote = Mock(side_effect=configs)
    host.check_booked_pair(Mock(number=pair.control, label=pair.label))
    host.remote.side_effect = configs
    with pytest.raises(RuntimeError, match="ownership"):
        host.check_booked_pair(Mock(number=pair.control, label=Pair(300).label))


def test_control_backup_retires_the_binding_if_its_scope_probe_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    bed = Mock(number=300, control="control-wrapper")
    fixture = object.__new__(BedHost)
    fixture.cc = fixture.guest = 300
    fixture.name, fixture.origin, fixture.node, fixture.storage = "lp-tb300", "https://bed.example.invalid", "bed", "store"
    fixture.pool = "beds"
    fixture.lock = None
    fixture.receipt = Mock()
    fixture.remote = Mock()
    fixture.check_storage = Mock()
    fixture.check_booked_pair = Mock()
    fixture.pool_guests = Mock(return_value=set())
    fixture.archives = Mock(return_value=[])
    fixture.require_retired_executor = Mock()
    fixture.verify_executor_guests = Mock(return_value=(301, 104, 290))
    fixture.control_backup_owner = Mock(return_value="1000:1000")
    fixture.write_control_input = Mock()
    fixture.rotate_executor = Mock(return_value="fixture-token")
    rejected = RuntimeError()
    fixture.verify_control_backup_access = Mock(side_effect=rejected)
    fixture.expire_executor = Mock()
    fixture.remove_control_archives = Mock()
    fixture.remove_control_from_pool = Mock()
    fixture.remove_control_binding = Mock()
    checkout_booking = Mock(poll=Mock(return_value=None))
    lifecycle = Mock()
    prepare = Mock()
    control = Mock()
    lifecycle.attach_mock(bed.verify, "check_allocation")
    lifecycle.attach_mock(prepare, "prepare")
    lifecycle.attach_mock(fixture.write_control_input, "write_input")
    lifecycle.attach_mock(fixture.verify_control_backup_access, "probe")
    lifecycle.attach_mock(fixture.expire_executor, "expire")
    lifecycle.attach_mock(fixture.remove_control_archives, "remove_archives")
    lifecycle.attach_mock(fixture.remove_control_from_pool, "remove_from_pool")
    lifecycle.attach_mock(fixture.remove_control_binding, "remove_files")
    lifecycle.attach_mock(control, "control")
    monkeypatch.setattr(journey_host, "on_bed", control)

    with pytest.raises(RuntimeError) as failure, fixture.control_backup(bed, checkout_booking, "fixture-image", prepare=prepare):
        pass

    assert failure.value is rejected
    assert fixture.lock is None
    events = [call[0] for call in lifecycle.mock_calls]
    assert events.index("check_allocation") < events.index("prepare") < events.index("write_input")
    assert events.index("expire") < events.index("remove_archives")
    assert events.index("remove_archives") < events.index("remove_from_pool") < events.index("remove_files")
    ownership_change = max(index for index, event in enumerate(events) if event == "control")
    assert events.index("write_input") < ownership_change < events.index("probe")
    fixture.remove_control_archives.assert_called_once_with(bed)
    fixture.remove_control_from_pool.assert_called_once_with(bed)
