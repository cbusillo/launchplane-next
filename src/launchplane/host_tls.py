import hashlib
import socket
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

RENEW_BEFORE: Final = timedelta(days=10)
RENEWAL_STALE: Final = timedelta(minutes=3)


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
