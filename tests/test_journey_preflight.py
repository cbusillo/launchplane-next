import json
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
