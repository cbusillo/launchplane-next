import base64
import json
import secrets
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

import docker
import pytest

from launchplane import host_images
from launchplane.container_host import DOCKER_API_VERSION, ContainerHost
from launchplane.docker_answers import ContainerHostRefused
from launchplane.instance import LaneBuild
from launchplane.record import Record, Stands
from launchplane.worker import Worker
from tests.given_secrets import NO_SECRETS
from tests.odoo_product import BUILD_B, MOVE_B
from tests.pretend_host import WEB_ADDRESS
from tests.recorded_git_host import RUN, build_of
from tests.test_updating import serving
from tests.test_worker import CALLER, kept_of


@dataclass
class Registry:
    password: str
    failure: str = ""
    present: set[str] = field(default_factory=set[str])
    pulls: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    disconnected: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)


def stream_progress(engine: BaseHTTPRequestHandler, registry: Registry) -> None:
    engine.send_response(200)
    engine.send_header("Transfer-Encoding", "chunked")
    engine.end_headers()
    payload = b'{"status":"downloading"}\n'
    try:
        while not registry.release.wait(0.05):
            engine.wfile.write(f"{len(payload):x}\r\n".encode() + payload + b"\r\n")
    except ConnectionError:
        registry.disconnected.set()


def requested_image(path: str) -> str:
    query = parse_qs(urlsplit(path).query)
    tag = query["tag"][0]
    separator = "@" if tag.startswith("sha256:") else ":"
    return query["fromImage"][0] + separator + tag


def handler(registry: Registry) -> type[BaseHTTPRequestHandler]:
    class Engine(BaseHTTPRequestHandler):
        def reply(self, status: int, body: object) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        # noinspection PyPep8Naming
        def do_GET(self) -> None:
            image = unquote(urlsplit(self.path).path).split("/images/")[1].removesuffix("/json")
            if image in registry.present:
                self.reply(200, {"Id": image})
            else:
                self.reply(404, {"message": f"No such image: {image}"})

        # noinspection PyPep8Naming
        def do_POST(self) -> None:
            image = requested_image(self.path)
            auth = self.headers.get("X-Registry-Auth")
            password = json.loads(base64.urlsafe_b64decode(auth)).get("password", "") if isinstance(auth, str) else ""
            registry.pulls.append((image, password))
            if registry.failure == "progress":
                stream_progress(self, registry)
                return
            if registry.failure == "stall":
                self.send_response(200)
                self.end_headers()
                registry.release.wait(5)
                return
            if registry.failure == "broken stream":
                self.send_response(200)
                self.send_header("Content-Length", "1000")
                self.end_headers()
                self.wfile.write(b'{"status":"downloading"}\n')
                return
            if registry.failure == "absent":
                self.reply(200, {"status": "downloaded"})
                return
            if registry.failure or password != registry.password:
                reason = f"access denied for {registry.password}"
                self.reply(403 if registry.failure == "http" else 200, {"error": reason, "message": reason})
                return
            registry.present.add(image)
            self.reply(200, {"status": "downloaded"})

    return Engine


@pytest.fixture
def private_host(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ContainerHost, Registry]]:
    registry = Registry(secrets.token_hex(16))
    monkeypatch.setenv("LAUNCHPLANE_REGISTRY", "ghcr.io")
    monkeypatch.setenv("LAUNCHPLANE_REGISTRY_USER", "reader")
    monkeypatch.setenv("LAUNCHPLANE_REGISTRY_PASSWORD", registry.password)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler(registry)) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        address = f"http://127.0.0.1:{server.server_port}"
        client = docker.DockerClient(base_url=address, version=DOCKER_API_VERSION)
        try:
            yield ContainerHost(client, address), registry
        finally:
            registry.release.set()
            server.shutdown()
            thread.join()
            client.close()


@pytest.mark.parametrize(
    ("failure", "why"),
    [("http", "denied"), ("stream", "denied"), ("broken stream", "incomplete"), ("stall", "deadline"), ("absent", "no such image")],
)
def test_a_failed_fetch_ends_the_updating_move_with_its_reason_while_the_original_keeps_serving(
    private_host: tuple[ContainerHost, Registry], record: Record, failure: str, why: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, registry = private_host
    lanes, proxy, original = serving()
    registry.failure = failure
    proxy.host.prepare_build = host.prepare_build
    monkeypatch.setattr(host_images, "PULL_SECONDS", 2.0 if failure == "stall" else 3.0)
    image = BUILD_B.build
    request = record.write(MOVE_B, CALLER, None)
    assert Worker(record, lanes, NO_SECRETS).work_next()
    kept = kept_of(record, request.id)
    assert kept.stands is Stands.FAILED and len(kept.attempts) == 1
    assert kept.error and image in kept.error and why in kept.error.lower() and registry.password not in kept.error
    assert registry.pulls == [(image, registry.password)]
    assert proxy.loaded_to(WEB_ADDRESS) == original and not proxy.host.actions


def test_a_verified_cold_image_is_pulled_once_and_checked_on_the_host(private_host: tuple[ContainerHost, Registry]) -> None:
    host, registry = private_host
    target = LaneBuild(product="site", lane="testing", build=build_of(RUN), published=True)
    host.prepare_build(target)
    host.prepare_build(target)
    assert registry.pulls == [(target.build, registry.password)]


def test_continuous_pull_progress_still_reaches_the_deadline_and_disconnects(
    private_host: tuple[ContainerHost, Registry], monkeypatch: pytest.MonkeyPatch
) -> None:
    host, registry = private_host
    registry.failure = "progress"
    monkeypatch.setattr(host_images, "PULL_SECONDS", 2.0)
    target = LaneBuild(product="site", lane="testing", build=build_of(RUN), published=True)
    with pytest.raises(ContainerHostRefused, match="deadline"):
        host.prepare_build(target)
    assert registry.disconnected.wait(2)
    assert registry.pulls == [(target.build, registry.password)]


@pytest.mark.parametrize(("domain", "published"), [("ghcr.io.example", True), ("ghcr.io", False)])
def test_only_a_verified_request_to_its_registry_gets_the_private_login(
    private_host: tuple[ContainerHost, Registry], domain: str, *, published: bool
) -> None:
    host, registry = private_host
    image = build_of(RUN).replace("ghcr.io/", f"{domain}/")
    with pytest.raises(ContainerHostRefused, match="denied"):
        host.prepare_build(LaneBuild(product="site", lane="testing", build=image, published=published))
    assert registry.pulls == [(image, "")]
