import fcntl
import hashlib
import ipaddress
import json
import os
import re
import ssl
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

HOST_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
TRUST_INBOX = Path("/var/lib/launchplane-docker-tls")
API_TLS = Path("/etc/launchplane-docker-tls")
TRUST_BUNDLE = API_TLS / "ca.pem"
DENIED = API_TLS / "denied.lst"
POLICY = API_TLS / "haproxy.cfg"
SERVER_CA = "server-ca.pem"
SERVER_CONFIRMATION = "server-ca.confirmed"
SERVER_TLS = API_TLS / "server"
CERTIFICATE = re.compile(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL)
GENERATION = re.compile(r"[0-9a-f]{32}")
CONTROL = Path("/opt/launchplane-odoo/deploy/odoo")
EXECUTOR_MOUNT = Path("/run/launchplane/executor-tls")
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
EXCHANGE_IMAGE = "busybox:1.37"
CHECK_SECONDS = 8
APPLY_SECONDS = 35
HANDOFF_SECONDS = 120
REVOCATION_SECONDS = 25
SERVER_PUBLISH_BEFORE = timedelta(days=10)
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
address, directory, expected, role = sys.argv[1:]
path = Path(directory)
executor = role == "executor"
certificate = path / ("executor.pem" if executor else "cert.pem")
actual = hashlib.sha256(certificate.read_bytes()).hexdigest()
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
        raise RenewalFailed(f"{why} The command timed out after {seconds} seconds.") from error
    if answer.returncode:
        raise RenewalFailed(why)
    return answer.stdout


def atomic(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{uuid4().hex}")
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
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
        return run(
            "curl",
            "--silent",
            "--show-error",
            "--output",
            "/dev/null",
            "--write-out",
            "%{http_code}",
            "--cacert",
            str(credential / "ca.pem"),
            "--cert",
            str(credential / "executor.pem"),
            "--key",
            str(executor_key(credential)),
            f"https://{address.removeprefix('tcp://')}/_ping",
        )
    except subprocess.TimeoutExpired as error:
        raise RenewalFailed("Docker did not answer the certificate check.") from error


def accepts(address: str, credential: Path) -> bool:
    answer = ping(address, credential)
    return answer.returncode == 0 and answer.stdout == b"200"


def proves_retired(address: str, credential: Path) -> bool:
    answer = ping(address, credential)
    if answer.returncode == 0:
        return answer.stdout == b"403"
    rejected = (b"alert certificate required", b"alert bad certificate", b"alert unknown ca", b"alert certificate expired")
    return any(reason in answer.stderr.lower() for reason in rejected)


def wait_until(why: str, check: Callable[[], bool], *, seconds: int = HANDOFF_SECONDS) -> None:
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        try:
            if check():
                return
        except RenewalFailed:
            time.sleep(1)
            continue
        time.sleep(1)
    raise RenewalFailed(why)


def adopted_web() -> str | None:
    labels = ("launchplane.product=launchplane", "launchplane.lane=production", "launchplane.part=web")
    filters = [word for label in labels for word in ("--filter", f"label={label}")]
    found = checked(*DOCKER, "ps", "--format", "{{.Names}}", *filters, why="Could not look for the adopted Odoo web.").split()
    if len(found) > 1 or (found and (CONTROL / "private/release-status/closed").exists()):
        reason = "A control release is running. The renewal will be tried again."
        raise RenewalFailed(reason)
    return found[0].decode() if found else None


def roles() -> list[str]:
    if web := adopted_web():
        return [web, f"{web}-background-service"]
    names: list[str] = []
    for service, role in (("odoo", "web"), ("worker", "executor")):
        rows = checked(*DOCKER, "compose", "ps", "-q", service, why=f"Could not identify the running Odoo {role}.").splitlines()
        if len(rows) != 1:
            raise RenewalFailed(f"The Odoo {role} is unavailable. Both roles must be proved before retiring a key.")
        names.append(rows[0].decode())
    return names


def prove_roles(address: str, root: Path, credential: Path) -> None:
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
            role,
            why=f"The Odoo {role} could not connect with the replacement credential.",
            seconds=APPLY_SECONDS,
        )


def generation_link(root: Path, new: Path) -> None:
    link = root / ".current.new"
    link.unlink(missing_ok=True)
    link.symlink_to(new.relative_to(root))
    link.replace(root / "current")
    sync_directory(root)


def handoff(address: str, using: Path, *command: str, data: bytes | None = None) -> bytes:
    client = remote(address, using)
    ensure_exchange_image(client)
    return checked(
        *client,
        "run",
        "--rm",
        "-i",
        "--pull",
        "missing",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--mount",
        f"type=bind,src={TRUST_INBOX},dst=/inbox",
        "--mount",
        f"type=bind,src={DENIED},dst=/denied.lst,readonly",
        "--mount",
        f"type=bind,src={TRUST_BUNDLE},dst=/active-ca,readonly",
        EXCHANGE_IMAGE,
        *command,
        data=data,
        why="The Docker host could not exchange certificate files.",
        seconds=APPLY_SECONDS,
    )


def ensure_exchange_image(client: tuple[str, ...]) -> None:
    try:
        checked(*client, "image", "inspect", EXCHANGE_IMAGE, why=f"Docker could not find {EXCHANGE_IMAGE}.")
    except RenewalFailed:
        checked(
            *client,
            "pull",
            EXCHANGE_IMAGE,
            why=f"Docker could not pull the certificate exchange image {EXCHANGE_IMAGE}.",
            seconds=APPLY_SECONDS,
        )


def stage_file(address: str, using: Path, file: str, value: bytes) -> None:
    shell = """
umask 077
file=$(mktemp /inbox/.proposal.XXXXXX)
trap 'rm -f "$file"' EXIT
cat > "$file"
printf '%s  %s\\n' "$2" "$file" | sha256sum -c - >/dev/null
if test "$3" = revoke && grep -Fxq "# $1" /denied.lst; then exit 0; fi
if test "$1" = ca.pem; then
    cmp -s "$file" /active-ca && exit 0
    mv -f "$file" "/inbox/ca-$2.pem"
else
    mv -f "$file" "/inbox/$1"
fi
"""
    handoff(address, using, "sh", "-ec", shell, "tls", file, hashlib.sha256(value).hexdigest(), file.partition("-")[0], data=value)


def generation(root: Path, name: str) -> Path:
    if not GENERATION.fullmatch(name):
        raise RenewalFailed("The Docker certificate generation is invalid.")
    return root / "generations" / name


def generations(root: Path) -> list[Path]:
    return sorted(
        (item for item in (root / "generations").iterdir() if GENERATION.fullmatch(item.name) and (item / "cert.pem").is_file()),
        key=lambda item: ((item / "cert.pem").stat().st_mtime_ns, item.name),
    )


def mark(credential: Path, action: str) -> None:
    try:
        with (credential / action).open("xb") as marker:
            os.fsync(marker.fileno())
    except FileExistsError:
        return
    sync_directory(credential)


def denied_generation(credential: Path) -> bool:
    return any((credential / action).exists() for action in ("retired", "revoked"))


def client_bundle(credentials: list[Path]) -> bytes:
    return b"".join((credential / "issuer.pem").read_bytes() for credential in credentials)


def fingerprint(certificate: Path) -> str:
    der = ssl.PEM_cert_to_DER_cert(certificate.read_text())
    return hashlib.sha1(der, usedforsecurity=False).hexdigest().upper()


def send_denial(address: str, using: Path, credential: Path, action: str) -> None:
    leaves = [credential / name for name in ("cert.pem", "executor.pem")]
    record = "\n".join(fingerprint(leaf) for leaf in leaves).encode() + b"\n"
    stage_file(address, using, f"{action}-{credential.name}.lst", record)


def revoke(name: str, token: str) -> None:
    if os.geteuid() != 0 or not HOST_NAME.fullmatch(name):
        raise RenewalFailed("Name an attached host and revoke its credential as the control administrator.")
    root = CONTROL / "tls" / "hosts" / name
    credential = generation(root, token)
    current = root / "current"
    was_current = current.resolve(strict=True) == credential
    with (root / "address").open() as binding, (root / "revoke.lock").open("a") as serial:
        for handle, mode in ((binding, fcntl.LOCK_SH), (serial, fcntl.LOCK_EX)):
            try:
                fcntl.flock(handle, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.stderr.write(f"Waiting for {name} renewal or revocation before revoking generation {token}.\n")
                fcntl.flock(handle, mode)
        if not was_current and current.resolve(strict=True) == credential:
            raise RenewalFailed(
                f"Generation {token} became current during renewal. Run revoke again to cut off control access to {name}."
            )
        address = binding.read().strip()
        mark(credential, "revoked")
        try:
            active = current.resolve(strict=True)
            if credential == active:
                deliver_pending(address, active, generations(root))
            else:
                revoke_other(address, active, credential)
        except RenewalFailed as error:
            report_renewal_failure(root, str(error))
            raise


def revoke_other(address: str, active: Path, credential: Path) -> None:
    receipt = credential / "revoked"
    confirmed = receipt.read_bytes() == b"delivered"
    using = active
    if (active / "revoked").exists():
        if confirmed and (not executor_key(credential).exists() or proves_retired(address, credential)):
            return
        if denies_client(address, active):
            using = credential
    deliver_revocation(address, using, credential)
    if not confirmed:
        atomic(receipt, b"delivered")


def deliver_pending(address: str, active: Path, existing: list[Path]) -> None:
    pending: list[str] = []
    for credential in existing:
        if credential != active and (credential / "revoked").exists():
            try:
                revoke_other(address, active, credential)
            except RenewalFailed as error:
                pending.append(str(error))
    if pending:
        raise RenewalFailed(" ".join(pending))
    if (active / "revoked").exists():
        deliver_revocation(address, active, active)


def deliver_revocation(address: str, using: Path, credential: Path) -> None:
    current = using.resolve() == credential
    with suppress(RenewalFailed):
        if current and denies_client(address, credential):
            return
    # A restart can close the delivery connection after scratch queues the denial.
    with suppress(RenewalFailed):
        send_denial(address, using, credential, "revoke")
    wait_until(
        f"Revocation pending for generation {credential.name}.",
        lambda: revocation_enforced(address, using, credential, current=current),
        seconds=REVOCATION_SECONDS,
    )


def denies_client(address: str, credential: Path) -> bool:
    answer = ping(address, credential)
    return answer.returncode == 0 and answer.stdout == b"403"


def revocation_enforced(address: str, using: Path, credential: Path, *, current: bool) -> bool:
    if current:
        return denies_client(address, credential)
    handoff(address, using, "grep", "-Fxq", f"# revoke-{credential.name}.lst", "/denied.lst")
    # Cleanup erases the key only after a fresh refusal was proved.
    if not executor_key(credential).exists():
        return True
    return proves_retired(address, credential)


def renew_client(address: str, root: Path) -> None:
    root = root.resolve(strict=True)
    active = (root / "current").resolve(strict=True)
    existing = generations(root)
    deliver_pending(address, active, existing)
    if (active / "revoked").exists():
        raise RenewalFailed("The current Docker client credential is revoked.")
    chosen = choose_client(address, root, active, existing)
    if chosen != active:
        generation_link(root, chosen)
    try:
        prove_roles(address, root, chosen)
    except RenewalFailed:
        if chosen != active and accepts(address, active):
            generation_link(root, active)
        raise
    retire_clients(address, chosen, existing)


def choose_client(address: str, root: Path, active: Path, existing: list[Path]) -> Path:
    from launchplane.host_tls import RENEW_BEFORE

    available = [item for item in existing if not denied_generation(item) and executor_key(item).exists()]
    if not available:
        raise RenewalFailed("The host has no usable client credential.")
    chosen = available[-1]
    if expires(chosen) <= current_time() + RENEW_BEFORE:
        chosen = generation(root, uuid4().hex)
        mint(chosen, root.name, CLIENT_DAYS)
        available.append(chosen)
    if not accepts(address, chosen):
        stage_file(address, active, "ca.pem", client_bundle(available))
        wait_until("Scratch has not accepted the replacement credential.", lambda: accepts(address, chosen))
    return chosen


def retire_clients(address: str, chosen: Path, existing: list[Path]) -> None:
    previous = [item for item in existing if item != chosen and executor_key(item).is_file()]
    for credential in previous:
        if not (credential / "revoked").exists():
            mark(credential, "retired")
            send_denial(address, chosen, credential, "retire")
    stage_file(address, chosen, "ca.pem", client_bundle([chosen]))
    for credential in previous:
        wait_until("Scratch still accepts a retired client credential.", lambda prior=credential: proves_retired(address, prior))
        mark(credential, "retired")
        (credential / "key.pem").unlink(missing_ok=True)
        executor_key(credential).unlink(missing_ok=True)


def refresh_server_ca(address: str, root: Path) -> None:
    ca = root / SERVER_CA
    bundle = handoff(address, root / "current", "cat", f"/inbox/{SERVER_CA}")
    proposed = validate_bundle(bundle)
    if ca.read_bytes() != bundle:
        atomic(ca, bundle)
    if len(proposed) > 1:
        stage_file(address, root / "current", SERVER_CONFIRMATION, hashlib.sha256(bundle).digest())


def hosts_command() -> tuple[str, ...]:
    if web := adopted_web():
        label = '{{index .Config.Labels "launchplane.data-set"}}'
        data_set = checked(*DOCKER, "inspect", "--format", label, web, why="Could not identify the adopted control data.")
        database = f"launchplane-production-database-{data_set.decode().strip()}"
        return "exec", database, "psql", "-qAt", "-F", "|", "-U", "postgres", "-d", "app", "-c", HOSTS_QUERY
    command = 'PGPASSWORD=$(cat "$POSTGRES_PASSWORD_FILE") exec psql -qAt -F "|" -U postgres -d launchplane_odoo -c "$1"'
    return "compose", "exec", "-T", "db", "sh", "-ec", command, "query", HOSTS_QUERY


def attached() -> list[tuple[str, str]]:
    rows = checked(*DOCKER, *hosts_command(), why="Could not read attached hosts from control PostgreSQL.")
    hosts: list[tuple[str, str]] = []
    for line in rows.splitlines():
        name, address = line.decode().split("|", 1)
        hosts.append((name, address))
    return hosts


def renew_attached() -> None:
    with ThreadPoolExecutor(max_workers=4) as workers:
        for pending in [workers.submit(renew_host, name, address) for name, address in attached()]:
            pending.result()


def renew_host(name: str, address: str) -> None:
    if not HOST_NAME.fullmatch(name):
        return
    root = CONTROL / "tls" / "hosts" / name
    with ExitStack() as held:
        try:
            binding = held.enter_context((root / "address").open())
            fcntl.flock(binding, fcntl.LOCK_EX)
            if binding.read().strip() != address:
                raise RenewalFailed("The private host address differs from the attached host.")
            started = current_time().isoformat()
            renew_credentials(address, root)
        except (OSError, RenewalFailed, ValueError) as failure:
            reason = str(failure) if isinstance(failure, RenewalFailed) else "The host's private renewal files could not be read."
            report_renewal_failure(root, reason)
            return
        atomic(root / "renewal.json", json.dumps({"checked": started}).encode())


def recover_expired_client(address: str, root: Path) -> None:
    active = (root / "current").resolve(strict=True)
    if denied_generation(active) or expires(active) > current_time():
        return
    for staged in reversed(generations(root)):
        if staged != active and not denied_generation(staged) and executor_key(staged).is_file() and accepts(address, staged):
            generation_link(root, staged)
            return
    raise RenewalFailed("The Docker client expired and no staged credential can reach the host.")


def renew_credentials(address: str, root: Path) -> None:
    activate_attachment(address, root)
    recover_expired_client(address, root)
    active = (root / "current").resolve(strict=True)
    if not (active / "revoked").exists():
        refresh_server_ca(address, root)
    renew_client(address, root)
    if not handoff(address, root / "current", "sh", "-c", "test ! -f /inbox/attached || cat /inbox/attached"):
        stage_file(address, root / "current", "attached", root.name.encode())


def report_renewal_failure(root: Path, reason: str) -> None:
    status = root / "renewal.json"
    prior: dict[str, str] = json.loads(status.read_text()) if status.is_file() else {}
    now = current_time()
    result = {"checked": now.isoformat(), "error": reason, "due": prior.get("due") or (now + ACTION_WINDOW).isoformat()}
    atomic(status, json.dumps(result).encode())
    sys.stderr.write(f"{root.name}: {reason}\n")


def issuers(bundle: bytes) -> dict[bytes, bytes]:
    return {ssl.PEM_cert_to_DER_cert(item.decode()): item + b"\n" for item in CERTIFICATE.findall(bundle)}


def validate_bundle(bundle: bytes) -> dict[bytes, bytes]:
    parsed = issuers(bundle)
    if not parsed or CERTIFICATE.sub(b"", bundle).strip():
        raise RenewalFailed("The Docker trust proposal must contain a complete, nonempty certificate bundle.")
    checked("openssl", "crl2pkcs7", "-nocrl", "-certfile", "/dev/stdin", data=bundle, why="The Docker trust bundle is invalid.")
    return parsed


def check_policy() -> None:
    checked(
        "env",
        (API_TLS / "address").read_text().strip(),
        "haproxy",
        "-c",
        "-q",
        "-f",
        str(POLICY),
        why="The Docker listener policy or its TLS files are invalid.",
    )


def deploy_listener() -> None:
    with (API_TLS / "trust.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        policy = sys.stdin.buffer.read()
        if not POLICY.is_file() or POLICY.read_bytes() != policy:
            atomic(POLICY, policy)
        DENIED.touch(exist_ok=True)
        apply_trust(reload=True)


def publish_server_issuers() -> list[Path]:
    active = (SERVER_TLS / "current").resolve(strict=True)
    servers = [item for item in generations(SERVER_TLS) if (item / "cert.pem.key").exists()]
    if servers[-1] == active and expires(active) <= current_time() + SERVER_PUBLISH_BEFORE:
        servers.append(server_generation(uuid4().hex, SERVER_DAYS))
    published = TRUST_INBOX / SERVER_CA
    bundle = client_bundle(servers)
    if not published.is_file() or published.read_bytes() != bundle:
        atomic(published, bundle)
    candidate = servers[-1]
    confirmation = TRUST_INBOX / SERVER_CONFIRMATION
    if active != candidate and confirmation.is_file() and confirmation.read_bytes() == hashlib.sha256(bundle).digest():
        generation_link(SERVER_TLS, candidate)
        active = candidate
    return servers[: servers.index(active)]


def apply_denials(files: list[Path]) -> None:
    recorded = DENIED.read_bytes().splitlines()
    added: list[bytes] = []
    for file in files:
        values = file.read_bytes().splitlines()
        if not values or not all(re.fullmatch(rb"[A-F0-9]{40}", value) for value in values):
            raise RenewalFailed("The Docker listener denial list needs complete leaf fingerprints.")
        added.extend(value for value in values if value not in recorded and value not in added)
    if added:
        atomic(DENIED, b"\n".join([*recorded, *added]) + b"\n")


def read_ca_proposal(files: list[Path]) -> tuple[bytes, str]:
    if not files:
        return b"", ""
    bundle = files[-1].read_bytes()
    try:
        validate_bundle(bundle)
    except (ValueError, RenewalFailed) as _:
        return b"", "The Docker trust proposal did not contain a complete certificate bundle."
    return bundle, ""


def apply_trust(*, reload: bool = False) -> None:
    check_server_identity()
    older_servers = publish_server_issuers()
    proposals = sorted(
        [*TRUST_INBOX.glob("ca.pem"), *TRUST_INBOX.glob("ca-*.pem")],
        key=lambda delivery: (delivery.stat().st_mtime_ns, delivery.name),
    )
    bundle, error = read_ca_proposal(proposals)
    if bundle:
        atomic(TRUST_BUNDLE, bundle)
    revoked = sorted(TRUST_INBOX.glob("revoke-*.lst"))
    retired = sorted(TRUST_INBOX.glob("retire-*.lst"))
    if revoked or retired:
        apply_denials([*revoked, *retired])
    if reload or bundle or revoked or retired or older_servers:
        check_policy()
        command = "restart" if revoked else "reload-or-restart"
        checked("systemctl", command, "launchplane-docker-tls", why="Could not apply Docker listener trust.", seconds=APPLY_SECONDS)
        if revoked:
            recorded = DENIED.read_bytes().splitlines()
            receipts = [f"# {file.name}".encode() for file in revoked]
            atomic(DENIED, b"\n".join([*recorded, *(line for line in receipts if line not in recorded)]) + b"\n")
        for file in [*revoked, *retired]:
            file.unlink(missing_ok=True)
        for prior in older_servers:
            (prior / "cert.pem.key").unlink(missing_ok=True)
    if error:
        raise RenewalFailed(error)
    for proposal in proposals:
        proposal.unlink(missing_ok=True)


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
    if not SERVER_PUBLISH_BEFORE.days <= days <= SERVER_DAYS:
        raise RenewalFailed(
            f"Choose a Docker server certificate lifetime from {SERVER_PUBLISH_BEFORE.days} through {SERVER_DAYS} days."
        )
    SERVER_TLS.mkdir(mode=0o700, exist_ok=True)
    (SERVER_TLS / "generations").mkdir(mode=0o700, exist_ok=True)
    identity = host_identity(address)
    with (SERVER_TLS / "prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reserve_server(name, control, identity)
        ensure_exchange_image(DOCKER)
        if not (SERVER_TLS / "current").is_symlink():
            generation_link(SERVER_TLS, server_generation(uuid4().hex, days))
    warn_of_small_pool()
    sys.stdout.buffer.write((SERVER_TLS / "current" / "issuer.pem").read_bytes())


# Docker names its pools only where someone set them. Its own hold about 30 networks, and a preview keeps two.
def warn_of_small_pool() -> None:
    pools = checked(
        *DOCKER, "info", "--format", "{{json .DefaultAddressPools}}", why="Docker did not say which address pools it has."
    )
    if pools.strip() == b"null":
        sys.stderr.write(
            "This server has only Docker's own address pools, enough for about 30 networks. "
            "Set default-address-pools in its daemon.json and restart Docker before sites run on it.\n"
        )


def reserve_server(name: str, control: str, identity: dict[str, str]) -> None:
    reservation = SERVER_TLS / "reservation"
    expected = f"{control} {name}\n".encode()
    if reservation.exists():
        if reservation.read_bytes() != expected or (TRUST_INBOX / "attached").exists():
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
        raise RenewalFailed("A control administrator must approve this prepared host from the control host.")
    (root / "generations").chmod(0o755)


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
    credentials = root / "generations"
    credentials.mkdir(mode=0o700, exist_ok=True)
    credentials.chmod(0o700)
    if (root / "current").is_symlink():
        if (root / "address").read_text().strip() != address or (root / "storage").read_text().strip() != storage:
            raise RenewalFailed("The host name already refers to different prepared settings.")
    else:
        server_ca = sys.stdin.buffer.read()
        validate_bundle(server_ca)
        atomic(root / "server-ca.pem", server_ca)
        candidate = credentials / uuid4().hex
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
    if adopted_web():
        shell = "exec /odoo/odoo-bin shell -d app --no-http --log-level=error"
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
        seconds=APPLY_SECONDS,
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
    with (API_TLS / "trust.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        apply_trust()


def main() -> None:
    scratch_actions = {
        "apply": apply_scratch,
        "check-server": check_server_identity,
        "deploy-listener": deploy_listener,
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
    if len(sys.argv) == 4 and sys.argv[1] == "revoke":
        revoke(sys.argv[2], sys.argv[3])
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
