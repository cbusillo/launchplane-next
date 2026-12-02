import fcntl
import hashlib
import ipaddress
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

HOST_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
TRUST_CONTAINER = "launchplane-docker-tls-handoff"
TRUST_INBOX = Path("/var/lib/launchplane-docker-tls")
API_TLS = Path("/etc/launchplane-docker-tls")
TRUST_BUNDLE = API_TLS / "ca.pem"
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
    subject = f"/CN=launchplane-{name}"
    with TemporaryDirectory(dir=credential.parent) as staging:
        staged = Path(staging)
        make_issuer(staged, f"{subject}-issuer", days + ISSUER_EXTRA_DAYS)
        sign_leaf(staged, staged, subject + "/OU=web", days, "clientAuth")
        executor = staged / "executor"
        executor.mkdir(mode=0o700)
        sign_leaf(executor, staged, subject + "/OU=executor", days, "clientAuth")
        (executor / "cert.pem").replace(staged / "executor.pem")
        credential.mkdir(mode=0o755)
        credential.chmod(0o755)
        owner = credential.parent.parent.stat()
        for filename in ("key.pem", "cert.pem", "issuer.pem", "executor.pem"):
            target = credential / filename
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
        (credential / "executor-key.pem").symlink_to(EXECUTOR_MOUNT / name / credential.name / "key.pem")
        (credential / "ca.pem").symlink_to("../../server-ca.pem")
        sync_directory(credential)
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


def stage_trust(address: str, using: Path, *trusted: Path) -> None:
    bundle = b"".join((each / "issuer.pem").read_bytes() for each in trusted)
    if set(issuers((using / "issuer.pem").read_bytes())) - set(validate_bundle(bundle)):
        raise RenewalFailed("The Docker client trust proposal does not contain the current issuer.")
    stage_file(address, using, "managed.pem", bundle)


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


def replacement(root: Path, old: Path) -> tuple[Path, Path]:
    record = root / "pending"
    if record.is_file():
        old_name, new_name = record.read_text().split()
        directory = root / "generations"
        if not all(GENERATION.fullmatch(name) for name in (old_name, new_name)):
            raise RenewalFailed("The pending certificate handoff is invalid.")
        return directory / old_name, directory / new_name
    new = root / "generations" / uuid4().hex
    mint(new, root.name, CLIENT_DAYS)
    atomic(record, f"{old.name} {new.name}\n".encode())
    return old, new


def renew_client(address: str, root: Path) -> None:
    from launchplane.host_tls import RENEW_BEFORE

    active = (root / "current").resolve(strict=True)
    if not (root / "pending").is_file():
        now = current_time()
        until = expires(active)
        if until > now + RENEW_BEFORE:
            return
    old, new = replacement(root, active)
    if active == old:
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
    executor_key(old).unlink(missing_ok=True)
    sys.stdout.write(f"{root.name}: web and executor proved the replacement. Docker refused the previous certificate.\n")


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


def stage_server(address: str, using: Path, file: str, value: str) -> None:
    stage_file(address, using, file, value.encode())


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


def serve_digest(address: str, using: Path) -> str:
    return scratch_file(address, using, "server.ready").decode().strip()


def prove_server(address: str, root: Path, using: Path, ready: str) -> None:
    token, digest = ready.split()
    if not GENERATION.fullmatch(token) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise RenewalFailed("Scratch did not identify the staged server certificate.")
    prove_roles(address, root, using, digest)
    stage_server(address, using, "server.confirm", token)
    wait_until("Scratch did not retire the previous server key.", lambda: not serve_digest(address, using))
    from launchplane.host_tls import server_certificate

    server = server_certificate(address, using)
    if server.digest != digest:
        raise RenewalFailed("Scratch returned to the previous server certificate before both roles could prove the replacement.")
    atomic(root / "server-ca.pem", ssl.DER_cert_to_PEM_cert(server.issuer).encode())
    sys.stdout.write(f"{root.name}: web and executor proved the server certificate. Scratch retired the previous key.\n")


def renew_server(address: str, root: Path) -> None:
    from launchplane.host_tls import RENEW_BEFORE, server_certificate

    using = root / "current"
    try:
        serving = server_certificate(address, using)
    except (OSError, ValueError) as error:
        raise RenewalFailed("The Docker server certificate could not be verified.") from error
    if ready := serve_digest(address, using):
        prove_server(address, root, using, ready)
        return
    if serving.expires > current_time() + RENEW_BEFORE:
        path = root / "server-ca.pem"
        issuer = ssl.DER_cert_to_PEM_cert(serving.issuer).encode()
        if path.read_bytes() != issuer:
            atomic(path, issuer)
        return
    retry = scratch_file(address, using, "server.retry")
    if retry and current_time() < datetime.fromisoformat(retry.decode()):
        raise RenewalFailed("Scratch restored its previous server certificate. Its next attempt is delayed.")
    if not scratch_file(address, using, "server.request"):
        stage_server(address, using, "server.request", uuid4().hex)

    def offered_issuer() -> bytes:
        return scratch_file(address, using, "server.offer")

    wait_until("Scratch did not offer a replacement server issuer.", lambda: bool(offered_issuer()))
    token, offered = offered_issuer().split(b"\n", 1)
    if not GENERATION.fullmatch(token.decode()) or len(validate_bundle(offered)) != 1:
        raise RenewalFailed("Scratch did not identify its replacement server issuer.")
    atomic(root / "server-ca.pem", ssl.DER_cert_to_PEM_cert(serving.issuer).encode() + offered)
    stage_server(address, using, "server.accept", token.decode())
    wait_until("Docker did not start serving a staged server certificate.", lambda: bool(serve_digest(address, using)))
    prove_server(address, root, using, serve_digest(address, using))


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
        if not activate_attachment(address, root):
            renew_certificates(address, root)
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


def merge_trust(current: bytes, owned: bytes, requested: bytes) -> bytes:
    before, after = issuers(owned), issuers(requested)
    present = issuers(current)
    retired = before.keys() - after.keys()
    kept = CERTIFICATE.sub(lambda match: b"" if ssl.PEM_cert_to_DER_cert(match[0].decode()) in retired else match[0], current)
    added = after.keys() - before.keys() - present.keys()
    return kept.rstrip() + b"\n" + b"".join(after[key] for key in after if key in added)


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
    return checked(
        "socat",
        "-T2",
        "-",
        f"UNIX-CONNECT:{MASTER_SOCKET}",
        data=f"{command}\n".encode(),
        why="Could not read the running Docker API listener.",
        seconds=3,
    )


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


def native_listens() -> bool:
    return bool(checked("ss", "-H", "-ltn", "sport", "=", ":2376", why="Could not check the previous Docker listener.").strip())


def retire_native() -> None:
    listening = native_listens()
    if not NATIVE_OVERRIDE.is_file() and not listening:
        return
    if listening and checked(*DOCKER, "ps", "-q", why="Could not check which containers need Docker live restore.").strip():
        live = checked(*DOCKER, "info", "--format", "{{.LiveRestoreEnabled}}", why="Could not check Docker live restore.")
        if live.strip() != b"true":
            raise RenewalFailed("Docker live restore is off. The previous listener was kept.")
    NATIVE_OVERRIDE.unlink(missing_ok=True)
    checked("systemctl", "daemon-reload", why="Could not remove the previous Docker listener rule.")
    if listening:
        checked(
            "systemctl", "restart", "docker.service", why="Could not retire the previous Docker listener.", seconds=APPLY_SECONDS
        )
    if native_listens():
        raise RenewalFailed("The previous Docker API listener still owns port 2376.")


def deploy_listener() -> None:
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
        retire_native()
        if running_policy() != expected:
            raise RenewalFailed("The Docker listener policy changed during cutover.")
        (API_TLS / "web.lua").unlink(missing_ok=True)


def issuer_fingerprints(bundle: bytes) -> set[str]:
    return {hashlib.sha1(certificate, usedforsecurity=False).hexdigest().upper() for certificate in issuers(bundle)}


def running_issuers(process: str = "@1") -> set[str]:
    answer = runtime(f"{process} show ssl ca-file {TRUST_BUNDLE}")
    return {fingerprint.decode() for fingerprint in re.findall(rb"SHA1 FingerPrint: ([A-F0-9]{40})", answer)}


def finish_revocations(revoked: bytes) -> None:
    revoked_ids = issuer_fingerprints(revoked)
    if not revoked_ids:
        return
    if running_issuers() & revoked_ids:
        raise RenewalFailed("The active Docker listener still trusts a revoked issuer.")
    for pid in draining_workers():
        trusted = running_issuers(f"@!{pid}")
        if not trusted or trusted & revoked_ids:
            terminate_worker(pid)


def apply_trust() -> None:
    with (API_TLS / "trust.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        apply_trust_locked()


def apply_trust_locked() -> None:
    if (TRUST_INBOX / "attachment.revoke").exists():
        revoke_attachment()
        return
    owned = API_TLS / "owned.pem"
    pending = API_TLS / "trust.pending"
    current = TRUST_BUNDLE.read_bytes() if TRUST_BUNDLE.is_file() else b""
    allowed = without_revoked(current)
    revoked = API_TLS / "revoked.pem"
    if allowed != current or (revoked.is_file() and running_issuers() & issuer_fingerprints(revoked.read_bytes())):
        publish_trust(current, allowed)
        current = TRUST_BUNDLE.read_bytes()
    if revoked.is_file():
        finish_revocations(revoked.read_bytes())
    previous = reconcile_owned(owned, pending, current)
    request = (TRUST_INBOX / "managed.pem").read_bytes()
    requested = validate_bundle(request)
    former = issuers(previous)
    if requested.keys() == former.keys():
        return
    if former and not requested.keys() & former.keys() & issuers(current).keys():
        raise RenewalFailed("The trust proposal would remove every currently trusted Launchplane issuer.")
    after = without_revoked(merge_trust(current, previous, request))
    validate_bundle(after)
    atomic(pending, request)
    publish_trust(current, after)
    atomic(owned, request)
    clear_pending(pending)


def reconcile_owned(owned: Path, pending: Path, current: bytes) -> bytes:
    previous = owned.read_bytes() if owned.exists() else b""
    if not pending.is_file():
        return previous
    proposal = pending.read_bytes()
    publish_trust(current, current)
    proposed = issuer_fingerprints(without_revoked(proposal))
    if issuers(proposal) and proposed <= running_issuers():
        atomic(owned, proposal)
        previous = proposal
    clear_pending(pending)
    return previous


def clear_pending(pending: Path) -> None:
    pending.unlink()
    sync_directory(pending.parent)


def without_revoked(bundle: bytes) -> bytes:
    revoked = API_TLS / "revoked.pem"
    return merge_trust(bundle, revoked.read_bytes(), b"") if revoked.exists() else bundle


def publish_trust(current: bytes, after: bytes) -> None:
    if not issuers(after):
        after = (SERVER_TLS / "current" / "issuer.pem").read_bytes()
    if after != current:
        atomic(TRUST_BUNDLE, after)
        reload_listener()
    elif running_issuers() != issuer_fingerprints(after):
        reload_listener()
    if running_issuers() != issuer_fingerprints(after):
        raise RenewalFailed("The running Docker listener did not load the saved client issuers.")


def revoke_issuers(certificates: bytes) -> None:
    with (API_TLS / "trust.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        revoke_issuers_locked(certificates)


def revoke_issuers_locked(certificates: bytes) -> None:
    requested = validate_bundle(certificates)
    revoked = API_TLS / "revoked.pem"
    former = issuers(revoked.read_bytes()) if revoked.exists() else {}
    atomic(revoked, b"".join((former | requested).values()))
    current = TRUST_BUNDLE.read_bytes()
    bundle = revoked.read_bytes()
    publish_trust(current, without_revoked(current))
    finish_revocations(bundle)


def revoke_attachment() -> None:
    proof = API_TLS / "attachment-revoked"
    proposal = (TRUST_INBOX / "attachment.revoke").read_bytes()
    if proof.is_file() and proof.read_bytes() == proposal:
        return
    owned = (API_TLS / "owned.pem").read_bytes()
    revoke_issuers_locked(owned + proposal)
    atomic(proof, proposal)


def server_generation(token: str, days: int) -> Path:
    generation = SERVER_TLS / "generations" / token
    if generation.is_dir():
        return generation
    name = (SERVER_TLS / "name").read_text().strip()
    with TemporaryDirectory(dir=generation.parent) as staging:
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
        staged.replace(generation)
    sync_directory(generation.parent)
    return generation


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
        if reservation.read_bytes() != expected or (TRUST_INBOX / "attached").exists():
            raise RenewalFailed("This scratch host already has a prepared attachment. Its trust was kept.")
        check_server_identity()
        return
    atomic(SERVER_TLS / "name", name.encode())
    atomic(SERVER_TLS / "identity.json", json.dumps(identity).encode())
    atomic(API_TLS / "address", f"LAUNCHPLANE_TLS_ADDRESS={identity['address']}\n".encode())
    atomic(reservation, expected)


@dataclass(frozen=True)
class ServerTurn:
    previous: Path
    candidate: Path
    deadline: datetime


def read_server_turn(journal: Path) -> ServerTurn:
    old, new, deadline = journal.read_text().split()
    if old == new or not all(GENERATION.fullmatch(name) for name in (old, new)):
        raise RenewalFailed("The server certificate handoff record is invalid.")
    generations = SERVER_TLS / "generations"
    return ServerTurn(generations / old, generations / new, datetime.fromisoformat(deadline))


def apply_server() -> None:
    journal = SERVER_TLS / "pending"
    if journal.is_file():
        finish_server_turn(read_server_turn(journal))
        return
    request = TRUST_INBOX / "server.request"
    if not request.exists():
        return
    retry = TRUST_INBOX / "server.retry"
    if retry.is_file() and current_time() < datetime.fromisoformat(retry.read_text()):
        return
    token, *specified = request.read_text().split()
    if not GENERATION.fullmatch(token):
        raise RenewalFailed("Scratch received an invalid server certificate handoff.")
    candidate = server_generation(token, int(specified[0]) if specified else SERVER_DAYS)
    offer = TRUST_INBOX / "server.offer"
    if not offer.is_file():
        atomic(offer, token.encode() + b"\n" + (candidate / "issuer.pem").read_bytes())
    if not confirmed_server_file("server.accept", token):
        return
    previous = (SERVER_TLS / "current").resolve(strict=True)
    deadline = current_time() + timedelta(seconds=HANDOFF_SECONDS)
    atomic(journal, f"{previous.name} {token} {deadline.isoformat()}\n".encode())
    finish_server_turn(ServerTurn(previous, candidate, deadline))


def confirmed_server_file(file: str, token: str) -> bool:
    path = TRUST_INBOX / file
    return path.is_file() and path.read_text().strip() == token


def finish_server_turn(turn: ServerTurn) -> None:
    ready = TRUST_INBOX / "server.ready"
    token = turn.candidate.name
    confirmation = TRUST_INBOX / "server.confirm"
    if confirmed_server_file("server.confirm", token) and datetime.fromtimestamp(confirmation.stat().st_mtime, UTC) <= turn.deadline:
        if (SERVER_TLS / "current").resolve(strict=True) != turn.candidate:
            raise RenewalFailed("The server key to retire could not be confirmed.")
        clear_server_turn(turn.previous)
        return
    if current_time() >= turn.deadline:
        restore_server(turn)
        sys.stderr.write("Scratch restored the previous server certificate after its replacement was not confirmed in time.\n")
        return
    if ready.is_file():
        return
    generation_link(SERVER_TLS, turn.candidate)
    try:
        reload_listener()
    except RenewalFailed:
        restore_server(turn)
        raise
    pem = (turn.candidate / "cert.pem").read_text()
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    atomic(ready, f"{token} {digest}\n".encode())


def restore_server(turn: ServerTurn) -> None:
    generation_link(SERVER_TLS, turn.previous)
    reload_listener()
    atomic(TRUST_INBOX / "server.retry", (current_time() + SERVER_RETRY).isoformat().encode())
    clear_server_turn(turn.candidate)


def clear_server_turn(discard: Path) -> None:
    (discard / "cert.pem.key").unlink(missing_ok=True)
    sync_directory(discard)
    for file in ("server.request", "server.offer", "server.accept", "server.ready"):
        (TRUST_INBOX / file).unlink(missing_ok=True)
    sync_directory(TRUST_INBOX)
    (SERVER_TLS / "pending").unlink()
    sync_directory(SERVER_TLS)
    (TRUST_INBOX / "server.confirm").unlink(missing_ok=True)


def activate_attachment(address: str, root: Path) -> bool:
    approval = root / "approved"
    if not approval.is_file() or approval.read_text() != attachment_proof(root, address):
        end_attachment_access(address, root)
        raise RenewalFailed("A control administrator must approve this prepared host from the control host.")
    generations = root / "generations"
    proved = root / "activation-proved"
    if proved.is_file() and proved.read_text() == attachment_proof(root, address):
        return False
    active = (root / "current").resolve(strict=True)
    if not accepts(address, active):
        raise RenewalFailed("Docker has not accepted the prepared credential.")
    generations.chmod(0o755)
    try:
        if ready := serve_digest(address, active):
            prove_server(address, root, active, ready)
        else:
            prove_roles(address, root, active)
        stage_server(address, active, "attached", root.name)
    except RenewalFailed:
        generations.chmod(0o700)
        raise
    atomic(proved, attachment_proof(root, address).encode())
    return True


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
    try:
        apply_trust()
    finally:
        apply_server()


def main() -> None:
    scratch_actions = {
        "apply": apply_scratch,
        "check-server": check_server_identity,
        "deploy-listener": deploy_listener,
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
    if len(sys.argv) == 3 and sys.argv[1] == "revoke-issuer":
        check_server_identity()
        revoke_issuers(Path(sys.argv[2]).read_bytes())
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
