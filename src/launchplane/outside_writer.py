# The host operator's two steps around a bot's first production release, when the bot moves off a writer that runs
# outside Launchplane as a Docker Swarm service in its own guest. Run as root on the Proxmox host that holds the writer's
# guest, the Launchplane control guest and the bot's production guest, with `python3 -I`. It uses the standard library
# only, so it runs from a plain copy of this file.
#
# hand-over: after Launchplane's ready notice, retire the writer and give Launchplane its final state.
# return:    after a first release that did not resume, put the writer back. Never while the release can still start.
import argparse
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath

STOP_SECONDS = 150
START_SECONDS = 240
# The Launchplane worker reads the stopped folder as this user.
WORKER_OWNER = "1000:1000"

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


# Stopped means Swarm wants no copy, runs no task and the guest runs no container of the service. Each read names the
# service exactly: Docker's name filter also matches longer names.
def writer_copies(host: Host, guest: str, service: str) -> tuple[str, int, int]:
    quoted = shlex.quote(service)
    desired, tasks, containers = host.text(
        guest,
        f"docker service inspect --format '{{{{.Spec.Mode.Replicated.Replicas}}}}' {quoted}; "
        f"docker service ps --filter desired-state=running --quiet {quoted} | wc -l; "
        f"docker ps -q --filter label=com.docker.swarm.service.name={quoted} | wc -l",
    ).split()
    return desired, int(tasks), int(containers)


def is_writer_stopped(host: Host, guest: str, service: str) -> bool:
    return writer_copies(host, guest, service) == ("0", 0, 0)


def is_writer_running(host: Host, guest: str, service: str) -> bool:
    return writer_copies(host, guest, service) == ("1", 1, 1)


def snapshot_files(host: Host, guest: str, state: str, snapshot: str) -> dict[str, str]:
    host.run(["pct", "snapshot", guest, snapshot, "--description", f"Final state of {state} before the hand-over."], None)
    source, target = host.text(guest, f"findmnt -n -T {shlex.quote(state)} -o SOURCE,TARGET").split()
    mountpoint = host.run(["zfs", "get", "-H", "-o", "value", "mountpoint", source], None).decode().strip()
    root = Path(mountpoint) / ".zfs" / "snapshot" / snapshot / PurePosixPath(state).relative_to(target)
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


def archive_files(archive: bytes) -> dict[str, str]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as members:
        return {
            str(PurePosixPath(member.name)): hashlib.sha256(data.read()).hexdigest()
            for member in members
            if member.isfile() and (data := members.extractfile(member))
        }


# The bot takes the state folder's owner as its own user, so it needs that folder, every folder above each file, and
# each file to belong to that owner with the owner's read and write permission.
def why_not_writable(archive: bytes) -> str | None:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as members:
        found = {PurePosixPath(member.name): member for member in members}
    root = found.get(PurePosixPath("."))
    if root is None or not root.isdir():
        return "The state must include its folder itself, named '.'."
    if any(not (parent in found and found[parent].isdir()) for path in found for parent in path.parents):
        return "The state must include every folder that holds a file."
    if root.uid == 0 or any(member.uid != root.uid for member in found.values()):
        return "Every file must belong to the state folder's owner, which cannot be root."
    if not all(is_owner_writable(member) for member in found.values()):
        return "Every file must keep its owner's read and write permission."
    return None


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
    writer, service, state, control = arguments.writer_guest, arguments.service, arguments.state, arguments.control_guest
    folder = arguments.folder.rstrip("/")
    if host.text(control, f"test -d {shlex.quote(folder)} && test ! -e {shlex.quote(folder)}/stopped && echo ready") != "ready":
        raise Refused(f"{folder} must exist on the control guest without a stopped folder. Wait for the ready notice.")
    began = host.clock()
    host.inside(writer, f"docker service scale --detach {shlex.quote(service)}=0 >/dev/null")
    host.until(lambda: is_writer_stopped(host, writer, service), STOP_SECONDS, f"{service} did not stop. Nothing was handed over.")
    stopped = host.clock()
    snapshot = f"lp-handover-{int(time.time())}"
    final = snapshot_files(host, writer, state, snapshot)
    archive = host.inside(writer, f"tar --numeric-owner -C {shlex.quote(state)} -cf - .")
    if archive_files(archive) != final:
        raise Refused(f"The stopped state does not match snapshot {snapshot}. Check that {service} stayed stopped.")
    if why := why_not_writable(archive):
        raise Refused(f"{why} Fix the owners in {state} on the stopped writer, then run hand-over again.")
    incoming = f"{folder}/.incoming"
    owner, group = arguments.worker_owner.split(":")
    host.inside(
        control, f"umask 077; rm -rf {shlex.quote(incoming)}; install -d -m 700 -o {owner} -g {group} {shlex.quote(incoming)}"
    )
    for name, content in (("state.tar", archive), ("SHA256SUMS", manifest_text(final))):
        path = shlex.quote(f"{incoming}/{name}")
        host.inside(control, f"umask 077; cat > {path} && chown {owner}:{group} {path}", content)
    host.inside(control, f"mv -T {shlex.quote(incoming)} {shlex.quote(folder)}/stopped")
    return {
        "writer_stopped_s": round(stopped - began, 2),
        "handed_over_s": round(host.clock() - began, 2),
        "snapshot": snapshot,
        "files": len(final),
    }


# The folder is set aside first: a bot's first release never starts without it, so no attempt can start once it is gone.
def return_to_writer(host: Host, arguments: argparse.Namespace) -> dict[str, object]:
    writer, service, control, bot = arguments.writer_guest, arguments.service, arguments.control_guest, arguments.bot_guest
    folder, product = arguments.folder.rstrip("/"), arguments.product
    stamp = int(time.time())
    set_aside = f"{folder}.returned-{stamp}"
    host.inside(control, f"if test -e {shlex.quote(folder)}; then mv -T {shlex.quote(folder)} {shlex.quote(set_aside)}; fi")
    labels = f"--filter label=launchplane.product={shlex.quote(product)} --filter label=launchplane.lane=production"
    if running := host.text(bot, f"docker ps -q {labels}"):
        raise Refused(f"A production bot of {product} still runs ({running}). Nothing was started. Wait for its request to end.")
    kept = keep_production_state(host, bot, product, Path(arguments.keep_in) / f"{product}-production-state-{stamp}.tar")
    began = host.clock()
    host.inside(writer, f"docker service scale --detach {shlex.quote(service)}=1 >/dev/null")
    host.until(lambda: is_writer_running(host, writer, service), START_SECONDS, f"{service} did not start again.")
    return {"folder_set_aside": set_aside, "kept": kept, "writer_running_s": round(host.clock() - began, 2)}


def keep_production_state(host: Host, bot: str, product: str, kept: Path) -> str | None:
    volume = shlex.quote(f"launchplane-production-state-{product}")
    found = host.text(bot, f"docker volume inspect --format '{{{{.Mountpoint}}}}' {volume} 2>/dev/null || true")
    if not found:
        return None
    archive = host.inside(bot, f"tar --numeric-owner -C {shlex.quote(found)} -cf - .")
    kept.write_bytes(archive)
    kept.chmod(0o600)
    return str(kept)


def parsed(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hand a bot over from its outside writer, or return to it.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("hand-over", "return"):
        command = commands.add_parser(name)
        command.add_argument("--writer-guest", required=True, help="Proxmox ID of the outside writer's guest")
        command.add_argument("--service", required=True, help="the writer's Docker Swarm service")
        command.add_argument("--control-guest", required=True, help="Proxmox ID of the Launchplane control guest")
        command.add_argument("--folder", required=True, help="the outside-writer folder inside the control guest")
    over = commands.choices["hand-over"]
    over.add_argument("--state", required=True, help="the writer's state folder inside its guest")
    over.add_argument("--deploys-held", action="store_true", help="every deployment that could restart the writer is held")
    over.add_argument("--worker-owner", default=WORKER_OWNER)
    back = commands.choices["return"]
    back.add_argument("--bot-guest", required=True, help="Proxmox ID of the bot's production guest")
    back.add_argument("--product", required=True)
    back.add_argument("--keep-in", default="/root", help="where the production state volume's files are kept on this host")
    return parser.parse_args(argv)


def main(argv: Sequence[str] = sys.argv[1:]) -> int:
    arguments = parsed(argv)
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
