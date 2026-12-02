import fcntl
import hashlib
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

HOST_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
TRUST_CONTAINER = "launchplane-docker-tls-handoff"
TRUST_INBOX = Path("/var/lib/launchplane-docker-tls")
API_TLS = Path("/etc/launchplane-docker-tls")
TRUST_BUNDLE = API_TLS / "ca.pem"
DESIRED = "desired.json"
OBSERVED = "observed.json"
REVOCATIONS = "revocations.pem"
RETIRED_SERVERS = "retired-servers.json"
POLICY = API_TLS / "haproxy.cfg"
POLICY_MARK = b"__LAUNCHPLANE_POLICY__"
POLICY_DECLARATION = re.compile(rb"(?m)^[ \t]+set-var proc\.launchplane_policy str\(([a-f0-9]{64})\)$")
MASTER_SOCKET = "/run/launchplane-docker-tls/master.sock"
NATIVE_OVERRIDE = Path("/etc/systemd/system/docker.service.d/launchplane-tls.conf")
SERVER_TLS = API_TLS / "server"
CERTIFICATE = re.compile(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL)
GENERATION = re.compile(r"[0-9a-f]{32}")
CONTROL = Path("/opt/launchplane-odoo/deploy/odoo")
EXECUTOR_MOUNT = Path("/run/launchplane/executor-tls")
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
CHECK_SECONDS = 8
APPLY_SECONDS = 35
HANDOFF_SECONDS = 120
SERVER_RETRY = timedelta(minutes=30)
CLIENT_DAYS = 30
SERVER_DAYS = 30
ISSUER_EXTRA_DAYS = 1
ACTION_WINDOW = timedelta(hours=2)
HOSTS_QUERY = "SELECT name, address FROM launchplane_host ORDER BY name"
PROBE = """
import hashlib
import sys
from contextlib import closing
from pathlib import Path
from launchplane.container_host import ContainerHost
from launchplane.host_tls import server_certificate

address, directory, expected, server_digest, role = sys.argv[1:]
path = Path(directory)
executor = role == "executor"
certificate = path / ("executor.pem" if executor else "cert.pem")
actual = hashlib.sha256(certificate.read_bytes()).hexdigest()
if server_digest and server_certificate(address, path).digest != server_digest:
    raise SystemExit(1)
with closing(ContainerHost.connect(address, path, role=role).client) as client:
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
    return certificate_expiry(credential / "cert.pem")


def certificate_expiry(certificate: Path) -> datetime:
    answer = checked(
        "openssl",
        "x509",
        "-in",
        str(certificate),
        "-noout",
        "-enddate",
        why="The current certificate could not be read.",
    )
    return datetime.strptime(answer.decode().strip().removeprefix("notAfter="), "%b %d %H:%M:%S %Y GMT").replace(tzinfo=UTC)


def make_issuer(directory: Path, subject: str, days: int) -> None:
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
        str(days),
        "-subj",
        subject,
        "-addext",
        "basicConstraints=critical,CA:TRUE,pathlen:0",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
        "-addext",
        "subjectKeyIdentifier=hash",
        "-keyout",
        str(directory / "issuer-key.pem"),
        "-out",
        str(directory / "issuer.pem"),
        why="Creating a Docker certificate issuer failed.",
    )


def sign_leaf(directory: Path, issuer: Path, subject: str, days: int, usage: str) -> None:
    why = "Issuing the replacement Docker certificate failed."
    now = current_time()
    until = min(now + timedelta(days=days), certificate_expiry(issuer / "issuer.pem"))
    if until <= now:
        raise RenewalFailed("The Docker certificate issuer has expired.")
    request = directory / "leaf.csr"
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
        str(directory / "key.pem"),
        "-out",
        str(request),
        why=why,
    )
    extensions = directory / "extensions"
    extensions.write_text(
        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
        f"subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\nextendedKeyUsage={usage}\n"
    )
    checked(
        "openssl",
        "x509",
        "-req",
        "-in",
        str(request),
        "-not_after",
        until.strftime("%Y%m%d%H%M%SZ"),
        "-CA",
        str(issuer / "issuer.pem"),
        "-CAkey",
        str(issuer / "issuer-key.pem"),
        "-CAcreateserial",
        "-extfile",
        str(extensions),
        "-out",
        str(directory / "cert.pem"),
        why=why,
    )


def mint(credential: Path, name: str, days: int) -> None:
    if credential.is_dir():
        return
    subject = f"/CN=launchplane-{name}"
    with TemporaryDirectory(dir=credential.parent) as staging:
        staged = Path(staging)
        make_issuer(staged, f"{subject}-issuer", days + ISSUER_EXTRA_DAYS)
        sign_leaf(staged, staged, subject + "/OU=web", days, "clientAuth")
        executor = staged / "executor"
        executor.mkdir(mode=0o700)
        sign_leaf(executor, staged, subject + "/OU=executor", days, "clientAuth")
        (executor / "cert.pem").replace(staged / "executor.pem")
        ready = staged / "ready"
        ready.mkdir(mode=0o755)
        ready.chmod(0o755)
        owner = credential.parent.parent.stat()
        for filename in ("key.pem", "cert.pem", "issuer.pem", "executor.pem"):
            target = ready / filename
            (staged / filename).replace(target)
            os.chown(target, owner.st_uid, owner.st_gid)
            target.chmod(0o400 if filename == "key.pem" else 0o444)
            sync_file(target)
        private = executor_key(credential)
        for directory in (private.parents[2], private.parents[1], private.parent):
            directory.mkdir(mode=0o755, exist_ok=True)
            directory.chmod(0o755)
        (executor / "key.pem").replace(private)
        os.chown(private, owner.st_uid, owner.st_gid)
        private.chmod(0o400)
        sync_file(private)
        sync_directory(private.parent)
        (ready / "executor-key.pem").symlink_to(EXECUTOR_MOUNT / name / credential.name / "key.pem")
        (ready / "ca.pem").symlink_to("../../server-ca.pem")
        sync_directory(ready)
        ready.replace(credential)
        sync_directory(credential.parent)


def sync_file(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def executor_key(credential: Path) -> Path:
    selected = credential.resolve()
    return CONTROL / "executor-tls" / selected.parent.parent.name / selected.name / "key.pem"


def remote(address: str, credential: Path) -> tuple[str, ...]:
    return (
        "docker",
        "--host",
        address,
        "--tlsverify",
        "--tlscacert",
        str(credential / "ca.pem"),
        "--tlscert",
        str(credential / "executor.pem"),
        "--tlskey",
        str(executor_key(credential)),
    )


def ping(address: str, credential: Path) -> subprocess.CompletedProcess[bytes]:
    try:
        return run(*remote(address, credential), "info", "--format", "{{.LiveRestoreEnabled}}")
    except subprocess.TimeoutExpired as error:
        raise RenewalFailed("Docker did not answer the certificate check.") from error


def accepts(address: str, credential: Path) -> bool:
    return ping(address, credential).returncode == 0


def proves_retired(address: str, credential: Path) -> bool:
    answer = ping(address, credential)
    rejected = (b"certificate required", b"bad certificate", b"unknown certificate authority")
    return answer.returncode != 0 and any(reason in answer.stderr.lower() for reason in rejected)


def wait_until(why: str, check: Callable[[], bool]) -> None:
    until = time.monotonic() + HANDOFF_SECONDS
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
        source = CONTROL.parents[1] / "src"
        web = (
            checked(
                "env",
                f"PYTHONPATH={source}",
                "python3",
                "self/host.py",
                "--active",
                why="Could not identify the serving Odoo roles.",
            )
            .decode()
            .strip()
        )
        return [web, web.replace("lp-web-", "lp-worker-", 1)]
    names: list[str] = []
    for service, role in (("odoo", "web"), ("worker", "executor")):
        rows = checked(*DOCKER, "compose", "ps", "-q", service, why=f"Could not identify the running Odoo {role}.").splitlines()
        if len(rows) != 1:
            raise RenewalFailed(f"The Odoo {role} is unavailable. Both roles must be proved before retiring a key.")
        names.append(rows[0].decode())
    return names


def prove_roles(address: str, root: Path, credential: Path, server_digest: str = "") -> None:
    mounted = f"/run/launchplane/tls/hosts/{root.name}/current"
    for role, container in zip(("web", "executor"), roles(), strict=True):
        certificate = credential / ("executor.pem" if role == "executor" else "cert.pem")
        expected = hashlib.sha256(certificate.read_bytes()).hexdigest()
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
            server_digest,
            role,
            why=f"The Odoo {role} could not connect with the {'server' if server_digest else 'client'} certificate.",
        )


def generation_link(root: Path, new: Path) -> None:
    link = root / ".current.new"
    link.unlink(missing_ok=True)
    link.symlink_to(new.relative_to(root))
    link.replace(root / "current")
    sync_directory(root)


def scratch_file(address: str, using: Path, file: str) -> bytes:
    shell = 'if test -f "/inbox/$1"; then cat "/inbox/$1"; fi'
    return checked(
        *remote(address, using),
        "exec",
        TRUST_CONTAINER,
        "sh",
        "-ec",
        shell,
        "tls",
        file,
        why="Could not read the server certificate handoff on scratch.",
    )


def stage_file(address: str, using: Path, file: str, value: bytes) -> None:
    shell = """
umask 077
file=$(mktemp /inbox/.proposal.XXXXXX)
trap 'rm -f "$file"' EXIT
cat > "$file"
printf '%s  %s\\n' "$2" "$file" | sha256sum -c - >/dev/null
mv -f "$file" "/inbox/$1"
"""
    checked(
        *remote(address, using),
        "exec",
        "-i",
        TRUST_CONTAINER,
        "sh",
        "-ec",
        shell,
        "tls",
        file,
        hashlib.sha256(value).hexdigest(),
        data=value,
        why="Could not stage the complete certificate handoff on scratch.",
    )


@dataclass(frozen=True)
class Desired:
    client: str
    server: str
    client_next: str = ""
    server_next: str = ""
    trial_until: str = ""
    retired_clients: tuple[str, ...] = ()
    retired_servers: tuple[str, ...] = ()
    revoked: str = ""
    version: int = 0


@dataclass(frozen=True)
class ListenerGoal:
    clients: str
    retired: str
    server: str
    candidate: str = ""
    trial_until: str = ""
    retired_servers: tuple[str, ...] = ()

    def serving(self) -> str:
        if self.candidate and self.trial_until and current_time() < datetime.fromisoformat(self.trial_until):
            return self.candidate
        return self.server


@dataclass(frozen=True)
class ServerReading:
    generation: str
    digest: str
    issuer: str


@dataclass(frozen=True)
class ListenerReading:
    server: ServerReading
    offer: ServerReading | None
    clients: set[str]


def observed(address: str, using: Path) -> ListenerReading:
    raw = scratch_file(address, using, OBSERVED)
    if not raw:
        raise RenewalFailed("Scratch has yet to read its running Docker listener.")
    data = json.loads(raw)
    offer = data["offer"]
    return ListenerReading(ServerReading(**data["server"]), ServerReading(**offer) if offer else None, set(data["clients"]))


def generation(root: Path, name: str) -> Path:
    if not GENERATION.fullmatch(name):
        raise RenewalFailed("The Docker certificate generation is invalid.")
    return root / "generations" / name


def client_bundle(root: Path, *names: str) -> bytes:
    return b"".join((generation(root, name) / "issuer.pem").read_bytes() for name in names if name)


def save_desired(root: Path, expected: Desired, change: Callable[[Desired], Desired]) -> Desired:
    with (root / "desired.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / DESIRED
        current = decode_desired(path.read_bytes()) if path.is_file() else None
        base = current if current is not None and current.version != expected.version else expected
        changed = change(base)
        revoked = issuers(base.revoked.encode()) | issuers(changed.revoked.encode())
        changed = replace(changed, revoked=b"".join(revoked.values()).decode())
        if changed == current:
            return changed
        changed = replace(changed, version=base.version + 1)
        atomic(path, json.dumps(asdict(changed)).encode())
        return changed


def decode_desired(content: bytes) -> Desired:
    raw = json.loads(content)
    return Desired(**(raw | {"retired_clients": tuple(raw["retired_clients"]), "retired_servers": tuple(raw["retired_servers"])}))


def read_desired(address: str, root: Path) -> Desired:
    path = root / DESIRED
    if path.is_file():
        return decode_desired(path.read_bytes())
    active = (root / "current").resolve(strict=True)
    reading = observed(address, active)
    desired = Desired(client=active.name, server=reading.server.generation)
    legacy = root / "pending"
    if legacy.is_file():
        old, new = legacy.read_text().split()
        desired = replace(desired, client=old, client_next=new)
    desired = save_desired(root, desired, lambda base: base)
    legacy.unlink(missing_ok=True)
    return desired


def publish_desired(address: str, root: Path, desired: Desired) -> ListenerGoal:
    using = root / "current"
    goal = ListenerGoal(
        clients=client_bundle(root, desired.client, desired.client_next).decode(),
        retired=client_bundle(root, *desired.retired_clients).decode(),
        server=desired.server,
        candidate=desired.server_next,
        trial_until=desired.trial_until,
        retired_servers=desired.retired_servers,
    )
    proposal = json.dumps(asdict(goal)).encode()
    if scratch_file(address, using, DESIRED) != proposal:
        stage_file(address, using, DESIRED, proposal)
    return goal


def current_issuer_revoked(root: Path, desired: Desired) -> bool:
    current = (root / "current" / "issuer.pem").read_bytes()
    return bool(issuers(current).keys() & issuers(desired.revoked.encode()).keys())


def publish_revocations(address: str, root: Path, desired: Desired) -> None:
    if not desired.revoked:
        return
    with (root / "desired.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = decode_desired((root / DESIRED).read_bytes())
        using = root / "current"
        if current_issuer_revoked(root, current) and proves_retired(address, using):
            return
        revoked = current.revoked.encode()
        if scratch_file(address, using, REVOCATIONS) != revoked:
            stage_file(address, using, REVOCATIONS, revoked)


def confirm_revocations(address: str, root: Path, desired: Desired) -> None:
    publish_revocations(address, root, desired)
    if current_issuer_revoked(root, desired):
        raise RenewalFailed("The current Docker client issuer is revoked.")
    if desired.revoked:
        denied = issuer_fingerprints(desired.revoked.encode())
        wait_until(
            "Scratch has yet to refuse every revoked issuer.",
            lambda: denied.isdisjoint(live_issuer_ids(address, root / "current")),
        )


def live_issuer_ids(address: str, using: Path) -> set[str]:
    status = checked(
        *remote(address, using),
        "exec",
        TRUST_CONTAINER,
        "python3",
        "/inbox/host_access.py",
        "live-listener",
        why="Could not read the running Docker listener trust.",
    )
    return set(json.loads(status)["clients"])


def revoke_issuer(name: str, certificates: bytes) -> None:
    if os.geteuid() != 0 or not HOST_NAME.fullmatch(name):
        raise RenewalFailed("Name an attached host and revoke its issuer as the control administrator.")
    root = CONTROL / "tls" / "hosts" / name
    address = (root / "address").read_text().strip()
    desired = read_desired(address, root)
    revoked = b"".join(validate_bundle(certificates).values()).decode()
    desired = save_desired(root, desired, lambda base: replace(base, revoked=revoked))
    publish_revocations(address, root, desired)


def matched_client_trust(address: str, using: Path, goal: ListenerGoal) -> bool:
    running = observed(address, using).clients
    live = issuer_fingerprints(goal.clients.encode())
    retired = issuer_fingerprints(goal.retired.encode())
    return live <= running and not retired & running


def renew_client(address: str, root: Path) -> None:
    from launchplane.host_tls import RENEW_BEFORE

    desired = read_desired(address, root)
    old = generation(root, desired.client)
    if not desired.client_next and expires(old) <= current_time() + RENEW_BEFORE:
        desired = save_desired(root, desired, lambda base: replace(base, client_next=base.client_next or uuid4().hex))
    if desired.client_next:
        new = generation(root, desired.client_next)
        mint(new, root.name, CLIENT_DAYS)
        goal = publish_desired(address, root, desired)
        wait_until(
            "Scratch has not loaded both client issuers.", lambda: matched_client_trust(address, old, goal) and accepts(address, new)
        )
        generation_link(root, new)
        try:
            prove_roles(address, root, new)
        except RenewalFailed:
            if accepts(address, old):
                generation_link(root, old)
            raise
        desired = save_desired(
            root,
            desired,
            lambda base: replace(base, client=new.name, client_next="", retired_clients=(*base.retired_clients, old.name)),
        )
    goal = publish_desired(address, root, desired)
    active = generation(root, desired.client)
    wait_until(
        "Scratch still trusts a retired client issuer or has not loaded the current issuer.",
        lambda: matched_client_trust(address, active, goal),
    )
    prove_roles(address, root, active)
    for name in desired.retired_clients:
        previous = generation(root, name)
        if executor_key(previous).is_file():
            wait_until("Docker still accepts a retired client credential.", lambda prior=previous: proves_retired(address, prior))
        (previous / "key.pem").unlink(missing_ok=True)
        executor_key(previous).unlink(missing_ok=True)


def serving_server(address: str, using: Path, digest: str) -> bool:
    from launchplane.host_tls import server_certificate

    try:
        return server_certificate(address, using).digest == digest
    except (OSError, ValueError) as _:
        return False


def renewal_offer(address: str, using: Path, name: str) -> ServerReading:
    def offered() -> bool:
        candidate = observed(address, using).offer
        return candidate is not None and candidate.generation == name

    wait_until("Scratch did not prepare the desired server generation.", offered)
    offer = observed(address, using).offer
    if offer is None or offer.generation != name:
        raise RenewalFailed("Scratch changed the prepared server generation.")
    validate_bundle(offer.issuer.encode())
    return offer


def confirm_server(address: str, root: Path, desired: Desired) -> None:
    using = root / "current"
    publish_desired(address, root, desired)

    def settled() -> bool:
        active = observed(address, using).server
        return active.generation == desired.server and serving_server(address, using, active.digest)

    wait_until("Scratch is not serving the authorized server generation.", settled)
    server = observed(address, using).server
    prove_roles(address, root, using, server.digest)
    ca = root / "server-ca.pem"
    if ca.read_text() != server.issuer:
        atomic(ca, server.issuer.encode())


def renew_server(address: str, root: Path) -> None:
    from launchplane.host_tls import RENEW_BEFORE, server_certificate

    using = root / "current"
    desired = read_desired(address, root)
    if not desired.server_next:
        confirm_server(address, root, desired)
        if server_certificate(address, using).expires > current_time() + RENEW_BEFORE:
            return
        desired = save_desired(root, desired, lambda base: replace(base, server_next=base.server_next or uuid4().hex))
    if desired.trial_until and current_time() >= datetime.fromisoformat(desired.trial_until):
        if current_time() < datetime.fromisoformat(desired.trial_until) + SERVER_RETRY:
            raise RenewalFailed("Scratch restored its previous server certificate. Its next attempt is delayed.")
        desired = save_desired(
            root,
            desired,
            lambda base: replace(
                base,
                server_next=uuid4().hex,
                trial_until="",
                retired_servers=(*base.retired_servers, base.server_next),
            ),
        )
    publish_desired(address, root, desired)
    offer = renewal_offer(address, using, desired.server_next)
    if not desired.trial_until:
        serving = server_certificate(address, using)
        first = ssl.DER_cert_to_PEM_cert(serving.issuer)
        atomic(root / "server-ca.pem", (first + offer.issuer).encode())
        deadline = current_time() + timedelta(seconds=HANDOFF_SECONDS)
        desired = save_desired(root, desired, lambda base: replace(base, trial_until=base.trial_until or deadline.isoformat()))
        publish_desired(address, root, desired)
    wait_until("Scratch is not serving the trial server certificate.", lambda: serving_server(address, using, offer.digest))
    prove_roles(address, root, using, offer.digest)
    if current_time() >= datetime.fromisoformat(desired.trial_until):
        raise RenewalFailed("The server trial ended before both control roles proved it.")
    desired = save_desired(
        root,
        desired,
        lambda base: replace(
            base,
            server=offer.generation,
            server_next="",
            trial_until="",
            retired_servers=(*base.retired_servers, base.server),
        ),
    )
    confirm_server(address, root, desired)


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
    with ThreadPoolExecutor(max_workers=4) as workers:
        for pending in [workers.submit(renew_host, name, address) for name, address in attached()]:
            pending.result()


def renew_host(name: str, address: str) -> None:
    if not HOST_NAME.fullmatch(name):
        return
    root = CONTROL / "tls" / "hosts" / name
    status = root / "renewal.json"
    started = current_time().isoformat()
    result = {"checked": started}
    try:
        if (root / "address").read_text().strip() != address:
            raise RenewalFailed("The private host address differs from the attached host.")
        activate_attachment(address, root)
        desired = read_desired(address, root)
        confirm_revocations(address, root, desired)
        renew_certificates(address, root)
        proved = (root / DESIRED).read_bytes()
        confirm_revocations(address, root, decode_desired(proved))
        result["desired"] = hashlib.sha256(proved).hexdigest()
        (root / "activation-proved").unlink(missing_ok=True)
    except (OSError, RenewalFailed, ValueError) as failure:
        reason = str(failure) if isinstance(failure, RenewalFailed) else "The host's private renewal files could not be read."
        prior: dict[str, str] = json.loads(status.read_text()) if status.is_file() else {}
        result |= {"error": reason, "due": prior.get("due") or (current_time() + ACTION_WINDOW).isoformat()}
        sys.stderr.write(f"{name}: {reason}\n")
    atomic(status, json.dumps(result).encode())


def renew_certificates(address: str, root: Path) -> None:
    failures: list[str] = []
    for renew in (renew_server, renew_client):
        try:
            renew(address, root)
        except RenewalFailed as error:
            failures.append(str(error))
    if failures:
        raise RenewalFailed(" ".join(failures))


def run_renewal() -> None:
    status = CONTROL / "tls" / "renewal-service.json"
    state = {"checked": current_time().isoformat(), "error": ""}
    atomic(status, json.dumps(state).encode())
    result = run("./upgrade-offline", "--guard", sys.executable, str(Path(__file__).resolve()), "renew-guarded", seconds=350)
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    if result.returncode:
        state["error"] = (
            "The control upgrade has paused certificate renewal."
            if b"Control upgrade" in result.stderr
            else "Certificate renewal could not read its control deployment."
        )
        atomic(status, json.dumps(state).encode())


def issuers(bundle: bytes) -> dict[bytes, bytes]:
    return {ssl.PEM_cert_to_DER_cert(item.decode()): item + b"\n" for item in CERTIFICATE.findall(bundle)}


def validate_bundle(bundle: bytes) -> dict[bytes, bytes]:
    parsed = issuers(bundle)
    if not parsed or CERTIFICATE.sub(b"", bundle).strip():
        raise RenewalFailed("The Docker trust proposal must contain a complete, nonempty certificate bundle.")
    checked("openssl", "crl2pkcs7", "-nocrl", "-certfile", "/dev/stdin", data=bundle, why="The Docker trust bundle is invalid.")
    return parsed


def reload_listener() -> None:
    checked(
        "systemctl",
        "reload-or-restart",
        "launchplane-docker-tls",
        why="The attached Docker API listener could not load the staged TLS files.",
        seconds=APPLY_SECONDS,
    )
    if running_policy() != saved_policy():
        raise RenewalFailed("HAProxy did not load the saved Docker access policy.")


def runtime(command: str) -> bytes:
    try:
        with socket.socket(socket.AF_UNIX) as stream:
            stream.settimeout(3)
            stream.connect(MASTER_SOCKET)
            stream.sendall(f"{command}\n".encode())
            stream.shutdown(socket.SHUT_WR)
            with stream.makefile("rb") as response:
                return response.read()
    except OSError as error:
        raise RenewalFailed("Could not read the running Docker API listener.") from error


def running_policy(process: str = "@1") -> str:
    answer = runtime(f"{process} get var proc.launchplane_policy")
    matched = re.search(rb"(?m)^proc\.launchplane_policy: type=str value=<([a-f0-9]{64})>$", answer)
    return matched[1].decode() if matched else ""


def saved_policy() -> str:
    config = POLICY.read_bytes()
    matched = POLICY_DECLARATION.search(config)
    if not matched:
        raise RenewalFailed("The saved Docker listener has no access policy fingerprint.")
    template = config[: matched.start(1)] + POLICY_MARK + config[matched.end(1) :]
    expected = hashlib.sha256(template).hexdigest()
    if expected.encode() != matched[1]:
        raise RenewalFailed("The saved Docker listener no longer matches its access policy fingerprint.")
    return expected


def render_policy(source: bytes) -> bytes:
    if source.count(POLICY_MARK) != 1:
        raise RenewalFailed("The Docker listener policy needs one fingerprint placeholder.")
    return source.replace(POLICY_MARK, hashlib.sha256(source).hexdigest().encode())


def stage_policy(source: bytes) -> None:
    config = render_policy(source)
    if POLICY.is_file() and POLICY.read_bytes() == config:
        return
    address = API_TLS / "address"
    if address.is_file():
        with TemporaryDirectory(dir=API_TLS) as directory:
            candidate = Path(directory) / "haproxy.cfg"
            candidate.write_bytes(config)
            checked(
                "env",
                address.read_text().strip(),
                "haproxy",
                "-c",
                "-q",
                "-f",
                str(candidate),
                why="The proposed Docker access policy is invalid.",
            )
    atomic(POLICY, config)


def draining_workers() -> set[int]:
    old = runtime("show proc").partition(b"# old workers\n")[2].partition(b"# programs")[0]
    return {int(columns[0]) for line in old.splitlines() if len(columns := line.split()) > 1 and columns[1] == b"worker"}


def terminate_worker(pid: int) -> None:
    if sys.platform != "linux":
        raise RenewalFailed("Docker listener revocation requires Linux process handles.")
    try:
        descriptor = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        if pid in draining_workers():
            signal.pidfd_send_signal(descriptor, signal.SIGTERM)
    except ProcessLookupError:
        return
    finally:
        os.close(descriptor)


def check_legacy_listener() -> None:
    listening = checked("ss", "-H", "-ltn", "sport", "=", ":2376", why="Could not check for the old Docker TLS listener.")
    if NATIVE_OVERRIDE.exists() or listening.strip():
        raise RenewalFailed("Scratch still uses native Docker TLS. Prepare a fresh scratch host before deploying.")


def deploy_listener() -> None:
    check_legacy_listener()
    check_server_identity()
    with (API_TLS / "trust.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stage_policy(sys.stdin.buffer.read())
        expected = saved_policy()
        if running_policy() != expected:
            reload_listener()
        for pid in draining_workers():
            if running_policy(f"@!{pid}") != expected:
                terminate_worker(pid)
        if running_policy() != expected:
            raise RenewalFailed("The Docker listener policy changed during deployment.")


def issuer_fingerprints(bundle: bytes) -> set[str]:
    return {hashlib.sha1(certificate, usedforsecurity=False).hexdigest().upper() for certificate in issuers(bundle)}


def running_issuers(process: str = "@1") -> set[str]:
    answer = runtime(f"{process} show ssl ca-file {TRUST_BUNDLE}")
    return {fingerprint.decode() for fingerprint in re.findall(rb"SHA1 FingerPrint: ([A-F0-9]{40})", answer)}


def finish_revocations(revoked: bytes) -> None:
    revoked_ids = issuer_fingerprints(revoked)
    if not revoked_ids or not Path(MASTER_SOCKET).exists():
        return
    if running_issuers() & revoked_ids:
        raise RenewalFailed("The active Docker listener still trusts a revoked issuer.")
    for pid in draining_workers():
        trusted = running_issuers(f"@!{pid}")
        if not trusted or trusted & revoked_ids:
            terminate_worker(pid)


def desired_bundle(current: bytes, goal: ListenerGoal | None, revoked: bytes) -> bytes:
    blocked = issuers(revoked).keys()
    if goal is None:
        original = current or (TRUST_INBOX / "managed.pem").read_bytes()
        return b"".join(pem for key, pem in issuers(original).items() if key not in blocked)
    wanted = {key: pem for key, pem in validate_bundle(goal.clients.encode()).items() if key not in blocked}
    retired = issuers(goal.retired.encode())
    if wanted.keys() & retired.keys():
        raise RenewalFailed("A retired client issuer cannot be trusted again.")
    active = running_issuers() if Path(MASTER_SOCKET).exists() else issuer_fingerprints(current)
    if wanted and active and not active & issuer_fingerprints(b"".join(wanted.values())):
        raise RenewalFailed("The desired trust needs at least one currently accepted issuer.")
    present = issuers(current) | wanted
    return b"".join(pem for key, pem in present.items() if key not in retired and key not in blocked)


def apply_trust() -> None:
    with (API_TLS / "trust.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        revoked = apply_revocations()
        current = TRUST_BUNDLE.read_bytes() if TRUST_BUNDLE.is_file() else b""
        if revoked and not current:
            return
        request = TRUST_INBOX / DESIRED
        goal = ListenerGoal(**json.loads(request.read_text())) if request.is_file() else None
        target = generation(SERVER_TLS, goal.serving()) if goal else (SERVER_TLS / "current").resolve(strict=True)
        offer = server_generation(goal.candidate, SERVER_DAYS) if goal and goal.candidate else None
        if goal and target.name in goal.retired_servers:
            raise RenewalFailed("A retired server generation cannot serve the Docker listener.")
        if not (target / "cert.pem.key").is_file():
            raise RenewalFailed("The desired Docker server key is unavailable.")
        bundle = desired_bundle(current, goal, revoked)
        stage_retired_servers(goal)
        server_changed = (SERVER_TLS / "current").resolve(strict=True) != target
        if server_changed:
            generation_link(SERVER_TLS, target)
        publish_trust(current, bundle, server_changed or not running_server_matches(target), revoked=revoked)
        if not bundle:
            return
        if not running_server_matches(target):
            raise RenewalFailed("The running Docker listener did not select the desired server certificate.")
        if goal:
            for name in goal.retired_servers:
                (generation(SERVER_TLS, name) / "cert.pem.key").unlink(missing_ok=True)
            discard_legacy_turns()
        publish_observation(target, offer)


def certificate_der(path: Path) -> bytes:
    return ssl.PEM_cert_to_DER_cert(path.read_text())


def discard_legacy_turns() -> None:
    for path in (API_TLS / "owned.pem", API_TLS / "trust.pending", SERVER_TLS / "pending"):
        path.unlink(missing_ok=True)
    for name in ("managed.pem", "server.request", "server.offer", "server.accept", "server.ready", "server.confirm", "server.retry"):
        (TRUST_INBOX / name).unlink(missing_ok=True)


def running_server_matches(target: Path) -> bool:
    if not Path(MASTER_SOCKET).exists():
        return False
    return server_fingerprint("@1") == certificate_fingerprint(target)


def server_fingerprint(process: str) -> str:
    answer = runtime(f"{process} show ssl cert {SERVER_TLS / 'current/cert.pem'}")
    active = re.search(rb"SHA1 FingerPrint: ([A-F0-9]{40})", answer)
    return active[1].decode() if active else ""


def certificate_fingerprint(target: Path) -> str:
    return hashlib.sha1(certificate_der(target / "cert.pem"), usedforsecurity=False).hexdigest().upper()


def stage_retired_servers(goal: ListenerGoal | None) -> None:
    names = goal.retired_servers if goal else ()
    fingerprints = {name: certificate_fingerprint(generation(SERVER_TLS, name)) for name in names}
    path = TRUST_INBOX / RETIRED_SERVERS
    policy = json.dumps(fingerprints).encode()
    if not path.is_file() or path.read_bytes() != policy:
        atomic(path, policy)


def live_listener() -> None:
    inbox = Path("/inbox")
    goal = ListenerGoal(**json.loads((inbox / DESIRED).read_bytes()))
    retired = issuer_fingerprints(goal.retired.encode())
    policy = inbox / RETIRED_SERVERS
    servers: dict[str, str] = json.loads(policy.read_bytes()) if policy.is_file() else {}
    draining = False if set(servers) == set(goal.retired_servers) else None
    clients = running_issuers()
    if not clients:
        raise RenewalFailed("The Docker listener's running trust could not be read.")
    for pid in draining_workers():
        worker = f"@!{pid}"
        trusted = running_issuers(worker)
        if not trusted and pid in draining_workers():
            raise RenewalFailed("A draining Docker listener's trust could not be read.")
        clients.update(trusted)
        if retired & trusted or server_fingerprint(worker) in servers.values():
            draining = True
    sys.stdout.write(json.dumps({"clients": sorted(clients), "draining": draining}))


def describe_server(target: Path) -> ServerReading:
    return ServerReading(
        target.name, hashlib.sha256(certificate_der(target / "cert.pem")).hexdigest(), (target / "issuer.pem").read_text()
    )


def publish_observation(server: Path, offer: Path | None) -> None:
    active = describe_server(server)
    candidate = describe_server(offer) if offer else None
    reading = json.dumps(
        {
            "server": asdict(active),
            "offer": asdict(candidate) if candidate else None,
            "clients": sorted(running_issuers()),
        }
    ).encode()
    path = TRUST_INBOX / OBSERVED
    if not path.is_file() or path.read_bytes() != reading:
        atomic(path, reading)


def publish_trust(current: bytes, after: bytes, server_changed: bool = False, *, revoked: bytes) -> None:
    if not after:
        fallback = (SERVER_TLS / "current" / "issuer.pem").read_bytes()
        if not (issuers(fallback).keys() & issuers(revoked).keys()):
            after = fallback
    if after != current:
        atomic(TRUST_BUNDLE, after)
    if not after:
        checked(
            "systemctl",
            "stop",
            "launchplane-docker-tls",
            why="Could not close the Docker listener after revocation.",
            seconds=APPLY_SECONDS,
        )
        return
    fingerprints = issuer_fingerprints(after)
    if server_changed or not Path(MASTER_SOCKET).exists() or running_issuers() != fingerprints:
        reload_listener()
    if running_issuers() != fingerprints:
        raise RenewalFailed("The running Docker listener did not load the desired client issuers.")


def apply_revocations() -> bytes:
    record = API_TLS / "revoked.pem"
    former = record.read_bytes() if record.exists() else b""
    revoked = issuers(former)
    for name in (REVOCATIONS, "attachment.revoke"):
        proposal = TRUST_INBOX / name
        if proposal.is_file():
            revoked |= validate_bundle(proposal.read_bytes())
    bundle = b"".join(revoked.values())
    if bundle != former:
        atomic(record, bundle)
    if bundle:
        current = TRUST_BUNDLE.read_bytes()
        publish_trust(current, b"".join(pem for key, pem in issuers(current).items() if key not in revoked), revoked=bundle)
        finish_revocations(bundle)
    return bundle


def server_generation(token: str, days: int) -> Path:
    target = generation(SERVER_TLS, token)
    if target.is_dir():
        return target
    name = (SERVER_TLS / "name").read_text().strip()
    with TemporaryDirectory(dir=target.parent) as staging:
        staged = Path(staging)
        make_issuer(staged, f"/CN=Launchplane server issuer {token}", days + ISSUER_EXTRA_DAYS)
        sign_leaf(staged, staged, f"/CN={name}", days, f"serverAuth\nsubjectAltName=DNS:{name}")
        checked(
            "openssl",
            "verify",
            "-purpose",
            "sslserver",
            "-verify_hostname",
            name,
            "-CAfile",
            str(staged / "issuer.pem"),
            str(staged / "cert.pem"),
            why="The staged server certificate does not verify for this host.",
        )
        (staged / "leaf.csr").unlink()
        (staged / "extensions").unlink()
        (staged / "issuer-key.pem").unlink()
        (staged / "issuer.srl").unlink(missing_ok=True)
        (staged / "key.pem").rename(staged / "cert.pem.key")
        for path in staged.iterdir():
            sync_file(path)
        sync_directory(staged)
        staged.replace(target)
    sync_directory(target.parent)
    return target


def host_identity(address: str) -> dict[str, str]:
    host = str(ipaddress.IPv4Address(address))
    interfaces = json.loads(
        checked("ip", "-j", "-4", "address", "show", "scope", "global", why="Could not read the scratch address.")
    )
    if not any(item.get("local") == host for interface in interfaces for item in interface["addr_info"]):
        raise RenewalFailed("The prepared Docker address does not belong to this host.")
    return {"address": host, "machine": Path("/etc/machine-id").read_text().strip()}


def check_server_identity() -> None:
    expected = json.loads((SERVER_TLS / "identity.json").read_text())
    expected.pop("hostname", None)
    if expected != host_identity(expected["address"]):
        raise RenewalFailed("This machine does not own the prepared Docker trust. Prepare it with a fresh issuer.")


def initialize_server(name: str, days: int, address: str, control: str) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*[a-z0-9]", name):
        raise RenewalFailed("Name the Docker server to prepare.")
    SERVER_TLS.mkdir(mode=0o700, exist_ok=True)
    (SERVER_TLS / "generations").mkdir(mode=0o700, exist_ok=True)
    identity = host_identity(address)
    with (SERVER_TLS / "prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reserve_server(name, control, identity)
        if not (SERVER_TLS / "current").is_symlink():
            generation_link(SERVER_TLS, server_generation(uuid4().hex, days))
    sys.stdout.buffer.write((SERVER_TLS / "current" / "issuer.pem").read_bytes())


def reserve_server(name: str, control: str, identity: dict[str, str]) -> None:
    reservation = SERVER_TLS / "reservation"
    expected = f"{control} {name}\n".encode()
    if reservation.exists():
        if reservation.read_bytes() != expected or (TRUST_INBOX / DESIRED).exists() or (TRUST_INBOX / "attached").exists():
            raise RenewalFailed("This scratch host already has a prepared attachment. Its trust was kept.")
        check_server_identity()
        return
    atomic(SERVER_TLS / "name", name.encode())
    atomic(SERVER_TLS / "identity.json", json.dumps(identity).encode())
    atomic(API_TLS / "address", f"LAUNCHPLANE_TLS_ADDRESS={identity['address']}\n".encode())
    atomic(reservation, expected)


def activate_attachment(address: str, root: Path) -> None:
    approval = root / "approved"
    if not approval.is_file() or approval.read_text() != attachment_proof(root, address):
        end_attachment_access(address, root)
        raise RenewalFailed("A control administrator must approve this prepared host from the control host.")
    generations = root / "generations"
    if (root / DESIRED).is_file() and generations.stat().st_mode & 0o005:
        return
    active = (root / "current").resolve(strict=True)
    generations.chmod(0o755)
    try:
        prove_roles(address, root, active)
    except RenewalFailed:
        generations.chmod(0o700)
        raise
    stage_file(address, active, "attached", root.name.encode())


def end_attachment_access(address: str, root: Path) -> None:
    active = (root / "current").resolve(strict=True)
    generations = active.parent
    ending = root / "ending-access"
    if (root / "access-ended").is_file() or not (
        ending.is_file() or (root / "activation-proved").is_file() or generations.stat().st_mode & 0o005
    ):
        return
    atomic(ending, b"\n")
    generations.chmod(0o700)
    issuers_to_retire = b"".join(path.read_bytes() for path in sorted(generations.glob("*/issuer.pem")))
    if not proves_retired(address, active):
        stage_file(address, active, "attachment.revoke", issuers_to_retire)
        wait_until("Scratch has not refused the withdrawn attachment.", lambda: proves_retired(address, active))
    atomic(root / "access-ended", b"\n")
    ending.unlink(missing_ok=True)


def check_preparation(name: str, address: str) -> None:
    if any(attached_name == name or attached_address == address for attached_name, attached_address in attached()):
        raise RenewalFailed("This host is already attached. Its trust is maintained by the renewal timer.")


def prepare(name: str, address: str, storage: str, days: int) -> None:
    if not HOST_NAME.fullmatch(name) or not 1 <= days <= CLIENT_DAYS:
        raise RenewalFailed("Choose a valid prepared host name and certificate lifetime.")
    check_preparation(name, address)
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
        server_ca = sys.stdin.buffer.read()
        validate_bundle(server_ca)
        atomic(root / "server-ca.pem", server_ca)
        candidate = generations / uuid4().hex
        mint(candidate, name, days)
        atomic(root / "address", address.encode())
        atomic(root / "storage", storage.encode())
        atomic(root / "attachment-id", uuid4().hex.encode())
        generation_link(root, candidate)
    sys.stdout.buffer.write((root / "current" / "issuer.pem").read_bytes())


def attachment_proof(root: Path, address: str) -> str:
    machine = Path("/etc/machine-id").read_text().strip()
    preparation = (root / "attachment-id").read_text().strip()
    return f"{machine} {root.name} {address} {preparation}\n"


def approve(name: str) -> None:
    if os.geteuid() != 0 or not HOST_NAME.fullmatch(name):
        raise RenewalFailed("Approve a prepared host as the control administrator.")
    root = CONTROL / "tls" / "hosts" / name
    address = (root / "address").read_text().strip()
    web, _ = roles()
    code = f"""
administrator = env.ref('base.user_admin')
host = env['launchplane.host'].with_user(administrator).create({{'name': {name!r}}})
assert host.attached_by_id == administrator and host.address == {address!r}
print(host.id)
env.cr.commit()
"""
    shell = "export PGPASSWORD=$(cat /run/secrets/odoo_password); exec odoo shell -c /etc/odoo.conf --no-http --log-level=error"
    answer = checked(
        *DOCKER,
        "exec",
        "-i",
        web,
        "sh",
        "-ec",
        shell,
        why="Odoo could not record the administrator's attachment.",
        data=code.encode(),
    )
    atomic(root / "approved", attachment_proof(root, address).encode())
    sys.stdout.buffer.write(answer)


def verify_attachment(name: str) -> None:
    if not HOST_NAME.fullmatch(name):
        raise RenewalFailed("Name a prepared host to verify.")
    root = CONTROL / "tls" / "hosts" / name
    address = (root / "address").read_text().strip()
    if not (root / "approved").is_file() or (root / "approved").read_text() != attachment_proof(root, address):
        raise RenewalFailed("This host has no recorded administrator approval.")
    prove_roles(address, root, root / "current")


def apply_scratch() -> None:
    check_server_identity()
    apply_trust()


def main() -> None:
    scratch_actions = {
        "apply": apply_scratch,
        "check-legacy-listener": check_legacy_listener,
        "check-server": check_server_identity,
        "deploy-listener": deploy_listener,
        "live-listener": live_listener,
        "stage-policy": lambda: stage_policy(sys.stdin.buffer.read()),
    }
    if len(sys.argv) == 2 and (scratch_action := scratch_actions.get(sys.argv[1])):
        scratch_action()
        return
    if len(sys.argv) == 6 and sys.argv[1] == "prepare-server":
        name, days, address, control = sys.argv[2:]
        initialize_server(name, int(days), address, control)
        return
    if len(sys.argv) == 4 and sys.argv[1] == "check-prepare":
        os.chdir(CONTROL)
        check_preparation(*sys.argv[2:])
        return
    if len(sys.argv) == 4 and sys.argv[1] == "revoke-issuer":
        revoke_issuer(sys.argv[2], Path(sys.argv[3]).read_bytes())
        return
    if len(sys.argv) == 3 and sys.argv[1] == "attach":
        os.chdir(CONTROL)
        approve(sys.argv[2])
        return
    if len(sys.argv) == 3 and sys.argv[1] == "verify":
        os.chdir(CONTROL)
        verify_attachment(sys.argv[2])
        return
    if sys.argv[1:] in (["renew"], ["renew-guarded"]):
        os.chdir(CONTROL)
        if sys.argv[1] == "renew":
            run_renewal()
        else:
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
