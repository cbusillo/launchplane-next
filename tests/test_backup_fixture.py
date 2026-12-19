from dataclasses import replace
from uuid import UUID

import pytest

from tests import backup_fixture
from tests.backup_fixture import Bed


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
        return f"lp-tb300{role}\n2: eth0 inet 192.0.2.1/24 scope global eth0"

    monkeypatch.setattr(backup_fixture, "on_bed", observe)

    def resolve(_server: str, _name: str) -> list[str]:
        return ["192.0.2.1"]

    monkeypatch.setattr(backup_fixture, "bed_dns_answers", resolve)
    with pytest.raises(ValueError, match="different allocation label"):
        bed(300).verify()


@pytest.mark.parametrize("scratch_dns", [["192.0.2.2"], ["192.0.2.1"], [], ["192.0.2.2", "192.0.2.3"]])
def test_bed_returns_only_dns_addresses_that_match_the_guests(scratch_dns: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    assigned = replace(bed(300), dns_server="192.0.2.53")

    def observe(shell: list[str], command: str) -> str:
        if backup_fixture.ALLOCATION in command:
            return assigned.label
        host, address = ("lp-tb300", "192.0.2.1") if shell == [assigned.control] else ("lp-tb300-host", "192.0.2.2")
        return f"{host}\n2: eth0 inet {address}/24 scope global eth0"

    def resolve_host(server: str, name: str) -> list[str]:
        assert server == "192.0.2.53"
        return scratch_dns if name == assigned.address else ["192.0.2.1"]

    monkeypatch.setattr(backup_fixture, "on_bed", observe)
    monkeypatch.setattr(backup_fixture, "bed_dns_answers", resolve_host)
    if scratch_dns == ["192.0.2.2"]:
        assert assigned.verify() == {"lp-tb300.shiny": "192.0.2.1", assigned.address: "192.0.2.2"}
        return

    with pytest.raises(ValueError, match="DNS and guest IPv4 agreement"):
        assigned.verify()
