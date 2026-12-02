import hashlib
import http.client
import socket
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

RENEW_BEFORE = timedelta(days=10)
RENEWAL_STALE = timedelta(minutes=3)
DOCKER_POLICY = Path("/opt/project/docker-policy")


@dataclass(frozen=True)
class ServerCertificate:
    digest: str
    expires: datetime
    issuer: bytes


def server_certificate(address: str, credentials: Path, timeout: float = 5) -> ServerCertificate:
    endpoint = urlsplit(address)
    if not endpoint.hostname or not endpoint.port:
        raise ValueError("The Docker TLS address needs a hostname and port.")
    context = web_tls_context(credentials)
    with (
        socket.create_connection((endpoint.hostname, endpoint.port), timeout=timeout) as socket_handle,
        context.wrap_socket(socket_handle, server_hostname=endpoint.hostname) as connection,
    ):
        certificate = connection.getpeercert(binary_form=True)
        details = connection.getpeercert()
        expiry = details.get("notAfter") if details else None
        chain = connection.get_verified_chain()
        if not certificate or not isinstance(expiry, str) or len(chain) != 2:
            raise ValueError("The Docker API did not present a leaf and a verified issuer.")
        return ServerCertificate(
            hashlib.sha256(certificate).hexdigest(), datetime.fromtimestamp(ssl.cert_time_to_seconds(expiry), UTC), chain[-1]
        )


def web_tls_context(credentials: Path) -> ssl.SSLContext:
    credentials = credentials.resolve(strict=True)
    context = ssl.create_default_context(cafile=credentials / "ca.pem")
    context.load_cert_chain(credentials / "cert.pem", credentials / "key.pem")
    return context


def check_listener_policy(address: str, credentials: Path) -> None:
    endpoint = urlsplit(address)
    hostname, port = endpoint.hostname, endpoint.port
    if not hostname or not port:
        raise ValueError("The Docker TLS address needs a hostname and port.")
    expected = hashlib.sha256(DOCKER_POLICY.read_bytes()).hexdigest()
    connection = http.client.HTTPSConnection(hostname, port, timeout=2, context=web_tls_context(credentials))
    try:
        connection.request("GET", "/_ping")
        with connection.getresponse() as answer:
            if answer.status != 200 or answer.getheader("X-Launchplane-Policy") != expected:
                raise ValueError("The Docker API listener is serving a different access policy. Control administrator acts next.")
    except http.client.HTTPException as error:
        raise OSError("The Docker API did not return a listener policy.") from error
    finally:
        connection.close()
    try:
        with socket.create_connection((hostname, 2376), timeout=2):
            raise ValueError("The previous Docker API listener still accepts connections. Control administrator acts next.")
    except ConnectionRefusedError:
        return
