import socket
from dataclasses import replace
from uuid import UUID

import pytest

from tests import backup_fixture
from tests.backup_fixture import Bed


def resolve(_host: str) -> str:
    return "192.0.2.1"


def bed(number: int) -> Bed:
    return Bed(
        f"http://lp-tb{number}.shiny:8701",
        f"lp-control-tb{number}",
        f"lp-scratch-tb{number}",
        f"lp-tb{number}-host.shiny",
        str(UUID(int=300)),
    )


@pytest.mark.parametrize(
    "setting,value",
    [
        ("url", "https://production.shiny"),
        ("control", "production-control"),
        ("scratch", "production-scratch"),
        ("address", "production-scratch.shiny"),
        ("label", ""),
    ],
)
def test_bed_refuses_unallocated_hosts(setting: str, value: str) -> None:
    with pytest.raises(ValueError):
        replace(bed(300), **{setting: value}).verify()


@pytest.mark.parametrize("helper", ["lp-control-tb300", "lp-scratch-tb300"])
def test_reallocated_bed_refuses_a_stale_row(helper: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def observe(shell: list[str], command: str) -> str:
        if backup_fixture.ALLOCATION in command:
            return str(UUID(int=1)) if shell == [helper] else bed(300).label
        role = "-host" if "scratch" in shell[0] else ""
        return f"lp-tb300{role}\n192.0.2.1"

    monkeypatch.setattr(backup_fixture, "on_bed", observe)
    monkeypatch.setattr(backup_fixture.socket, "gethostbyname", resolve)
    with pytest.raises(ValueError, match="different allocation label"):
        bed(300).verify()


@pytest.mark.parametrize("scratch_dns", ["192.0.2.2", "192.0.2.1", None])
def test_bed_returns_only_dns_addresses_that_match_the_guests(scratch_dns: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    assigned = bed(300)

    def observe(shell: list[str], command: str) -> str:
        if backup_fixture.ALLOCATION in command:
            return assigned.label
        if shell == [assigned.control]:
            return "lp-tb300\n192.0.2.1"
        return "lp-tb300-host\n192.0.2.2"

    def resolve_host(name: str) -> str:
        if name != assigned.address:
            return "192.0.2.1"
        if scratch_dns is None:
            raise socket.gaierror(socket.EAI_NONAME, "name not found")
        return scratch_dns

    monkeypatch.setattr(backup_fixture, "on_bed", observe)
    monkeypatch.setattr(backup_fixture.socket, "gethostbyname", resolve_host)
    if scratch_dns == "192.0.2.2":
        assert assigned.verify() == {"lp-tb300.shiny": "192.0.2.1", assigned.address: scratch_dns}
        return

    with pytest.raises(ValueError, match=assigned.address if scratch_dns is None else "did not prove bed"):
        assigned.verify()
