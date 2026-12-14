import json
from unittest.mock import Mock

import pytest

from tests.journey_host import TAG, TEMPLATE_TAG, BedHost


def test_preflight_allows_an_unrelated_guest_but_refuses_an_occupied_spare() -> None:
    host = Mock(spec=BedHost, node="bed", cc=300, scratch=301, guest=305, template=290, pbs=200, pool="beds")
    host.settings = {"pbs_name": "backup"}
    host.storage, host.datastore, host.namespace = "store", "backups", "fixtures"
    store = {"type": "pbs", "datastore": host.datastore, "namespace": host.namespace}

    def remote(command: str, *_words: str) -> str:
        return {"hostname": host.node, "pvesh": json.dumps(store)}[command]

    host.remote.side_effect = remote
    running = {"node": host.node, "status": "running"}
    guests = [
        dict(running, vmid=host.cc, pool=host.pool, tags=TAG),
        dict(running, vmid=host.scratch, pool=host.pool, tags=TAG),
        dict(running, vmid=host.pbs, name=host.settings["pbs_name"]),
        {"node": host.node, "vmid": host.template, "template": True, "tags": TEMPLATE_TAG, "status": "stopped"},
        dict(running, vmid=450),
    ]
    host.inventory.return_value = guests
    host.archives.return_value = host.active_tasks.return_value = []
    host.receipt = Mock()

    BedHost.preflight(host)
    host.confirm_wrappers.assert_called_once()
    guests.append(dict(running, vmid=host.guest))
    with pytest.raises(RuntimeError):
        BedHost.preflight(host)
