from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest

from deploy.odoo import host_access


def client_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    root = tmp_path / "tls/hosts/host"
    active, spare = (host_access.generation(root, uuid4().hex) for _ in range(2))
    for item in (active, spare):
        item.mkdir(parents=True)
        (item / "cert.pem").touch()
    host_access.generation_link(root, active)
    (root / "address").write_text("host")
    monkeypatch.setattr(host_access, "CONTROL", tmp_path)
    monkeypatch.setattr(host_access.os, "geteuid", lambda: 0)
    return active, spare


@pytest.mark.parametrize("current_first", [True, False])
def test_concurrent_revocations_deny_both_generations_after_interrupted_rollover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_first: bool
) -> None:
    active, spare = client_pair(tmp_path, monkeypatch)
    first, second = (active, spare) if current_first else (spare, active)
    delivering = Event()
    attempted = Event()
    denied: set[Path] = set()

    def notice(_message: str) -> None:
        attempted.set()

    def refused(_address: str, credential: Path) -> bool:
        return credential.resolve() in denied

    def deliver(address: str, using: Path, credential: Path) -> None:
        if credential == first and not delivering.is_set():
            delivering.set()
            assert attempted.wait(5)
            assert not (second / "revoked").exists()
            assert not denied
        else:
            attempted.set()
        if not refused(address, credential):
            assert not refused(address, using)
            denied.add(credential)

    diagnostics = Mock()
    diagnostics.stderr.write.side_effect = notice
    monkeypatch.setattr(host_access, "sys", diagnostics)
    monkeypatch.setattr(host_access, "deliver_revocation", deliver)
    monkeypatch.setattr(host_access, "denies_client", refused)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(host_access.revoke, "host", first.name)
        assert delivering.wait(5)
        host_access.revoke("host", second.name)
        pending.result()
    assert denied == {active, spare}


def test_timer_retries_pending_denials_before_cutting_off_current(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    active, spare = (host_access.generation(tmp_path, uuid4().hex) for _ in range(2))
    for item in (active, spare):
        item.mkdir(parents=True)
        (item / "cert.pem").touch()
        host_access.mark(item, "revoked")
    host_access.generation_link(tmp_path, active)
    monkeypatch.setattr(host_access, "activate_attachment", Mock())
    monkeypatch.setattr(host_access, "denies_client", Mock(return_value=False))
    delivered = Mock()
    monkeypatch.setattr(host_access, "deliver_revocation", delivered)
    with pytest.raises(host_access.RenewalFailed, match="revoked"):
        host_access.renew_credentials("host", tmp_path)
    assert [call.args[2] for call in delivered.call_args_list] == [spare, active]


@pytest.mark.parametrize("cut_off", [False, True])
def test_current_cutoff_retry_never_requires_redelivery_of_a_confirmed_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut_off: bool
) -> None:
    active, old = client_pair(tmp_path, monkeypatch)
    delivered = Mock()
    monkeypatch.setattr(host_access, "deliver_revocation", delivered)
    host_access.revoke("host", old.name)
    delivered.assert_called_once_with("host", active, old)
    if cut_off:
        key = host_access.executor_key(old)
        key.parent.mkdir(parents=True)
        key.touch()
        monkeypatch.setattr(host_access, "proves_retired", Mock(return_value=True))
    else:
        host_access.mark(old, "retired")
    host_access.mark(active, "revoked")
    monkeypatch.setattr(host_access, "denies_client", Mock(return_value=cut_off))
    delivered.reset_mock()
    host_access.revoke("host", active.name)
    delivered.assert_called_once_with("host", active, active)


@pytest.mark.parametrize("expired_on_peer", [True, False])
def test_confirmed_denial_recognizes_an_expired_client_but_not_an_expired_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expired_on_peer: bool
) -> None:
    active, old = client_pair(tmp_path, monkeypatch)
    key = host_access.executor_key(old)
    key.parent.mkdir(parents=True)
    key.touch()
    received = Mock()
    monkeypatch.setattr(host_access, "handoff", received)
    error = b"tlsv1 alert certificate expired" if expired_on_peer else b"SSL certificate problem: certificate has expired"
    monkeypatch.setattr(host_access, "ping", Mock(return_value=Mock(returncode=56, stderr=error)))
    assert host_access.revocation_enforced("host", active, old, current=False) is expired_on_peer
    received.assert_called_once()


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


@pytest.mark.parametrize("elapsed", [timedelta(), timedelta(days=8)])
def test_server_waits_for_control_and_can_switch_after_a_missed_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, elapsed: timedelta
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
    monkeypatch.setattr(host_access, "current_time", lambda: now + elapsed)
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


@pytest.mark.parametrize(("pools", "warned"), [(b"null\n", True), (b'[{"Base":"172.16.0.0/16","Size":24}]\n', False)])
def test_preparing_a_server_names_a_missing_address_pool(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], pools: bytes, warned: bool
) -> None:
    monkeypatch.setattr(host_access, "run", Mock(return_value=Mock(stdout=pools)))
    host_access.warn_of_small_pool("shop-server")
    assert capsys.readouterr().err.startswith("shop-server has only") is warned
