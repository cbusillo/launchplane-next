import argparse
import os
import shlex
import shutil
import subprocess
from ipaddress import IPv4Address, ip_address
from pathlib import Path
from tempfile import NamedTemporaryFile

BED_DNS_SERVER = "LAUNCHPLANE_BED_DNS_SERVER"
DEFAULT_BED_DNS = "100.100.100.100"


def bed_dns_answers(server: str, name: str) -> list[str]:
    dig = shutil.which("dig")
    if dig is None:
        raise RuntimeError("Install dig to verify the allocated bed against its configured DNS service.")
    result = subprocess.run(  # noqa: S603
        [dig, f"@{ip_address(server)}", "-q", f"{name}.", "-t", "A", "+tries=1", "+time=2", "+noall", "+answer"],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    return [
        str(IPv4Address(fields[4]))
        for line in result.stdout.splitlines()
        if len(fields := line.split()) == 5 and fields[0].lower() == f"{name}." and fields[2:4] == ["IN", "A"]
    ]


def write_wrapper(path: Path, name: str, address: str, server: str, keys: Path) -> None:
    address, server = str(IPv4Address(address)), str(ip_address(server))
    if bed_dns_answers(server, name) != [address]:
        raise ValueError(f"DNS at {server} has not confirmed {name} at {address}.")
    write_guest_wrapper(path, name, address, keys / "bed_ed25519", keys / "known_hosts", "accept-new")


def write_guest_wrapper(path: Path, name: str, address: str, identity: Path, known_hosts: Path, checking: str = "yes") -> None:
    ssh = shlex.join(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            f"IdentityFile={identity}",
            "-o",
            f"UserKnownHostsFile={known_hosts}",
            "-o",
            f"StrictHostKeyChecking={checking}",
            "-o",
            f"HostKeyAlias={name}",
            f"root@{IPv4Address(address)}",
        ]
    )
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(f'#!/bin/sh\nexec {ssh} "$@"\n')
            stream.close()
            temporary.chmod(0o755)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Write the bed shell after the configured DNS service confirms its guest IPv4.")
    parser.add_argument("wrapper", type=Path)
    parser.add_argument("name")
    parser.add_argument("address")
    parser.add_argument("keys", type=Path)
    options = parser.parse_args()
    try:
        write_wrapper(options.wrapper, options.name, options.address, os.getenv(BED_DNS_SERVER, DEFAULT_BED_DNS), options.keys)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
