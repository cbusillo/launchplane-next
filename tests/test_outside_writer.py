import io
import tarfile
from collections.abc import Sequence
from pathlib import Path

import pytest

from launchplane.outside_writer import Host, Refused, hand_over, parsed, return_to_writer

STATE = "/srv/writer/state"
FOLDER = "/opt/launchplane/production-settings/bot/outside-writer"
FILES = {".discord-blue-handover.json": b"session", "guilds/1.json": b"state"}


def state_tar(files: dict[str, bytes], owner: int = 1000) -> bytes:
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as archive:
        for name in (".", *sorted({str(Path(name).parent) for name in files} - {"."})):
            folder = tarfile.TarInfo(name if name == "." else f"./{name}")
            folder.type, folder.mode, folder.uid, folder.gid = tarfile.DIRTYPE, 0o700, owner, owner
            archive.addfile(folder)
        for name, data in files.items():
            member = tarfile.TarInfo(f"./{name}")
            member.size, member.mode, member.uid, member.gid = len(data), 0o600, owner, owner
            archive.addfile(member, io.BytesIO(data))
    return payload.getvalue()


# The Proxmox host as the script sees it: the writer's guest with its Swarm service, the control guest with the
# outside-writer folder, and the bot's guest. Every command the script sends is answered here and kept in order.
class ProxmoxHost:
    def __init__(self, snapshots: Path) -> None:
        self.snapshots = snapshots
        self.replicas = 1
        self.stops = True
        self.live = state_tar(FILES)
        self.final = dict(FILES)
        self.folder = {"exists": True, "stopped": False}
        self.written: dict[str, bytes] = {}
        self.candidates = ""
        self.volume = ""
        self.sent: list[str] = []

    def run(self, command: Sequence[str], given: bytes | None) -> bytes:
        self.sent.append(command[-1] if command[0] == "pct" and command[1] == "exec" else " ".join(command[:2]))
        if command[:2] == ["pct", "snapshot"]:
            root = self.snapshots / ".zfs" / "snapshot" / command[3] / STATE.lstrip("/")
            for name, data in self.final.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(data)
            return b""
        if command[:2] == ["zfs", "get"]:
            return f"{self.snapshots}\n".encode()
        return self.inside(command[-1], given)

    def inside(self, script: str, given: bytes | None) -> bytes:
        answers = {
            "docker service inspect": self.service,
            "docker service scale": lambda: self.scale(script),
            "test -d": lambda: b"ready" if self.folder["exists"] and not self.folder["stopped"] else b"",
            "findmnt": lambda: b"guests/ct/subvol-117-disk-0 /",
            "tar --numeric-owner -C /srv": lambda: self.live,
            "tar --numeric-owner -C /var": lambda: state_tar(FILES | {"guilds/2.json": b"written by the new bot"}),
            "if test -e": lambda: self.mark("exists", False),
            "docker ps -q --filter label=launchplane.product": self.candidates.encode,
            "docker volume inspect": self.volume.encode,
        }
        if "cat >" in script and given is not None:
            self.written[script.split("cat > ")[1].split(" ")[0]] = given
            return b""
        if script.startswith("mv -T") and script.endswith("/stopped"):
            return self.mark("stopped", True)
        return next((answer() for start, answer in answers.items() if script.startswith(start) or start in script), b"")

    def service(self) -> bytes:
        return f"{self.replicas}\n{self.replicas}\n{self.replicas}".encode()

    def scale(self, script: str) -> bytes:
        if "=0" in script and self.stops:
            self.replicas = 0
        elif "=1" in script:
            self.replicas = 1
        return b""

    def mark(self, what: str, value: bool) -> bytes:
        self.folder[what] = value
        return b""


def ticking() -> Host:
    now = [0.0]

    def clock() -> float:
        now[0] += 10
        return now[0]

    return Host(clock=clock, pause=0)


def over(*extra: str) -> list[str]:
    return [
        "hand-over",
        "--writer-guest",
        "117",
        "--service",
        "writer",
        "--control-guest",
        "300",
        "--folder",
        FOLDER,
        "--state",
        STATE,
        *extra,
    ]


def handed(proxmox: ProxmoxHost, *extra: str) -> dict[str, object]:
    host = ticking()
    host.run = proxmox.run
    return hand_over(host, parsed(over(*extra)))


def test_hand_over_never_stops_the_writer_until_the_operator_holds_its_deploys(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    with pytest.raises(Refused, match="--deploys-held"):
        handed(proxmox)
    assert proxmox.sent == [] and proxmox.replicas == 1


def test_hand_over_retires_the_writer_and_places_its_snapshot_checked_state_in_one_rename(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    answer = handed(proxmox, "--deploys-held")
    assert proxmox.replicas == 0 and proxmox.folder["stopped"]
    assert proxmox.written[f"{FOLDER}/.incoming/state.tar"] == proxmox.live
    sums = proxmox.written[f"{FOLDER}/.incoming/SHA256SUMS"].decode().splitlines()
    assert sorted(line.split("  ")[1] for line in sums) == ["./.discord-blue-handover.json", "./guilds/1.json"]
    assert proxmox.sent.index("pct snapshot") < next(i for i, sent in enumerate(proxmox.sent) if sent.startswith("tar"))
    assert proxmox.sent[-1].endswith("/stopped") and answer["files"] == 2


def test_a_writer_that_does_not_stop_is_never_handed_over(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.stops = False
    with pytest.raises(Refused, match="did not stop"):
        handed(proxmox, "--deploys-held")
    assert not proxmox.written and not proxmox.folder["stopped"]


def test_state_that_changed_after_the_snapshot_is_never_handed_over(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.live = state_tar(FILES | {"guilds/1.json": b"written after the snapshot"})
    with pytest.raises(Refused, match="does not match snapshot"):
        handed(proxmox, "--deploys-held")
    assert not proxmox.written and not proxmox.folder["stopped"]


def test_state_the_bot_could_not_write_is_refused_before_anything_reaches_launchplane(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.live = state_tar(FILES, owner=0)
    with pytest.raises(Refused, match="cannot be root"):
        handed(proxmox, "--deploys-held")
    assert not proxmox.written and not proxmox.folder["stopped"]


def back(tmp_path: Path) -> list[str]:
    return [
        "return",
        "--writer-guest",
        "117",
        "--service",
        "writer",
        "--control-guest",
        "300",
        "--folder",
        FOLDER,
        "--bot-guest",
        "301",
        "--product",
        "bot",
        "--keep-in",
        str(tmp_path),
    ]


def returned(proxmox: ProxmoxHost, tmp_path: Path) -> dict[str, object]:
    host = ticking()
    host.run = proxmox.run
    return return_to_writer(host, parsed(back(tmp_path)))


def test_return_sets_the_folder_aside_first_and_never_restarts_the_writer_beside_a_running_candidate(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    proxmox.candidates = "candidate-id"
    with pytest.raises(Refused, match="still runs"):
        returned(proxmox, tmp_path)
    assert not proxmox.folder["exists"] and proxmox.replicas == 0
    assert proxmox.sent[0].startswith("if test -e")


def test_return_keeps_what_the_new_bot_wrote_and_restarts_the_writer(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    proxmox.volume = "/var/lib/docker/volumes/launchplane-production-state-bot/_data"
    answer = returned(proxmox, tmp_path)
    kept = Path(str(answer["kept"]))
    with tarfile.open(kept) as archive:
        assert "./guilds/2.json" in archive.getnames()
    assert kept.stat().st_mode & 0o777 == 0o600
    assert proxmox.replicas == 1
