import ssl
from collections.abc import Generator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path, PurePosixPath
from threading import Event, Thread

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import tar_of

ROUNDS = 5


class DockerOverTls(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, credentials: Path) -> None:
        super().__init__(("127.0.0.1", 0), Answers)
        self.ended: list[Event] = []
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(credentials / "cert.pem", credentials / "key.pem")


class Answers(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: DockerOverTls

    def setup(self) -> None:
        self.ended = Event()
        self.server.ended.append(self.ended)
        self.request = self.server.tls.wrap_socket(self.request, server_side=True)
        super().setup()

    def finish(self) -> None:
        super().finish()
        self.ended.set()

    def do_GET(self) -> None:
        body = tar_of("route.yml", b"route") if "/archive" in self.path else b'{"Id": "proxy", "Name": "/proxy"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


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
    assert len(docker_over_tls.ended) >= ROUNDS
    left_open = [ended for ended in docker_over_tls.ended if not ended.wait(1)]
    assert not left_open
