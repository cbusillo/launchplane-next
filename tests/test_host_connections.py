import ssl
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path, PurePosixPath
from socket import socket
from threading import Event, Semaphore, Thread
from time import monotonic
from typing import Any, Final

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID
from docker import DockerClient
from docker.models.containers import Container

from launchplane import docker_limits
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import NO_REPLY, NoAnswer, tar_of

ROUNDS = 5


class DockerOverTls(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, credentials: Path) -> None:
        super().__init__(("127.0.0.1", 0), Answers)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(credentials / "cert.pem", credentials / "key.pem")
        self.socket = tls.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)
        self.opened = 0
        self.ended = Semaphore(0)

    def get_request(self) -> tuple[socket, tuple[str, int]]:
        accepted = super().get_request()
        self.opened += 1
        return accepted

    def shutdown_request(self, request: socket | tuple[bytes, socket]) -> None:
        super().shutdown_request(request)
        self.ended.release()


class Answers(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # noinspection PyPep8Naming
    def do_GET(self) -> None:
        body = tar_of("route.yml", b"route") if "/archive" in self.path else b'{"Id": "proxy", "Name": "/proxy"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def credentials(tmp_path: Path) -> Path:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "docker")])
    now = datetime.now(UTC)
    issued = x509.CertificateBuilder(name, name, key.public_key(), x509.random_serial_number(), now, now + timedelta(days=1))
    issued = issued.add_extension(x509.SubjectAlternativeName([x509.IPAddress(IPv4Address("127.0.0.1"))]), critical=False)
    issued = issued.add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    issued = issued.add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
    certificate = issued.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, SHA256())
    for file in ("ca.pem", "cert.pem"):
        (tmp_path / file).write_bytes(certificate.public_bytes(Encoding.PEM))
    (tmp_path / "key.pem").write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    return tmp_path


@pytest.fixture
def docker_over_tls(credentials: Path) -> Generator[DockerOverTls]:
    with DockerOverTls(credentials) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


def test_repeated_reads_of_a_servers_routes_leave_no_connection_open(docker_over_tls: DockerOverTls, credentials: Path) -> None:
    for _ in range(ROUNDS):
        host = ContainerHost.connect(f"tcp://127.0.0.1:{docker_over_tls.server_port}", credentials)
        with closing(host.client):
            assert host.read_folder("proxy", PurePosixPath("/routes"))["route.yml"].text == "route"
    assert docker_over_tls.opened >= ROUNDS
    assert all(docker_over_tls.ended.acquire(timeout=10) for _ in range(docker_over_tls.opened))


UPGRADED: Final = b"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n"


# Takes every call and never finishes an answer: it says nothing at all, or stops once the answer has begun.
class NeverAnswers(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    begins = False
    test_is_over = Event()

    def handle_call(self) -> None:
        if self.path.endswith("/exec"):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(201)
            self.send_header("Content-Length", "13")
            self.end_headers()
            self.wfile.write(b'{"Id": "one"}')
            return
        if self.begins and "/exec/" in self.path:
            self.wfile.write(UPGRADED)
        elif self.begins:
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-Docker-Container-Path-Stat", "e30=")
            self.end_headers()
        self.test_is_over.wait()

    do_GET = do_POST = do_PUT = do_DELETE = handle_call


class BeginsAnAnswer(NeverAnswers):
    begins = True


def endless() -> Iterator[bytes]:
    while True:
        yield bytes(65536)


def one_container(client: DockerClient) -> Container:
    return Container(attrs={"Id": "one", "Name": "/one", "Config": {"Tty": False}}, client=client)


EVERY_KIND_OF_CALL: Final[dict[str, Callable[[DockerClient], Any]]] = {
    "list containers": lambda client: client.api.containers(all=True),  # pyright: ignore[reportUnknownMemberType, reportUnknownLambdaType]
    "describe a container": lambda client: client.containers.get("one"),
    "make a container": lambda client: client.containers.create("image"),
    "start": lambda client: one_container(client).start(),
    "stop": lambda client: one_container(client).stop(timeout=0),
    "remove": lambda client: one_container(client).remove(force=True),
    "wait for its end": lambda client: one_container(client).wait(),
    "wait for its end within a time": lambda client: one_container(client).wait(timeout=1),
    "read its log": lambda client: one_container(client).logs(),
    "follow its log": lambda client: list(one_container(client).logs(stream=True, follow=False)),
    "run a command": lambda client: one_container(client).exec_run(["true"]),
    "follow a command": lambda client: list(client.api.exec_start("one", stream=True, demux=True)),
    "read its files": lambda client: list(one_container(client).get_archive("/files")[0]),
    "write a file": lambda client: one_container(client).put_archive("/", b"file"),  # pyright: ignore[reportUnknownMemberType]
    "write a stream": lambda client: one_container(client).put_archive("/", endless()),  # pyright: ignore[reportUnknownMemberType]
    "read its use": lambda client: one_container(client).stats(stream=False),
    "describe an image": lambda client: client.images.get("image"),
    "list images": lambda client: client.api.images(),  # pyright: ignore[reportUnknownMemberType, reportUnknownLambdaType]
    "remove an image": lambda client: client.images.remove("image"),
    "list volumes": lambda client: client.api.volumes(),
    "make a volume": lambda client: client.volumes.create("volume"),
    "list networks": lambda client: client.api.networks(),  # pyright: ignore[reportUnknownMemberType, reportUnknownLambdaType]
    "make a network": lambda client: client.api.create_network("network"),
    "describe the server": lambda client: client.api.info(),
}


@pytest.fixture
def short_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_limits, "ANSWER_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(docker_limits.LimitedAnswers, "command_seconds", 1)


@pytest.fixture(params=[NeverAnswers, BeginsAnAnswer])
def silent_docker(request: pytest.FixtureRequest, docker_over_tls: DockerOverTls, short_limits: None) -> Generator[str]:
    docker_over_tls.RequestHandlerClass = request.param
    NeverAnswers.test_is_over.clear()
    yield f"tcp://127.0.0.1:{docker_over_tls.server_port}"
    NeverAnswers.test_is_over.set()


def test_no_kind_of_call_waits_forever_for_a_docker_that_takes_it_and_never_answers(silent_docker: str, credentials: Path) -> None:
    def ends(call: Callable[[DockerClient], Any]) -> bool:
        host = ContainerHost.connect(silent_docker, credentials)
        with closing(host.client), pytest.raises(NO_REPLY):
            call(host.client)
        return True

    callers = ThreadPoolExecutor(max_workers=len(EVERY_KIND_OF_CALL))
    began = monotonic()
    asked = {kind: callers.submit(ends, call) for kind, call in EVERY_KIND_OF_CALL.items()}
    callers.shutdown(wait=False)
    while monotonic() - began < 20 and not all(call.done() for call in asked.values()):
        Event().wait(0.1)
    assert [kind for kind, call in asked.items() if not call.done()] == []
    assert all(call.result() for call in asked.values())


def test_a_command_docker_never_finishes_is_named_with_its_server(silent_docker: str, credentials: Path) -> None:
    with closing(ContainerHost.connect(silent_docker, credentials)) as host, pytest.raises(NoAnswer) as silence:
        host.restricted = True
        host.run_in("one", ["psql"])
    assert str(silence.value).startswith(f"Running psql in one on {silent_docker} failed: ")
