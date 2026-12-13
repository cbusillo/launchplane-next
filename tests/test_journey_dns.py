import json
import socket
from pathlib import Path

import pytest

from tests import journey_host
from tests.journey_api import Receipt
from tests.journey_host import BedHost


def test_guest_dns_waits_for_the_lease_before_looking_up_the_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    address = "lp-tb304-fixture-host.shiny"
    guest_ip = "192.0.2.5"
    old_ip = "192.0.2.6"
    lease_reads = 0
    forward_reads = iter([old_ip, guest_ip])

    def guest_addresses(_bed: BedHost, *_words: str) -> str:
        return json.dumps([{"addr_info": [{"local": guest_ip}]}])

    def reverse_lookup(value: str) -> tuple[str, list[str], list[str]]:
        nonlocal lease_reads
        assert value == guest_ip
        lease_reads += 1
        if lease_reads == 1:
            raise socket.herror("The lease has no DNS record yet.")
        return address, [], [guest_ip]

    def forward_lookup(name: str) -> str:
        assert name == address
        assert lease_reads >= 2, "An early forward lookup caches a negative answer."
        return next(forward_reads)

    def advance(_seconds: float) -> None:
        assert lease_reads

    bed = BedHost.__new__(BedHost)
    bed.guest = 305
    bed.receipt = Receipt(tmp_path / "receipt.jsonl")
    monkeypatch.setattr(BedHost, "remote", guest_addresses)
    monkeypatch.setattr(socket, "gethostbyaddr", reverse_lookup)
    monkeypatch.setattr(socket, "gethostbyname", forward_lookup)
    monkeypatch.setattr(journey_host, "sleep", advance)

    bed.await_address(address)

    assert lease_reads == 3
