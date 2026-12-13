import json
import socket
from pathlib import Path

import pytest

from tests import journey_host
from tests.journey_api import Receipt
from tests.journey_host import BedHost


def test_guest_dns_waits_for_the_matching_reverse_record_before_looking_up_the_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    address = "lp-tb304-fixture-host.shiny"
    guest_ip = "192.0.2.5"
    old_ip = "192.0.2.6"
    address_reads = iter(["[{}]"])
    lease_read = iter([None, "old-guest.shiny"])
    reverse_answers: list[str | None] = []
    forward_reads = iter([old_ip, guest_ip])
    forward_answers: list[str] = []

    def guest_addresses(_bed: BedHost, *_words: str) -> str:
        return next(address_reads, json.dumps([{"addr_info": [{"local": guest_ip}]}]))

    def reverse_lookup(value: str) -> tuple[str, list[str], list[str]]:
        assert value == guest_ip
        reverse_name = next(lease_read, address)
        reverse_answers.append(reverse_name)
        if reverse_name is None:
            raise socket.herror("The lease has no DNS record yet.")
        return reverse_name, [], [guest_ip]

    def forward_lookup(name: str) -> str:
        assert name == address
        assert reverse_answers and reverse_answers[-1] == address, "An early forward lookup caches a negative answer."
        answer = next(forward_reads)
        forward_answers.append(answer)
        return answer

    def advance(_seconds: float) -> None:
        return

    bed = BedHost.__new__(BedHost)
    bed.guest = 305
    bed.receipt = Receipt(tmp_path / "receipt.jsonl")
    monkeypatch.setattr(BedHost, "remote", guest_addresses)
    monkeypatch.setattr(socket, "gethostbyaddr", reverse_lookup)
    monkeypatch.setattr(socket, "gethostbyname", forward_lookup)
    monkeypatch.setattr(journey_host, "sleep", advance)

    bed.await_address(address)

    assert forward_answers == [old_ip, guest_ip]
