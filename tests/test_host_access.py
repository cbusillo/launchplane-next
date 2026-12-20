from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest

from deploy.odoo import host_access


@pytest.mark.parametrize("current_first", [True, False])
def test_concurrent_revocations_deny_both_generations_after_interrupted_rollover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_first: bool
) -> None:
    root = tmp_path / "tls/hosts/host"
    active, spare = (host_access.generation(root, uuid4().hex) for _ in range(2))
    for item in (active, spare):
        item.mkdir(parents=True)
        (item / "cert.pem").touch()
    host_access.generation_link(root, active)
    (root / "address").write_text("host")
    monkeypatch.setattr(host_access, "CONTROL", tmp_path)
    monkeypatch.setattr(host_access.os, "geteuid", lambda: 0)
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


def test_current_cutoff_retry_does_not_need_an_erased_key_after_confirmed_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tls/hosts/host"
    active, old = (host_access.generation(root, uuid4().hex) for _ in range(2))
    for item in (active, old):
        item.mkdir(parents=True)
        (item / "cert.pem").touch()
    host_access.generation_link(root, active)
    (root / "address").write_text("host")
    monkeypatch.setattr(host_access, "CONTROL", tmp_path)
    monkeypatch.setattr(host_access.os, "geteuid", lambda: 0)
    delivered = Mock()
    monkeypatch.setattr(host_access, "deliver_revocation", delivered)
    host_access.revoke("host", old.name)
    delivered.assert_called_once_with("host", active, old)
    host_access.mark(old, "retired")
    host_access.mark(active, "revoked")
    monkeypatch.setattr(host_access, "denies_client", Mock(return_value=True))
    delivered.reset_mock()
    host_access.revoke("host", active.name)
    delivered.assert_called_once_with("host", active, active)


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
