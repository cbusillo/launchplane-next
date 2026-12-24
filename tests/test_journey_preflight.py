import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from tests import journey_host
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
    host.remote = Mock(side_effect=['{"value":"fixture-secret"}', "{}", '[{"tokenid":"executor","expire":1}]'])
    control = Mock()
    monkeypatch.setattr(journey_host, "on_control", control)
    monkeypatch.setattr(journey_host, "odoo_exec", Mock(return_value="1000"))
    monkeypatch.setattr(journey_host, "book_beds", Mock(return_value=nullcontext(Mock(poll=Mock(return_value=None)))))

    with pytest.raises(RuntimeError, match="scope probe refused"), host.booking():
        host.activate_executor()

    rotated, revoked, readback = host.remote.call_args_list
    assert "--regenerate" in rotated.args
    assert revoked.args[6:8] == ("--expire", "1")
    assert readback.args[:3] == ("pveum", "user", "token")
    installed = next(call for call in control.call_args_list if call.kwargs.get("given"))
    assert "fixture-secret" not in installed.args[0]
    assert installed.kwargs["given"] == f"{host.executor_account()}!executor=fixture-secret\n"
    assert not host.executor_active
    assert host.lock is None
    host.receipt.record.assert_any_call("bed executor token retired", {"expired": True, "file_removed": True})
