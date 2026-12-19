import fcntl
from pathlib import Path
from typing import TextIO
from unittest.mock import Mock
from uuid import uuid4

import pytest

from deploy.odoo import host_access


def test_revocation_waits_for_renewal_before_marking_a_generation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "tls/hosts/host"
    credential = host_access.generation(root, uuid4().hex)
    credential.mkdir(parents=True)
    (root / "address").write_text("host")
    monkeypatch.setattr(host_access, "CONTROL", tmp_path)
    monkeypatch.setattr(host_access.os, "geteuid", lambda: 0)
    delivered = Mock()
    monkeypatch.setattr(host_access, "deliver_revocation", delivered)
    acquire = fcntl.flock

    def without_waiting(file: TextIO, mode: int) -> None:
        acquire(file, mode | fcntl.LOCK_NB)

    def during_renewal(_address: str, _root: Path) -> None:
        monkeypatch.setattr(fcntl, "flock", without_waiting)
        with pytest.raises(BlockingIOError):
            host_access.revoke("host", credential.name)
        assert not (credential / "revoked").exists()
        raise host_access.RenewalFailed("Renewal interrupted")

    attempt = Mock(side_effect=during_renewal)
    monkeypatch.setattr(host_access, "activate_attachment", attempt)
    host_access.renew_host("host", "host")
    attempt.assert_called_once()
    delivered.assert_not_called()
    host_access.revoke("host", credential.name)
    assert (credential / "revoked").exists()
    delivered.assert_called_once()
