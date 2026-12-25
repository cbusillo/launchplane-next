import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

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
    host.owns_guest = True
    principal = f"{host.executor_account()}!executor"
    host.remote = Mock(
        return_value=json.dumps([{"ugid": principal, "path": f"/pool/{host.pool}"}, {"ugid": principal, "path": path}])
    )
    with pytest.raises(RuntimeError, match="only existing grant"):
        host.verify_executor_scope()
    host.remote.assert_called_once_with("pveum", "acl", "list", "--output-format", "json")


def test_run_retires_the_executor_when_the_scope_probe_fails(monkeypatch: pytest.MonkeyPatch) -> None:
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
    monkeypatch.setattr(journey_host, "time", lambda: float(now))

    with pytest.raises(RuntimeError, match="scope probe refused"), host.fixture():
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
    host.receipt.record.assert_any_call("bed executor token retired", {"expired": True, "file_removed": True})


def test_late_cleanup_keeps_the_credential_another_run_activated(monkeypatch: pytest.MonkeyPatch) -> None:
    host = object.__new__(BedHost)
    host.pool, host.attachment = "test-pool", "test-guest"
    host.receipt = Mock()
    host.executor_active = True
    host.executor_expiry = int(journey_host.time()) + 100
    host.remote = Mock(return_value=json.dumps([{"tokenid": "executor", "expire": host.executor_expiry + 1}]))
    control = Mock()
    monkeypatch.setattr(journey_host, "on_control", control)
    host.revoke_executor()
    assert [call.args[3] for call in host.remote.call_args_list] == ["list"]
    control.assert_called_once()
    assert not host.executor_active


def test_temporary_guest_waits_for_room_on_the_host(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    host = object.__new__(BedHost)
    host.template, host.guest, host.name, host.pool = 291, 399, "test-guest", "test-pool"
    host.remote = Mock(side_effect=['{"busy": "short of memory"}', '{"cloned": true}'])
    pause = Mock()
    monkeypatch.setattr(journey_host, "sleep", pause)
    host.clone_guest()
    pause.assert_called_once()
    assert host.remote.call_count == 2
    assert "short of memory" in capsys.readouterr().err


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
