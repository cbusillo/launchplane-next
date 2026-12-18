import io
import json
import shutil
import socket
import subprocess
import tarfile
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path, PurePosixPath

import pytest

from launchplane.container_host import BOT_CHECKPOINT, TESTING_STATE, state_binding
from launchplane.instance import BOT_STATE
from launchplane.outside_writer import CHECKPOINT, MOST_STATE_BYTES, WRITER_STATE, Host, Refused, hand_over, parsed, return_to_writer

STATE = "/srv/writer/state"
FOLDER = "/opt/launchplane/production-settings/bot/outside-writer"
DISCORD_BLUE = "ghcr.io/cbusillo/discord-blue:main@sha256:" + "0" * 64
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
        self.offline_reads = 0
        self.health_unread = False
        self.replicas = 1
        self.stops = True
        self.live = state_tar(FILES)
        self.final = dict(FILES)
        self.folder = {"exists": True, "stopped": False}
        self.written: dict[str, bytes] = {}
        self.candidates = ""
        self.stopping_candidates = True
        self.fenced = False
        self.volume = "/var/lib/docker/volumes/launchplane-production-state-bot/_data"
        self.sent: list[str] = []
        self.failing: set[str] = set()
        self.racing = False
        self.aside: list[str] = []
        self.mount = b"guests/ct/subvol-117-disk-0 / zfs"
        self.keys = {"DISCORD_TOKEN": "live-token", "DISCORD_BLUE_GUILD_ID": "1"}
        self.settings = snapshots / "settings" / "bot"
        self.write_keys("\n")
        self.labels: dict[str, str] | None = {TESTING_STATE: "bot", "launchplane.production-binding": state_binding(self.keys)}
        self.mountpoint = str(snapshots)
        self.fence_holds = True
        self.image = DISCORD_BLUE
        self.mounts = [("bind", STATE, WRITER_STATE)]
        self.shape: Callable[[Path], None] = lambda _root: None

    def write_keys(self, ending: str) -> None:
        bundle = self.settings / "production" / "initial"
        bundle.mkdir(parents=True, exist_ok=True)
        for name, value in self.keys.items():
            (bundle / name).write_text(value + ending)

    def run(self, command: Sequence[str], given: bytes | None) -> bytes:
        self.sent.append(command[-1] if command[0] == "pct" and command[1] == "exec" else " ".join(command[:2]))
        if command[:2] == ["pct", "exec"] and command[-1].startswith("for found in "):
            # The control guest's own shell reads its settings folder.
            return subprocess.run(command[-3:], capture_output=True, check=True).stdout if command[2] == "300" else b""  # noqa: S603 the script under test
        if command[:2] == ["pct", "exec"] and command[-1].startswith("docker volume inspect --format '{{json .Labels}}'"):
            return json.dumps(self.labels if command[2] == "301" else None).encode()
        if command[:2] == ["pct", "snapshot"]:
            root = self.snapshots / ".zfs" / "snapshot" / command[3] / STATE.lstrip("/")
            for name, data in self.final.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(data)
            if self.final:
                self.shape(root)
            return b""
        if command[:2] == ["zfs", "get"]:
            return f"{self.mountpoint}\n".encode()
        return self.inside(command[-1], given)

    def inside(self, script: str, given: bytes | None) -> bytes:
        if script in self.failing:
            raise Refused(f"{script} failed")
        answers = {
            "docker service inspect --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}'": self.image.encode,
            "docker service inspect --format '{{range": lambda: "".join("\t".join(mount) + "\n" for mount in self.mounts).encode(),
            "stat -c %u:%g": lambda: b"1000:1000",
            "docker service inspect --format '{{.Spec.Name}}'": lambda: b"writer",
            "docker service inspect --format '{{.Spec.Mode": lambda: str(self.replicas).encode(),
            "docker service ps": lambda: b"task\n" * self.replicas,
            "docker ps -q --filter label=com.docker.swarm": lambda: b"container\n" * self.replicas,
            "docker service scale": lambda: self.scale(script),
            "test -d": lambda: b"ready" if self.folder["exists"] and not self.folder["stopped"] else b"",
            "findmnt": lambda: self.mount,
            "tar --numeric-owner -C /srv": lambda: self.live,
            "tar --numeric-owner -C /var": lambda: state_tar(FILES | {"guilds/2.json": b"written by the new bot"}),
            "if test -e": lambda: self.set_aside(script),
            'state="$(docker volume inspect': self.fence,
            'fence="$(docker volume inspect': lambda: b"fenced" if self.fenced and self.fence_holds else b"",
            "docker ps -q --filter label=launchplane.product": self.candidates.encode,
            "docker stop": self.stop_candidates,
            "docker volume inspect": self.volume.encode,
            "test ! -e": self.rename,
            "docker exec -i container": self.health,
        }
        if script.startswith("umask 077; mkdir") and self.racing:
            self.folder["stopped"] = True
        if "cat >" in script and given is not None:
            self.written[script.split("cat > ")[1].split(" ")[0].rsplit("/", 1)[1]] = given
            return b""
        return next((answer() for start, answer in answers.items() if script.startswith(start)), b"")

    def health(self) -> bytes:
        if self.health_unread:
            raise Refused("docker exec failed: the container is restarting")
        if self.offline_reads:
            self.offline_reads -= 1
            return b"offline\n"
        return b"online\n"

    def scale(self, script: str) -> bytes:
        if "=0" in script and self.stops:
            self.replicas = 0
        elif "=1" in script:
            self.replicas = 1
        return b""

    def fence(self) -> bytes:
        self.fenced = True
        return b""

    def stop_candidates(self) -> bytes:
        assert self.fenced
        if self.stopping_candidates:
            self.candidates = ""
        return b""

    def set_aside(self, script: str) -> bytes:
        self.aside.append(script.split("mv -T ")[1].split(" ")[0])
        self.folder["exists"] = False
        return b""

    def rename(self) -> bytes:
        if self.folder["stopped"]:
            raise Refused("stopped exists")
        self.folder["stopped"] = True
        return b""


def ticking() -> Host:
    now = [0.0]

    def clock() -> float:
        now[0] += 10
        return now[0]

    return Host(clock=clock, pause=0)


def over(*extra: str, folder: str = FOLDER) -> list[str]:
    return [
        "hand-over",
        "--writer-guest",
        "117",
        "--service",
        "writer",
        "--control-guest",
        "300",
        "--folder",
        folder,
        "--bot-guest",
        "301",
        "--product",
        "bot",
        "--state",
        STATE,
        *extra,
    ]


def handed(proxmox: ProxmoxHost, *extra: str) -> dict[str, object]:
    host = ticking()
    host.run = proxmox.run
    return hand_over(host, parsed(over(*extra, folder=str(proxmox.settings / "outside-writer"))))


def still_running(proxmox: ProxmoxHost) -> bool:
    return proxmox.replicas == 1 and not any(sent.startswith("docker service scale") for sent in proxmox.sent)


def test_the_writers_state_folder_and_checkpoint_are_the_ones_launchplanes_bots_use() -> None:
    assert PurePosixPath(WRITER_STATE) == PurePosixPath(BOT_STATE)
    assert BOT_CHECKPOINT.name == CHECKPOINT


# Discord Blue's image builds with HOME in its state folder, so a named volume starts with uv's build cache, as the
# Dokploy volumes on CT 106 do: links and root's files the worker would refuse.
def build_cache(root: Path) -> None:
    (root / ".cache" / "uv" / "wheels").mkdir(parents=True)
    (root / ".cache" / "uv" / "wheels" / "idna").symlink_to("../archive/idna")


def test_hand_over_leaves_out_the_images_build_cache(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.shape = build_cache
    answer = handed(proxmox, "--deploys-held")
    assert proxmox.replicas == 0 and proxmox.folder["stopped"] and answer["files"] == len(FILES)
    assert ".cache" not in proxmox.written["SHA256SUMS"].decode()
    tar = next(sent for sent in proxmox.sent if sent.startswith("tar --numeric-owner"))
    assert "--anchored --exclude=./.cache " in tar


def test_a_state_mount_named_with_a_trailing_slash_is_still_the_writers(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.mounts = [("bind", STATE, f"{WRITER_STATE}/")]
    handed(proxmox, "--deploys-held")
    assert proxmox.replicas == 0 and proxmox.folder["stopped"]


def test_a_safety_snapshot_holding_only_the_checkpoint_is_refused_while_the_writer_still_runs(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.final = {CHECKPOINT: b"session"}
    with pytest.raises(Refused, match="holds no files"):
        handed(proxmox, "--deploys-held")
    assert still_running(proxmox)


@pytest.mark.parametrize(
    ("image", "mounts"),
    [
        ("ghcr.io/cbusillo/other-bot@sha256:" + "0" * 64, [("bind", STATE, WRITER_STATE)]),
        (DISCORD_BLUE, [("bind", "/srv/another-writer/state", WRITER_STATE)]),
        (DISCORD_BLUE, [("bind", STATE, "/data")]),
    ],
)
def test_return_changes_nothing_unless_the_service_runs_discord_blue_with_its_state(
    tmp_path: Path, image: str, mounts: list[tuple[str, str, str]]
) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    proxmox.image, proxmox.mounts = image, mounts
    with pytest.raises(Refused, match="Nothing was changed"):
        returned(proxmox, tmp_path)
    assert not proxmox.aside and not proxmox.fenced and proxmox.replicas == 0


@pytest.mark.parametrize(
    ("image", "mounts", "refusal"),
    [
        ("ghcr.io/cbusillo/other-bot@sha256:" + "0" * 64, [("bind", STATE, WRITER_STATE)], "not Discord Blue"),
        (DISCORD_BLUE, [("bind", "/srv/other/state", WRITER_STATE)], "not /srv/writer/state"),
        (DISCORD_BLUE, [("bind", STATE, "/data")], "no single state folder"),
        (DISCORD_BLUE, [], "no single state folder"),
    ],
)
def test_hand_over_never_stops_a_service_that_is_not_discord_blue_on_the_given_state(
    tmp_path: Path, image: str, mounts: list[tuple[str, str, str]], refusal: str
) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.image, proxmox.mounts = image, mounts
    with pytest.raises(Refused, match=refusal):
        handed(proxmox, "--deploys-held")
    assert still_running(proxmox) and "pct snapshot" not in proxmox.sent


def test_hand_over_finds_the_state_of_a_writer_that_keeps_it_on_a_named_volume(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.mounts = [("volume", "discord-blue-state", WRITER_STATE)]
    proxmox.volume = STATE
    handed(proxmox, "--deploys-held")
    assert proxmox.replicas == 0 and proxmox.folder["stopped"]


def test_hand_over_never_stops_the_writer_before_launchplane_made_the_production_volume(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.labels = None
    with pytest.raises(Refused, match="no production state"):
        handed(proxmox, "--deploys-held")
    assert still_running(proxmox) and "pct snapshot" not in proxmox.sent


def linked(root: Path) -> None:
    (root / "guilds" / "link.json").symlink_to("1.json")


def hard_linked(root: Path) -> None:
    (root / "guilds" / "same.json").hardlink_to(root / "guilds" / "1.json")


# A socket's path must fit in about a hundred bytes, so it is bound from inside its folder.
def socket_kept(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as inside, socket.socket(socket.AF_UNIX) as kept:
        inside.chdir(root)
        kept.bind("s")


def oversized(root: Path) -> None:
    with (root / "guilds" / "large.bin").open("wb") as large:
        large.truncate(MOST_STATE_BYTES + 1)


def unwritable(root: Path) -> None:
    (root / "guilds" / "1.json").chmod(0o400)


@pytest.mark.parametrize(
    ("shape", "refusal"),
    [
        (linked, "other than a file or a folder"),
        (hard_linked, "other than a file or a folder"),
        (socket_kept, "other than a file or a folder"),
        (oversized, "larger than 32 MiB"),
        (unwritable, "read and write permission"),
    ],
)
def test_state_launchplane_would_refuse_is_refused_from_the_safety_snapshot_while_the_writer_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: Callable[..., None], refusal: str
) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.shape = partial(shape, monkeypatch=monkeypatch) if shape is socket_kept else shape
    with pytest.raises(Refused, match=refusal):
        handed(proxmox, "--deploys-held")
    assert still_running(proxmox) and not proxmox.written


def test_hand_over_never_stops_the_writer_until_the_operator_holds_its_deploys(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    with pytest.raises(Refused, match="--deploys-held"):
        handed(proxmox)
    assert proxmox.sent == [] and proxmox.replicas == 1


def test_hand_over_retires_the_writer_and_places_its_snapshot_checked_state_in_one_rename(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    answer = handed(proxmox, "--deploys-held")
    assert proxmox.replicas == 0 and proxmox.folder["stopped"]
    assert proxmox.written["state.tar"] == proxmox.live
    sums = proxmox.written["SHA256SUMS"].decode().splitlines()
    assert sorted(line.split("  ")[1] for line in sums) == ["./.discord-blue-handover.json", "./guilds/1.json"]
    assert proxmox.sent.index("pct snapshot") < next(i for i, sent in enumerate(proxmox.sent) if sent.startswith("tar"))
    assert proxmox.sent[-1].startswith("test ! -e") and answer["files"] == 2


def test_hand_over_reads_a_safety_snapshot_of_the_writers_state_before_stopping_it(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    answer = handed(proxmox, "--deploys-held")
    stopping = proxmox.sent.index("docker service scale --detach writer=0 >/dev/null")
    assert proxmox.sent[:stopping].count("pct snapshot") == 1 and proxmox.sent[stopping:].count("pct snapshot") == 1
    safety = answer["safety_snapshot"]
    assert isinstance(safety, str) and safety != answer["snapshot"]
    assert (tmp_path / ".zfs" / "snapshot" / safety / STATE.lstrip("/") / "guilds/1.json").exists()


@pytest.mark.parametrize(
    ("mount", "mountpoint"),
    [
        (b"/dev/sdb1[/writer/state] /srv/writer ext4", ""),
        (b"/dev/zd16 /srv/writer ext4", ""),
        (b"guests/ct/subvol-117-disk-0 / overlay", ""),
        (b"guests/ct/subvol-117-disk-0[/writer/state] /srv/writer zfs", ""),
        (b"guests/ct/subvol-117-disk-0 / zfs", "legacy"),
    ],
)
def test_a_state_folder_off_its_own_zfs_dataset_is_refused_while_the_writer_still_runs(
    tmp_path: Path, mount: bytes, mountpoint: str
) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.mount = mount
    proxmox.mountpoint = mountpoint or proxmox.mountpoint
    with pytest.raises(Refused, match=r"ZFS|not mounted"):
        handed(proxmox, "--deploys-held")
    assert proxmox.replicas == 1 and "pct snapshot" not in proxmox.sent


def test_a_safety_snapshot_without_the_writers_files_is_refused_while_the_writer_still_runs(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.final = {}
    with pytest.raises(Refused, match="holds no files"):
        handed(proxmox, "--deploys-held")
    assert proxmox.replicas == 1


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


def back(tmp_path: Path, product: str = "bot", folder: str = FOLDER) -> list[str]:
    return [
        "return",
        "--writer-guest",
        "117",
        "--service",
        "writer",
        "--control-guest",
        "300",
        "--folder",
        folder,
        "--bot-guest",
        "301",
        "--product",
        product,
        "--state",
        STATE,
        "--keep-in",
        str(tmp_path),
    ]


def returned(proxmox: ProxmoxHost, tmp_path: Path, product: str = "bot", folder: str = "") -> dict[str, object]:
    host = ticking()
    host.run = proxmox.run
    return return_to_writer(host, parsed(back(tmp_path, product, folder or str(proxmox.settings / "outside-writer"))))


@pytest.mark.parametrize(
    ("product", "folder", "mismatch"),
    [
        ("bot", "", "a rehearsal volume bound to other keys"),
        ("bot", "", "no production volume on the guest"),
        ("bot", "", "a volume of another product"),
        ("bot", "", "a control guest without the settings"),
        ("other", "", ""),
        ("bot", "/opt/launchplane/production-settings/other/outside-writer", ""),
        ("bot", "/opt/launchplane/production-settings/bot/production", ""),
    ],
)
def test_return_changes_nothing_unless_the_folder_product_and_bot_guest_belong_together(
    tmp_path: Path, product: str, folder: str, mismatch: str
) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    labels = proxmox.labels or {}
    proxmox.labels = {
        "a rehearsal volume bound to other keys": labels
        | {"launchplane.production-binding": state_binding(proxmox.keys | {"DISCORD_TOKEN": "bed-token"})},
        "no production volume on the guest": None,
        "a volume of another product": labels | {TESTING_STATE: "other"},
    }.get(mismatch, labels)
    if mismatch == "a control guest without the settings":
        shutil.rmtree(proxmox.settings / "production")
    with pytest.raises(Refused, match="Nothing was changed"):
        returned(proxmox, tmp_path, product, folder)
    assert not proxmox.aside and not proxmox.fenced and proxmox.replicas == 0
    assert not any(sent.startswith(("state=", "docker stop")) for sent in proxmox.sent)


def test_return_reads_keys_saved_with_windows_line_endings_as_launchplane_does(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    proxmox.write_keys("\r\n")
    returned(proxmox, tmp_path)
    assert proxmox.fenced and proxmox.replicas == 1


def test_return_never_restarts_the_writer_unless_the_fence_reads_back_on_the_bots_state(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    proxmox.fence_holds = False
    with pytest.raises(Refused, match="fence"):
        returned(proxmox, tmp_path)
    assert proxmox.replicas == 0


def test_return_keeps_the_writer_stopped_if_the_fence_disappears_as_the_candidate_stops(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    proxmox.candidates = "candidate-id"
    stop_candidates = proxmox.stop_candidates

    def remove_fence() -> bytes:
        proxmox.fence_holds = False
        return stop_candidates()

    proxmox.stop_candidates = remove_fence
    with pytest.raises(Refused, match="fence is no longer"):
        returned(proxmox, tmp_path)
    assert proxmox.replicas == 0


def test_return_fences_the_bots_state_before_stopping_it_and_then_restarts_the_writer(tmp_path: Path) -> None:
    from launchplane.container_host import BOT_RETURNED

    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    proxmox.candidates = "candidate-id"
    returned(proxmox, tmp_path)
    assert [path.rsplit("/", 1)[1] for path in proxmox.aside] == ["outside-writer", "production"]
    order = [
        next(i for i, sent in enumerate(proxmox.sent) if sent.startswith(step))
        for step in ("if test -e", "state=", "docker stop", "docker service scale")
    ]
    assert order == sorted(order)
    assert f'/{BOT_RETURNED.name}"' in next(sent for sent in proxmox.sent if sent.startswith("state="))
    assert proxmox.replicas == 1


def test_return_never_restarts_the_writer_while_a_new_bot_still_runs(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    proxmox.candidates = "candidate-id"
    proxmox.stopping_candidates = False
    with pytest.raises(Refused, match="still runs"):
        returned(proxmox, tmp_path)
    assert proxmox.replicas == 0


def test_return_keeps_what_the_new_bot_wrote_and_restarts_the_writer(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    answer = returned(proxmox, tmp_path)
    kept = answer["kept"]
    assert isinstance(kept, str)
    kept = Path(kept)
    with tarfile.open(kept) as archive:
        assert "./guilds/2.json" in archive.getnames()
    assert kept.stat().st_mode & 0o777 == 0o600
    assert proxmox.replicas == 1


def test_a_failed_read_of_the_writer_never_counts_as_stopped(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.failing.add("docker ps -q --filter label=com.docker.swarm.service.name=writer")
    with pytest.raises(Refused, match="failed"):
        handed(proxmox, "--deploys-held")
    assert not proxmox.written and not proxmox.folder["stopped"]


def test_a_hand_over_never_replaces_a_stopped_folder_another_run_placed_meanwhile(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.racing = True
    with pytest.raises(Refused, match="stopped exists"):
        handed(proxmox, "--deploys-held")


def test_the_worker_owner_must_be_numbers_before_anything_runs() -> None:
    with pytest.raises(SystemExit):
        parsed(over("--deploys-held", "--worker-owner", "1000:1000; reboot"))


def test_return_waits_for_the_restarted_writer_to_show_a_recent_discord_acknowledgement(tmp_path: Path) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    proxmox.offline_reads = 3
    answer = returned(proxmox, tmp_path)
    assert proxmox.offline_reads == 0 and isinstance(answer["writer_online_s"], float)


@pytest.mark.parametrize("unreadable", [False, True])
def test_return_never_reports_recovery_while_the_restarted_writer_is_not_online(tmp_path: Path, unreadable: bool) -> None:
    proxmox = ProxmoxHost(tmp_path)
    proxmox.replicas = 0
    proxmox.offline_reads = 1_000
    proxmox.health_unread = unreadable
    with pytest.raises(Refused, match="no recent Discord acknowledgement"):
        returned(proxmox, tmp_path)
    assert proxmox.replicas == 1 and proxmox.fenced
