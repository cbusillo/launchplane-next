from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest

from deploy.odoo import host_access


@pytest.mark.parametrize("switch", [False, True])
def test_a_waiting_revocation_cannot_silently_cut_off_a_new_current_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: bool
) -> None:
    root = tmp_path / "tls/hosts/host"
    prior = host_access.generation(root, uuid4().hex)
    prior.mkdir(parents=True)
    host_access.generation_link(root, prior)
    credential = host_access.generation(root, uuid4().hex)
    credential.mkdir()
    (root / "address").write_text("host")
    monkeypatch.setattr(host_access, "CONTROL", tmp_path)
    monkeypatch.setattr(host_access.os, "geteuid", lambda: 0)
    delivered = Mock()
    monkeypatch.setattr(host_access, "deliver_revocation", delivered)
    waiting = Event()
    renewing = Event()

    def notice(_message: str) -> None:
        waiting.set()

    diagnostics = Mock()
    diagnostics.stderr.write.side_effect = notice
    monkeypatch.setattr(host_access, "sys", diagnostics)

    def during_renewal(_address: str, _root: Path) -> None:
        renewing.set()
        assert waiting.wait(5)
        assert not (credential / "revoked").exists()
        if switch:
            host_access.generation_link(root, credential)
        raise host_access.RenewalFailed("Renewal interrupted")

    monkeypatch.setattr(host_access, "activate_attachment", during_renewal)
    with ThreadPoolExecutor(max_workers=1) as worker:
        renewal = worker.submit(host_access.renew_host, "host", "host")
        assert renewing.wait(5)
        if switch:
            with pytest.raises(host_access.RenewalFailed):
                host_access.revoke("host", credential.name)
            delivered.assert_not_called()
            assert not (credential / "revoked").exists()
        host_access.revoke("host", credential.name)
        renewal.result()
    assert (credential / "revoked").exists()
    delivered.assert_called_once()
