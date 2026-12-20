from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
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


@pytest.mark.parametrize("late_publication", [True, False])
def test_server_waits_for_control_and_can_switch_after_a_missed_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_publication: bool
) -> None:
    server = tmp_path / "server"
    active, replacement = (host_access.generation(server, name) for name in sorted([uuid4().hex, uuid4().hex]))
    for item in (active, replacement):
        item.mkdir(parents=True)
        (item / "cert.pem").touch()
        (item / "issuer.pem").write_bytes(item.name.encode())
        (item / "cert.pem.key").touch()
    monkeypatch.setattr(host_access, "SERVER_TLS", server)
    monkeypatch.setattr(host_access, "TRUST_INBOX", tmp_path)
    host_access.generation_link(server, active)
    now = host_access.current_time()
    end = now + timedelta(days=2 if late_publication else 10)
    monkeypatch.setattr(host_access, "expires", Mock(return_value=end))
    monkeypatch.setattr(host_access, "current_time", lambda: end - timedelta(days=2))
    published = tmp_path / host_access.SERVER_CA
    published.write_bytes(host_access.client_bundle([active, replacement]))
    control = tmp_path / "control"
    control.mkdir()
    trusted = control / host_access.SERVER_CA
    trusted.write_bytes(host_access.client_bundle([active]))
    monkeypatch.setattr(host_access, "handoff", Mock(return_value=published.read_bytes()))
    monkeypatch.setattr(host_access, "validate_bundle", Mock(return_value={b"a": b"a", b"b": b"b"}))

    def confirm(_address: str, _using: Path, file: str, value: bytes) -> None:
        assert trusted.read_bytes() == published.read_bytes()
        (tmp_path / file).write_bytes(value)

    monkeypatch.setattr(host_access, "stage_file", confirm)
    assert not host_access.publish_server_issuers()
    assert (server / "current").resolve() == active
    host_access.refresh_server_ca("host", control)
    (tmp_path / host_access.SERVER_CONFIRMATION).write_bytes(b"previous rollover")
    assert not host_access.publish_server_issuers()
    host_access.refresh_server_ca("host", control)
    assert host_access.publish_server_issuers() == [active]
    assert (server / "current").resolve() == replacement
