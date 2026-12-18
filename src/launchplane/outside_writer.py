# The host operator's two steps around a bot's first production release, when the bot moves off a writer that runs
# outside Launchplane as a Docker Swarm service in its own guest. Run as root on the Proxmox host that holds the writer's
# guest, the Launchplane control guest and the bot's production guest, with `python3 -I`. It uses the standard library
# only, so it runs from a plain copy of this file.
#
# hand-over: after Launchplane's ready notice, retire the writer and give Launchplane its final state.
# return:    stop the new bot and start the writer again. A fence in the bot's state keeps any later start from connecting.
import argparse
import hashlib
import hmac
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from stat import S_ISSOCK
from typing import Final

STOP_SECONDS: Final = 150
START_SECONDS: Final = 240
# Discord acknowledges a fresh session's first heartbeat within one heartbeat interval, about 41 seconds.
ONLINE_SECONDS: Final = 120
# Discord Blue's own Python, which the writer's image carries.
WRITER_PYTHON: Final = "/app/.venv/bin/python"
# The writer counts as online as Launchplane's own bot check requires: its health shows a recent Discord acknowledgement.
HEALTH_READ: Final = b"""
import json, urllib.request
try:
    body = json.load(urllib.request.urlopen("http://127.0.0.1:8787/health", timeout=3))
    discord = body["components"]["discord"]
    online = (body["status"], discord["status"], discord["gateway"]["reason"]) == ("ok", "ok", "recent_ack")
except Exception:
    online = False
print("online" if online else "offline")
"""
# The bot's container refuses to start once its state holds this file. Launchplane's bot start checks the same name.
FENCE: Final = ".launchplane-returned"
# Launchplane marks each bot's state volumes with the product.
STATE_LABEL: Final = "launchplane.testing-state"
BINDING_LABEL: Final = "launchplane.production-binding"
# The Launchplane worker reads the stopped folder as this user.
WORKER_OWNER: Final = "1000:1000"
WRITER_IMAGE: Final = "ghcr.io/cbusillo/discord-blue"
# Where Discord Blue keeps its state inside its container, and the one file that is not the bot's own state.
WRITER_STATE: Final = "/var/lib/discord-blue"
CHECKPOINT: Final = ".discord-blue-handover.json"
# Discord Blue's image builds with HOME in its state folder, so a state on a named volume starts with uv's build cache.
# The bot never reads it, and its links and root's files are not the bot's state, so the hand-over leaves it out.
BUILD_CACHE: Final = ".cache"
# The Launchplane worker checks the state in memory, up to this size of its archive.
MOST_STATE_BYTES: Final = 32 * 1024 * 1024
# One line per mount of a service: its type, source and target, separated by tabs.
MOUNTS: Final = "{{range .Spec.TaskTemplate.ContainerSpec.Mounts}}{{.Type}}\t{{.Source}}\t{{.Target}}\n{{end}}"

type Run = Callable[[Sequence[str], bytes | None], bytes]


class Refused(Exception):
    pass


def run_on_host(command: Sequence[str], given: bytes | None = None) -> bytes:
    done = subprocess.run(list(command), input=given, capture_output=True, check=False)  # noqa: S603
    if done.returncode:
        raise Refused(f"{shlex.join(command)} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


class Host:
    def __init__(self, run: Run = run_on_host, clock: Callable[[], float] = time.monotonic, pause: float = 0.5) -> None:
        self.run, self.clock, self.pause = run, clock, pause

    def inside(self, guest: str, script: str, given: bytes | None = None) -> bytes:
        return self.run(["pct", "exec", guest, "--", "sh", "-ec", script], given)

    def text(self, guest: str, script: str) -> str:
        return self.inside(guest, script).decode().strip()

    def until(self, check: Callable[[], bool], seconds: float, why: str) -> None:
        deadline = self.clock() + seconds
        while not check():
            if self.clock() >= deadline:
                raise Refused(why)
            time.sleep(self.pause)


# Stopped means Swarm wants no copy, runs no task and the guest runs no container of the service, a stopping one
# included. Each is its own read, so a failed one stops the step instead of counting as none.
def writer_copies(host: Host, guest: str, service: str) -> tuple[str, int, int]:
    quoted = shlex.quote(service)
    desired = host.text(guest, f"docker service inspect --format '{{{{.Spec.Mode.Replicated.Replicas}}}}' {quoted}")
    tasks = host.text(guest, f"docker service ps --filter desired-state=running --quiet {quoted}").split()
    containers = host.text(guest, f"docker ps -q --filter label=com.docker.swarm.service.name={quoted}").split()
    return desired, len(tasks), len(containers)


# Docker's name filters also match longer names, and a service ID works for some commands only, so the exact name is read.
def service_name(host: Host, guest: str, service: str) -> str:
    return host.text(guest, f"docker service inspect --format '{{{{.Spec.Name}}}}' {shlex.quote(service)}")


def is_writer_stopped(host: Host, guest: str, service: str) -> bool:
    return writer_copies(host, guest, service) == ("0", 0, 0)


def is_writer_running(host: Host, guest: str, service: str) -> bool:
    return writer_copies(host, guest, service) == ("1", 1, 1)


# A starting container cannot answer yet, so a failed read counts as not online and is read again.
def is_writer_online(host: Host, guest: str, service: str) -> bool:
    containers = host.text(guest, f"docker ps -q --filter label=com.docker.swarm.service.name={shlex.quote(service)}").split()
    if len(containers) != 1:
        return False
    try:
        return host.inside(guest, f"docker exec -i {containers[0]} {WRITER_PYTHON} -I -", HEALTH_READ).decode().strip() == "online"
    except Refused:
        return False


# The snapshot's files are read on the host from the dataset that holds the state folder. A bind mount or a block
# device has no such snapshot folder, so it is refused while the writer still runs.
def state_in_snapshots(host: Host, guest: str, state: str) -> tuple[Path, PurePosixPath]:
    found = host.text(guest, f"findmnt -n -T {shlex.quote(state)} -o SOURCE,TARGET,FSTYPE").split()
    if len(found) != 3 or found[2] != "zfs" or "[" in found[0] or found[0].startswith("/"):
        raise Refused(
            f"{state} is not on a ZFS dataset of guest {guest} ({' '.join(found)}), so its snapshot cannot be read. "
            "The writer was not stopped."
        )
    source, target, _ = found
    mountpoint = host.run(["zfs", "get", "-H", "-o", "value", "mountpoint", source], None).decode().strip()
    if not mountpoint.startswith("/"):
        raise Refused(f"The dataset {source} that holds {state} is not mounted on the host. The writer was not stopped.")
    return Path(mountpoint), PurePosixPath(state).relative_to(target)


# The service's own settings say which image it runs and which state folder it writes. hand-over stops the writer only
# when both name Discord Blue and the folder given, and return changes nothing unless the service runs Discord Blue, so a
# wrong --service never stops another service, hands over files Discord Blue still writes, or starts the wrong one.
def writer_state_folder(host: Host, guest: str, service: str) -> str:
    quoted = shlex.quote(service)
    image = host.text(guest, f"docker service inspect --format '{{{{.Spec.TaskTemplate.ContainerSpec.Image}}}}' {quoted}")
    if repository(image) != WRITER_IMAGE:
        raise Refused(f"{service} on guest {guest} runs {image}, not Discord Blue. Nothing was changed. Check --service.")
    listed = host.text(guest, f"docker service inspect --format '{MOUNTS}' {quoted}").splitlines()
    mounts = [fields for line in listed if len(fields := line.split("\t")) == 3]
    found = [(kind, source) for kind, source, target in mounts if PurePosixPath(target) == PurePosixPath(WRITER_STATE)]
    if len(found) != 1:
        raise Refused(f"{service} on guest {guest} mounts no single state folder at {WRITER_STATE}. Nothing was changed.")
    return writer_folder(host, guest, *found[0])


def require_writer_of(host: Host, guest: str, service: str, state: str) -> None:
    source = writer_state_folder(host, guest, service)
    if PurePosixPath(source) != PurePosixPath(state):
        raise Refused(
            f"{service} on guest {guest} keeps Discord Blue's state in {source}, not {state}. Nothing was changed. "
            "Check --service and --state."
        )


def repository(image: str) -> str:
    named = image.partition("@")[0]
    folder, _, name = named.rpartition("/")
    return f"{folder}/{name.partition(':')[0]}" if folder else name.partition(":")[0]


def writer_folder(host: Host, guest: str, kind: str, source: str) -> str:
    if kind == "bind":
        return source
    if kind == "volume":
        return host.text(guest, f"docker volume inspect --format '{{{{.Mountpoint}}}}' {shlex.quote(source)}")
    return f"a {kind} mount"


def snapshot_archive(
    host: Host, guest: str, state: tuple[Path, PurePosixPath], snapshot: str, why: str, owner: tuple[int, int]
) -> bytes:
    host.run(["pct", "snapshot", guest, snapshot, "--description", why], None)
    mountpoint, inside = state
    return packed(mountpoint / ".zfs" / "snapshot" / snapshot / inside, owner)


# The host reads the guest's files under shifted owners. Each owner is shifted back by the state folder's own shift,
# so the archive holds the owners the guest and the worker see.
def packed(root: Path, owner: tuple[int, int]) -> bytes:
    kept = (path for path in root.rglob("*") if path.relative_to(root).parts[0] != BUILD_CACHE)
    paths = [root, *sorted(kept)] if root.is_dir() else []
    if sum(path.lstat().st_size for path in paths if path.is_file() and not path.is_symlink()) > MOST_STATE_BYTES:
        raise Refused(TOO_LARGE)
    shift = (root.lstat().st_uid - owner[0], root.lstat().st_gid - owner[1]) if paths else (0, 0)
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as archive:
        for path in paths:
            if S_ISSOCK(path.lstat().st_mode):
                raise Refused(NOT_PLAIN)
            member = archive.gettarinfo(path, "." if path == root else f"./{path.relative_to(root)}")
            member.uid, member.gid, member.uname, member.gname = member.uid - shift[0], member.gid - shift[1], "", ""
            if member.isreg():
                with path.open("rb") as content:
                    archive.addfile(member, content)
            else:
                archive.addfile(member)
    return payload.getvalue()


# The safety snapshot is checked by the worker's own rules while the writer still runs.
def why_not_handed_over(
    host: Host, guest: str, located: tuple[Path, PurePosixPath], safety: str, state: str, owner: tuple[int, int]
) -> str | None:
    try:
        running = snapshot_archive(host, guest, located, safety, f"State of {state} while the writer still ran.", owner)
    except Refused as error:
        return str(error)
    if not set(archive_files(running)) - {CHECKPOINT}:
        return f"Snapshot {safety} holds no files in {state}. Check --state."
    return why_not_plain(running) or why_not_writable(running)


def guest_owner(host: Host, guest: str, state: str) -> tuple[int, int]:
    found = host.text(guest, f"stat -c %u:%g {shlex.quote(state)}")
    if not re.fullmatch(r"[0-9]+:[0-9]+", found):
        raise Refused(f"The owner of {state} on guest {guest} could not be read. The writer was not stopped.")
    user, group = found.split(":")
    return int(user), int(group)


TOO_LARGE: Final = "The bot state is larger than 32 MiB."
NOT_PLAIN: Final = "The bot state holds a link or an entry other than a file or a folder."


# The rule the worker applies to the archive before it places anything.
def why_not_plain(archive: bytes) -> str | None:
    if len(archive) > MOST_STATE_BYTES:
        return TOO_LARGE
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as members:
        for member in members:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir()):
                return NOT_PLAIN
    return None


def archive_files(archive: bytes) -> dict[str, str]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as members:
        files: dict[str, str] = {}
        for member in members:
            data = members.extractfile(member) if member.isfile() else None
            if data is not None:
                files[str(PurePosixPath(member.name))] = hashlib.sha256(data.read()).hexdigest()
        return files


# The bot takes the state folder's owner as its own user. It must be able to replace every file and add to every folder
# it owns. A folder another user owns may only lead to deeper folders, as the `.config` the image's entrypoint makes as
# root does, so it must hold no file, hold at least one folder and let anyone pass through.
def why_not_writable(archive: bytes) -> str | None:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as members:
        listed = [(PurePosixPath(member.name), member) for member in members]
    found = dict(listed)
    root = found.get(PurePosixPath("."))
    if len(found) != len(listed):
        return "The state lists a path twice."
    if root is None or not root.isdir():
        return "The state must include its folder itself, named '.'."
    if any(not (parent in found and found[parent].isdir()) for path in found for parent in path.parents):
        return "The state must include every folder that holds a file."
    if root.uid == 0:
        return "The state folder's owner cannot be root."
    if any(not member.isdir() and member.uid != root.uid for member in found.values()):
        return "Every file must belong to the state folder's owner."
    if not all(is_owner_writable(member) for member in found.values() if member.uid == root.uid):
        return "Every file and folder of the state folder's owner must keep its owner's read and write permission."
    if not all(is_passage(path, found) for path, member in found.items() if member.isdir() and member.uid != root.uid):
        return "A folder of another owner may only lead to deeper folders, holding no file, and must let anyone pass."
    return None


def is_passage(folder: PurePosixPath, found: dict[PurePosixPath, tarfile.TarInfo]) -> bool:
    inside = [member for path, member in found.items() if path.parent == folder and path != folder]
    return bool(inside) and all(member.isdir() for member in inside) and found[folder].mode & 0o001 == 0o001


def is_owner_writable(member: tarfile.TarInfo) -> bool:
    needed = 0o700 if member.isdir() else 0o600
    return member.mode & needed == needed


def manifest_text(files: dict[str, str]) -> bytes:
    return "".join(f"{digest}  ./{name}\n" for name, digest in sorted(files.items())).encode()


def hand_over(host: Host, arguments: argparse.Namespace) -> dict[str, object]:
    if not arguments.deploys_held:
        raise Refused(
            "Hold every deployment that could start the writer again, then pass --deploys-held. Launchplane cannot see that "
            "writer, so a deploy that restarts it puts a second bot on the live identity."
        )
    writer, state, control = arguments.writer_guest, arguments.state, arguments.control_guest
    service = service_name(host, writer, arguments.service)
    folder = arguments.folder.rstrip("/")
    if host.text(control, f"test -d {shlex.quote(folder)} && test ! -e {shlex.quote(folder)}/stopped && echo ready") != "ready":
        raise Refused(f"{folder} must exist on the control guest without a stopped folder. Wait for the ready notice.")
    require_same_bot(host, control, arguments.bot_guest, arguments.product, folder)
    require_writer_of(host, writer, service, state)
    located = state_in_snapshots(host, writer, state)
    owner = guest_owner(host, writer, state)
    stamp = int(time.time())
    safety = f"lp-before-handover-{stamp}"
    if why := why_not_handed_over(host, writer, located, safety, state, owner):
        raise Refused(f"{why} The writer was not stopped. Fix {state} and run hand-over again.")
    began = host.clock()
    host.inside(writer, f"docker service scale --detach {shlex.quote(service)}=0 >/dev/null")
    host.until(lambda: is_writer_stopped(host, writer, service), STOP_SECONDS, f"{service} did not stop. Nothing was handed over.")
    stopped = host.clock()
    snapshot = f"lp-handover-{stamp}"
    final = archive_files(snapshot_archive(host, writer, located, snapshot, f"Final state of {state} before the hand-over.", owner))
    archive = host.inside(writer, f"tar --numeric-owner -C {shlex.quote(state)} --anchored --exclude=./{BUILD_CACHE} -cf - .")
    if archive_files(archive) != final:
        raise Refused(f"The stopped state does not match snapshot {snapshot}. Check that {service} stayed stopped.")
    if why := why_not_plain(archive) or why_not_writable(archive):
        raise Refused(f"{why} Fix the owners in {state} on the stopped writer, then run hand-over again.")
    # Each run stages in its own new folder, and the rename refuses an existing stopped folder.
    incoming = shlex.quote(f"{folder}/.incoming-{os.getpid()}-{int(time.time())}")
    owner = arguments.worker_owner
    host.inside(control, f"umask 077; mkdir {incoming} && chown {owner} {incoming}")
    for name, content in (("state.tar", archive), ("SHA256SUMS", manifest_text(final))):
        path = f"{incoming}/{name}"
        host.inside(control, f"umask 077; cat > {path} && chown {owner} {path}", content)
    stopped_folder = shlex.quote(f"{folder}/stopped")
    host.inside(control, f"test ! -e {stopped_folder} && mv -T {incoming} {stopped_folder}")
    return {
        "writer_stopped_s": round(stopped - began, 2),
        "handed_over_s": round(host.clock() - began, 2),
        "safety_snapshot": safety,
        "snapshot": snapshot,
        "files": len(final),
    }


# The production state volume carries the binding of the bot's token and server, the same identity the outside writer
# runs as. Only a volume bound to the keys in this folder's production settings is that bot's. A wrong product, folder,
# control guest or bot guest would otherwise fence a volume no bot uses and restart the writer beside the real bot.
def require_same_bot(host: Host, control: str, bot: str, product: str, folder: str) -> None:
    where = PurePosixPath(folder)
    if (where.name, where.parent.name) != ("outside-writer", product):
        raise Refused(f"{folder} is not the outside-writer folder of {product}. Nothing was changed.")
    settings = shlex.quote(str(where.parent))
    read = (
        f"for found in {settings}/production/*/ {settings}/production.returned-*/*/; do "
        'if test -f "$found/DISCORD_TOKEN" && test -f "$found/DISCORD_BLUE_GUILD_ID"; then '
        'printf "%s\\t%s\\n" "$(tr -d "\\r" <"$found/DISCORD_TOKEN")" "$(tr -d "\\r" <"$found/DISCORD_BLUE_GUILD_ID")"; fi; done'
    )
    keys = [line.split("\t") for line in host.text(control, read).splitlines()]
    bindings = {hmac.digest(pair[0].encode(), pair[1].encode(), "sha256").hex() for pair in keys if len(pair) == 2}
    volume = shlex.quote(f"launchplane-production-state-{product}")
    found = host.text(bot, f"docker volume inspect --format '{{{{json .Labels}}}}' {volume} 2>/dev/null || echo null")
    labels: dict[str, object] = json.loads(found) or {}
    if labels.get(STATE_LABEL) != product or labels.get(BINDING_LABEL) not in bindings:
        raise Refused(
            f"Guest {bot} holds no production state of {product} bound to the keys in {where.parent} on guest {control}. "
            "Nothing was changed. Check the product, the folder and both guests."
        )


# The production settings and the outside-writer folder are set aside, so no later attempt reads the bot's keys. A
# start already past reading them meets the fence: the bot's container checks for it before it connects. Only then is
# every running copy stopped, so none can connect once the writer runs again.
def return_to_writer(host: Host, arguments: argparse.Namespace) -> dict[str, object]:
    writer, control, bot = arguments.writer_guest, arguments.control_guest, arguments.bot_guest
    service = service_name(host, writer, arguments.service)
    writer_state_folder(host, writer, service)
    folder, product = arguments.folder.rstrip("/"), arguments.product
    require_same_bot(host, control, bot, product, folder)
    stamp = int(time.time())
    paths = (folder, str(PurePosixPath(folder).parent / "production"))
    set_aside = [f"{path}.returned-{stamp}" for path in paths]
    for path, aside in zip(paths, set_aside, strict=True):
        host.inside(control, f"if test -e {shlex.quote(path)}; then mv -T {shlex.quote(path)} {shlex.quote(aside)}; fi")
    volume = shlex.quote(f"launchplane-production-state-{product}")
    found = f"$(docker volume inspect --format '{{{{.Mountpoint}}}}' {volume})"
    host.inside(
        bot,
        f'state="{found}"; fence=$(mktemp "$state/.return-XXXXXX"); '
        f'mv -Tf "$fence" "$state/{FENCE}" || {{ rm -f "$fence"; exit 1; }}',
    )
    check = f'fence="{found}/{FENCE}"; test -f "$fence" && test ! -L "$fence" && test -O "$fence" && echo fenced'
    if host.text(bot, check) != "fenced":
        raise Refused(f"The fence is not on {volume} on guest {bot}. The writer was not started.")
    labels = f"--filter label=launchplane.product={shlex.quote(product)} --filter label=launchplane.lane=production"
    if running := host.text(bot, f"docker ps -q {labels}").split():
        host.inside(bot, f"docker stop {shlex.join(running)} >/dev/null")
    if still := host.text(bot, f"docker ps -q {labels}"):
        raise Refused(f"A production bot of {product} still runs on its host ({still}). The writer was not started.")
    if host.text(bot, check) != "fenced":
        raise Refused(f"The fence is no longer on {volume} on guest {bot}. The writer was not started.")
    kept = keep_production_state(host, bot, volume, Path(arguments.keep_in) / f"{product}-production-state-{stamp}.tar")
    began = host.clock()
    host.inside(writer, f"docker service scale --detach {shlex.quote(service)}=1 >/dev/null")
    host.until(lambda: is_writer_running(host, writer, service), START_SECONDS, f"{service} did not start again.")
    running = host.clock()
    host.until(
        lambda: is_writer_online(host, writer, service),
        ONLINE_SECONDS,
        f"{service} runs again but shows no recent Discord acknowledgement after {ONLINE_SECONDS} seconds. The new bot "
        f"stays stopped and fenced. Read the writer's log with docker service logs {service} on guest {writer}.",
    )
    return {
        "folder_set_aside": set_aside,
        "kept": kept,
        "writer_running_s": round(running - began, 2),
        "writer_online_s": round(host.clock() - began, 2),
    }


def keep_production_state(host: Host, bot: str, volume: str, kept: Path) -> str:
    found = host.text(bot, f"docker volume inspect --format '{{{{.Mountpoint}}}}' {volume}")
    archive = host.inside(bot, f"tar --numeric-owner -C {shlex.quote(found)} -cf - .")
    with os.fdopen(os.open(kept, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(archive)
    return str(kept)


def numeric_owner(text: str) -> str:
    if not re.fullmatch(r"[0-9]+:[0-9]+", text):
        raise argparse.ArgumentTypeError("Give the worker's owner as numbers, UID:GID.")
    return text


def product_name(text: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", text):
        raise argparse.ArgumentTypeError("Give the product's Launchplane name.")
    return text


def parsed(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hand a bot over from its outside writer, or return to it.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("hand-over", "return"):
        command = commands.add_parser(name)
        command.add_argument("--writer-guest", required=True, help="Proxmox ID of the outside writer's guest")
        command.add_argument("--service", required=True, help="the writer's Docker Swarm service")
        command.add_argument("--control-guest", required=True, help="Proxmox ID of the Launchplane control guest")
        command.add_argument("--folder", required=True, help="the outside-writer folder inside the control guest")
        command.add_argument("--bot-guest", required=True, help="Proxmox ID of the bot's production guest")
        command.add_argument("--product", required=True, type=product_name)
    over = commands.choices["hand-over"]
    over.add_argument("--state", required=True, help="the writer's state folder inside its guest")
    over.add_argument("--deploys-held", action="store_true", help="every deployment that could restart the writer is held")
    over.add_argument("--worker-owner", default=WORKER_OWNER, type=numeric_owner)
    back = commands.choices["return"]
    back.add_argument("--keep-in", default="/root", help="where the production state volume's files are kept on this host")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parsed(sys.argv[1:] if argv is None else argv)
    if os.geteuid() != 0:
        sys.stderr.write("Run as root on the Proxmox host.\n")
        return 2
    try:
        answer = (hand_over if arguments.command == "hand-over" else return_to_writer)(Host(), arguments)
    except Refused as error:
        sys.stderr.write(f"{error}\n")
        return 1
    sys.stdout.write(f"{json.dumps(answer)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
