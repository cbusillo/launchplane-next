import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

HOST_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
TRUST_CONTAINER = "launchplane-host-trust"
TRUST_INBOX = Path("/var/lib/launchplane-host-trust")
TRUST_BUNDLE = Path("/etc/docker/tls/ca.pem")
CONTROL = Path("/opt/launchplane-odoo/deploy/odoo")
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
CHECK_SECONDS = 8
APPLY_SECONDS = 35
CLIENT_DAYS = 30
RENEW_BEFORE = timedelta(days=10)
ACTION_WINDOW = timedelta(hours=2)
HOSTS_QUERY = "SELECT name, address FROM launchplane_host ORDER BY name"
PROBE = """
import hashlib
import sys
from contextlib import closing
from pathlib import Path
from launchplane.container_host import ContainerHost

address, directory, expected = sys.argv[1:]
path = Path(directory)
actual = hashlib.sha256(path.joinpath("cert.pem").read_bytes()).hexdigest()
with closing(ContainerHost.connect(address, path).client) as client:
    raise SystemExit(0 if actual == expected and client.ping() else 1)
"""


class RenewalFailed(Exception):
    pass


def run(*args: str, data: bytes | None = None, seconds: int = CHECK_SECONDS) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, input=data or b"", capture_output=True, timeout=seconds, check=False)  # noqa: S603


def checked(*args: str, why: str, data: bytes | None = None, seconds: int = CHECK_SECONDS) -> bytes:
    try:
        answer = run(*args, data=data, seconds=seconds)
    except subprocess.TimeoutExpired as error:
        raise RenewalFailed(why) from error
    if answer.returncode:
        raise RenewalFailed(why)
    return answer.stdout


def atomic(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.new")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fchmod(handle.fileno(), 0o644)
        os.fsync(handle.fileno())
    temporary.replace(path)
    sync_directory(path.parent)


def sync_directory(path: Path) -> None:
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def current_time() -> datetime:
    return datetime.now(UTC)


def expires(credential: Path) -> datetime:
    answer = checked(
        "openssl",
        "x509",
        "-in",
        str(credential / "cert.pem"),
        "-noout",
        "-enddate",
        why="The current certificate could not be read.",
    )
    return datetime.strptime(answer.decode().strip().removeprefix("notAfter="), "%b %d %H:%M:%S %Y GMT").replace(tzinfo=UTC)


def mint(credential: Path, server_ca: Path, name: str, days: int) -> None:
    subject = f"/CN=launchplane-{name}"
    with TemporaryDirectory(dir=credential.parent) as staging:
        staged = Path(staging)
        why = "Issuing the replacement certificate failed."
        checked(
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-days",
            str(days + 1),
            "-subj",
            f"{subject}-issuer",
            "-addext",
            "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-keyout",
            str(staged / "issuer-key.pem"),
            "-out",
            str(staged / "issuer.pem"),
            why=why,
        )
        checked(
            "openssl",
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-subj",
            subject,
            "-keyout",
            str(staged / "key.pem"),
            "-out",
            str(staged / "client.csr"),
            why=why,
        )
        extensions = staged / "extensions"
        extensions.write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=clientAuth\n"
        )
        checked(
            "openssl",
            "x509",
            "-req",
            "-in",
            str(staged / "client.csr"),
            "-days",
            str(days),
            "-CA",
            str(staged / "issuer.pem"),
            "-CAkey",
            str(staged / "issuer-key.pem"),
            "-CAcreateserial",
            "-extfile",
            str(extensions),
            "-out",
            str(staged / "cert.pem"),
            why=why,
        )
        (staged / "ca.pem").write_bytes(server_ca.read_bytes())
        credential.mkdir(mode=0o755)
        credential.chmod(0o755)
        owner = credential.parent.parent.stat()
        for name in ("ca.pem", "key.pem", "cert.pem", "issuer.pem"):
            target = credential / name
            (staged / name).replace(target)
            os.chown(target, owner.st_uid, owner.st_gid)
            target.chmod(0o400 if name == "key.pem" else 0o444)
            with target.open("rb") as handle:
                os.fsync(handle.fileno())
        sync_directory(credential)
        sync_directory(credential.parent)


def remote(address: str, credential: Path) -> tuple[str, ...]:
    return (
        "docker",
        "--host",
        address,
        "--tlsverify",
        "--tlscacert",
        str(credential / "ca.pem"),
        "--tlscert",
        str(credential / "cert.pem"),
        "--tlskey",
        str(credential / "key.pem"),
    )


def ping(address: str, credential: Path) -> subprocess.CompletedProcess[bytes]:
    try:
        return run(*remote(address, credential), "info", "--format", "{{.LiveRestoreEnabled}}")
    except subprocess.TimeoutExpired as error:
        raise RenewalFailed("Docker did not answer the certificate check.") from error


def check_live_restore(address: str, credential: Path) -> None:
    answer = ping(address, credential)
    if answer.returncode:
        raise RenewalFailed("Docker refused the current credential or is unreachable.")
    if answer.stdout.strip() != b"true":
        raise RenewalFailed("Docker live restore is off. Enable it before renewing this host.")


def stage_trust(address: str, using: Path, *trusted: Path) -> None:
    check_live_restore(address, using)
    bundle = b"".join((each / "issuer.pem").read_bytes() for each in trusted)
    shell = "umask 077; cat > /inbox/managed.new && mv -f /inbox/managed.new /inbox/managed.pem"
    checked(
        *remote(address, using),
        "exec",
        "-i",
        TRUST_CONTAINER,
        "sh",
        "-ec",
        shell,
        data=bundle,
        why="Could not stage the Docker client trust bundle.",
    )


def accepts(address: str, credential: Path) -> bool:
    return ping(address, credential).returncode == 0


def proves_retired(address: str, credential: Path) -> bool:
    answer = ping(address, credential)
    rejected = (b"certificate required", b"bad certificate", b"unknown certificate authority")
    return answer.returncode != 0 and any(reason in answer.stderr.lower() for reason in rejected)


def wait_until(why: str, check: Callable[[], bool]) -> None:
    until = time.monotonic() + APPLY_SECONDS
    while time.monotonic() < until:
        try:
            if check():
                return
        except RenewalFailed:
            time.sleep(1)
            continue
        time.sleep(1)
    raise RenewalFailed(why)


def roles() -> list[str]:
    if (CONTROL / "self-state/gate/routes").is_dir():
        web = checked("python3", "self/host.py", "--active", why="Could not identify the serving Odoo roles.").decode().strip()
        return [web, web.replace("lp-web-", "lp-worker-", 1)]
    names: list[str] = []
    for service, role in (("odoo", "web"), ("worker", "executor")):
        rows = checked(*DOCKER, "compose", "ps", "-q", service, why=f"Could not identify the running Odoo {role}.").splitlines()
        if len(rows) != 1:
            raise RenewalFailed(f"The Odoo {role} is unavailable. Both roles must be proved before retiring a key.")
        names.append(rows[0].decode())
    return names


def prove_roles(address: str, root: Path, credential: Path) -> None:
    expected = hashlib.sha256((credential / "cert.pem").read_bytes()).hexdigest()
    mounted = f"/run/launchplane/tls/hosts/{root.name}/current"
    for role, container in zip(("web", "executor"), roles(), strict=True):
        checked(
            *DOCKER,
            "exec",
            container,
            "/venv/bin/python",
            "-c",
            PROBE,
            address,
            mounted,
            expected,
            why=f"The Odoo {role} could not read and connect with the replacement certificate.",
        )


def generation_link(root: Path, new: Path) -> None:
    link = root / ".current.new"
    link.unlink(missing_ok=True)
    link.symlink_to(new.relative_to(root))
    link.replace(root / "current")
    sync_directory(root)


def replacement(root: Path, old: Path) -> tuple[Path, Path]:
    record = root / "pending"
    if record.is_file():
        old_name, new_name = record.read_text().split()
        directory = root / "generations"
        if not all(re.fullmatch(r"[0-9a-f]{32}", name) for name in (old_name, new_name)):
            raise RenewalFailed("The pending certificate handoff is invalid.")
        return directory / old_name, directory / new_name
    new = root / "generations" / uuid4().hex
    mint(new, old / "ca.pem", root.name, CLIENT_DAYS)
    atomic(record, f"{old.name} {new.name}\n".encode())
    return old, new


def renew(address: str, root: Path) -> None:
    active = (root / "current").resolve(strict=True)
    if not (root / "pending").is_file():
        now = current_time()
        until = expires(active)
        if until > now + RENEW_BEFORE:
            return
        check_live_restore(address, active)
    old, new = replacement(root, active)
    if active == old:
        check_live_restore(address, old)
        stage_trust(address, old, old, new)
        wait_until(
            "Docker did not accept the replacement while the old certificate was still usable.",
            lambda: accepts(address, old) and accepts(address, new),
        )
        generation_link(root, new)
    try:
        prove_roles(address, root, new)
    except RenewalFailed:
        if accepts(address, old):
            generation_link(root, old)
        raise
    if not proves_retired(address, old):
        stage_trust(address, new, new)
        wait_until(
            "Docker did not refuse the previous certificate after rollover.",
            lambda: accepts(address, new) and proves_retired(address, old),
        )
    prove_roles(address, root, new)
    (root / "pending").unlink()
    sync_directory(root)
    (old / "key.pem").unlink(missing_ok=True)
    sys.stdout.write(f"{root.name}: web and executor proved the replacement. Docker refused the previous certificate.\n")


def attached() -> list[tuple[str, str]]:
    command = 'PGPASSWORD=$(cat "$POSTGRES_PASSWORD_FILE") exec psql -qAt -F "|" -U postgres -d launchplane_odoo -c "$1"'
    rows = checked(
        *DOCKER,
        "compose",
        "exec",
        "-T",
        "db",
        "sh",
        "-ec",
        command,
        "query",
        HOSTS_QUERY,
        why="Could not read attached hosts from control PostgreSQL.",
    )
    return [tuple(line.decode().split("|", 1)) for line in rows.splitlines()]  # pyright: ignore[reportReturnType]


def renew_attached() -> None:
    for name, address in attached():
        if not HOST_NAME.fullmatch(name):
            continue
        root = CONTROL / "tls" / "hosts" / name
        status = root / "renewal.json"
        try:
            if (root / "address").read_text().strip() != address:
                raise RenewalFailed("The private host address differs from the attached host.")
            if not activate_attachment(address, root):
                renew(address, root)
        except (OSError, RenewalFailed, ValueError) as failure:
            reason = str(failure) if isinstance(failure, RenewalFailed) else "The host's private renewal files could not be read."
            due = json.loads(status.read_text())["due"] if status.is_file() else (current_time() + ACTION_WINDOW).isoformat()
            atomic(status, json.dumps({"error": reason, "due": due}).encode())
            sys.stderr.write(f"{name}: {reason}\n")
        else:
            status.unlink(missing_ok=True)


def apply_trust() -> None:
    managed = (TRUST_INBOX / "managed.pem").read_bytes()
    base = (TRUST_INBOX / "base.pem").read_bytes()
    wanted = base + managed
    current = TRUST_BUNDLE.read_bytes()
    applied = TRUST_INBOX / "applied.pem"
    if wanted == current and applied.is_file() and wanted == applied.read_bytes():
        return
    info = checked(*DOCKER, "info", "--format", "{{.LiveRestoreEnabled}}", why="Docker is unreachable.")
    if info.strip() != b"true":
        raise RenewalFailed("Docker live restore is off. No trust changes were made.")
    checked("openssl", "crl2pkcs7", "-nocrl", "-certfile", "/dev/stdin", data=wanted, why="The trust bundle was invalid.")
    atomic(TRUST_BUNDLE, wanted)
    try:
        checked("systemctl", "restart", "docker", why="Docker did not load the replacement trust bundle.", seconds=APPLY_SECONDS)
    except RenewalFailed:
        atomic(TRUST_BUNDLE, applied.read_bytes() if applied.is_file() else current)
        checked(
            "systemctl",
            "restart",
            "docker",
            why="Docker did not reopen after restoring the working trust bundle.",
            seconds=APPLY_SECONDS,
        )
        raise
    atomic(applied, wanted)


def activate_attachment(address: str, root: Path) -> bool:
    generations = root / "generations"
    if generations.stat().st_mode & 0o005:
        return False
    active = (root / "current").resolve(strict=True)
    if not accepts(address, active):
        raise RenewalFailed("Docker has not accepted the prepared credential.")
    generations.chmod(0o755)
    try:
        prove_roles(address, root, active)
    except RenewalFailed:
        generations.chmod(0o700)
        raise
    return True


def prepare(name: str, address: str, storage: str, days: int) -> None:
    if not HOST_NAME.fullmatch(name) or not 1 <= days <= CLIENT_DAYS:
        raise RenewalFailed("Choose a valid prepared host name and certificate lifetime.")
    if any(attached_name == name for attached_name, _ in attached()):
        raise RenewalFailed("This host is already attached. Its trust is maintained by the renewal timer.")
    tls = CONTROL / "tls"
    hosts = tls / "hosts"
    hosts.mkdir(mode=0o755, exist_ok=True)
    hosts.chmod(0o755)
    root = hosts / name
    root.mkdir(mode=0o755, exist_ok=True)
    owner = tls.stat()
    os.chown(root, owner.st_uid, owner.st_gid)
    root.chmod(0o755)
    generations = root / "generations"
    generations.mkdir(mode=0o700, exist_ok=True)
    generations.chmod(0o700)
    if (root / "current").is_symlink():
        if (root / "address").read_text().strip() != address or (root / "storage").read_text().strip() != storage:
            raise RenewalFailed("The host name already refers to different prepared settings.")
    else:
        with TemporaryDirectory() as work:
            server_ca = Path(work) / "ca.pem"
            server_ca.write_bytes(sys.stdin.buffer.read())
            checked("openssl", "x509", "-noout", "-in", str(server_ca), why="The host's server CA is invalid.")
            candidate = generations / uuid4().hex
            mint(candidate, server_ca, name, days)
            atomic(root / "address", address.encode())
            atomic(root / "storage", storage.encode())
            generation_link(root, candidate)
    sys.stdout.buffer.write((root / "current" / "issuer.pem").read_bytes())


def main() -> None:
    if sys.argv[1:] == ["apply"]:
        apply_trust()
        return
    if sys.argv[1:] == ["renew"]:
        os.chdir(CONTROL)
        renew_attached()
        return
    if len(sys.argv) == 6 and sys.argv[1] == "prepare":
        name, address, storage, days = sys.argv[2:]
        prepare(name, address, storage, int(days))
        return
    raise RenewalFailed("Use prepare or renew on control, or apply on scratch.")


if __name__ == "__main__":
    try:
        main()
    except RenewalFailed as cli_failure:
        sys.exit(str(cli_failure))
