import os
import subprocess
from pathlib import Path

import pytest

from tests import bed_dns


@pytest.mark.parametrize("answers", [[], ["192.0.2.44"], ["192.0.2.2", "192.0.2.44"]])
def test_wrapper_is_not_published_while_dns_disagrees_with_the_guest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: list[str]
) -> None:
    wrapper = tmp_path / "lp-control-tb300"

    def resolve(_server: str, _name: str) -> list[str]:
        return answers

    monkeypatch.setattr(bed_dns, "bed_dns_answers", resolve)
    with pytest.raises(ValueError, match="has not confirmed"):
        bed_dns.write_wrapper(wrapper, "lp-tb300.shiny", "192.0.2.2", "192.0.2.53", tmp_path)
    assert not wrapper.exists()


def test_wrapper_dials_the_verified_ipv4_with_the_original_host_key_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    name, address = "lp-tb300.shiny", "192.0.2.2"
    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.defpath}")

    def resolve(_server: str, _name: str) -> list[str]:
        return [address]

    monkeypatch.setattr(bed_dns, "bed_dns_answers", resolve)
    wrapper = tmp_path / "lp-control-tb300"
    bed_dns.write_wrapper(wrapper, name, address, "192.0.2.53", tmp_path)
    arguments = subprocess.check_output([wrapper, "true"], text=True).splitlines()  # noqa: S603

    assert f"HostKeyAlias={name}" in arguments
    assert f"root@{address}" in arguments


def test_dns_lookup_refuses_an_address_owned_by_an_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dig = tmp_path / "dig"
    dig.write_text("#!/bin/sh\nprintf '%s\n' 'lp-tb300.shiny. 5 IN CNAME other.shiny.' 'other.shiny. 5 IN A 192.0.2.2'\n")
    dig.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.defpath}")

    assert bed_dns.bed_dns_answers("192.0.2.53", "lp-tb300.shiny") == []
