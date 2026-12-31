import base64
import json
import secrets
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock
from urllib.parse import parse_qs, unquote, urlsplit

import docker
import pytest
from docker.errors import ImageNotFound
from docker.models.containers import ContainerCollection

from launchplane import host_images
from launchplane.container_host import DOCKER_API_VERSION, ContainerHost
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.instance import LaneBuild
from launchplane.job_egress import TRAEFIK_IMAGE
from launchplane.storage import DATA, OVERLAY_IMAGE, Storage
from tests.recorded_git_host import RUN, build_of

REPLIES = {
    "missing": (404, "failed to resolve reference: not found"),
    "denied": (500, "error from registry: denied\ndenied"),
    "throttled": (429, "throttled"),
    "unreachable": (500, "failed to do request: unreachable"),
    "interrupted": (200, "interrupted"),
}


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
            if registry.failure in REPLIES:
                status, message = REPLIES[registry.failure]
                reason = f"{message} {registry.password}"
                self.reply(status, {"error": reason, "message": reason})
                return
            if "/" in image and password != registry.password:
                self.reply(404, {"message": "pull access denied"})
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


def test_a_move_pulls_its_build_and_every_helper_image_once_before_it_stops_anything(
    private_host: tuple[ContainerHost, Registry],
) -> None:
    host, registry = private_host
    host.storage = Storage(str(DATA), Mock())
    target = LaneBuild(product="site", lane="testing", build=build_of(RUN), published=True)
    host.prepare_build(target)
    host.prepare_build(target)
    assert registry.pulls == [(target.build, registry.password), (OVERLAY_IMAGE, ""), (TRAEFIK_IMAGE, "")]


def read_data_folder(host: ContainerHost) -> object:
    return Storage.on(host.client, host.address, str(DATA)).filesystem()


def read_bot_state(host: ContainerHost) -> object:
    return host.run_on_bot_state("bot", ["true"])


type HelperWork = Callable[[ContainerHost], object]


@pytest.mark.parametrize(("work", "image"), [(read_data_folder, OVERLAY_IMAGE), (read_bot_state, TRAEFIK_IMAGE)])
def test_a_helper_starts_on_a_server_that_never_had_its_image(
    private_host: tuple[ContainerHost, Registry], work: HelperWork, image: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, registry = private_host

    def create(wanted: str, *_command: object, **_options: object) -> Mock:
        if wanted not in registry.present:
            raise ImageNotFound(wanted)
        return Mock(wait=Mock(return_value={"StatusCode": 0}), logs=Mock(return_value=b"data"))

    monkeypatch.setattr(ContainerCollection, "create", staticmethod(create))
    work(host)
    assert registry.pulls == [(image, "")]


def test_continuous_pull_progress_still_reaches_the_deadline_and_disconnects(
    private_host: tuple[ContainerHost, Registry], monkeypatch: pytest.MonkeyPatch
) -> None:
    host, registry = private_host
    registry.failure = "progress"
    monkeypatch.setattr(host_images, "PULL_SECONDS", 2.0)
    target = LaneBuild(product="site", lane="testing", build=build_of(RUN), published=True)
    with pytest.raises(ContainerHostError, match="deadline") as failure:
        host.prepare_build(target)
    assert not isinstance(failure.value, ContainerHostRefused)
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


@pytest.mark.parametrize("outage", ["unreachable", "throttled", "interrupted"])
def test_a_build_waits_out_a_registry_outage_and_is_then_fetched(private_host: tuple[ContainerHost, Registry], outage: str) -> None:
    host, registry = private_host
    registry.failure = outage
    target = LaneBuild(product="site", lane="testing", build=build_of(RUN), published=True)
    with pytest.raises(ContainerHostError, match=outage) as failure:
        host.prepare_build(target)
    assert not isinstance(failure.value, ContainerHostRefused)
    assert registry.password not in str(failure.value)
    registry.failure = ""
    host.prepare_build(target)
    assert target.build in registry.present


@pytest.mark.parametrize(("answer", "said"), [("missing", "not found"), ("denied", "denied")])
def test_a_build_the_registry_will_not_give_ends_its_request(
    private_host: tuple[ContainerHost, Registry], answer: str, said: str
) -> None:
    host, registry = private_host
    registry.failure = answer
    with pytest.raises(ContainerHostRefused, match=said):
        host.prepare_build(LaneBuild(product="site", lane="testing", build=build_of(RUN), published=True))


def test_only_a_build_waits_for_the_registry_and_a_helper_image_is_still_refused(
    private_host: tuple[ContainerHost, Registry],
) -> None:
    host, registry = private_host
    registry.failure = "unreachable"
    with pytest.raises(ContainerHostRefused, match="unreachable"):
        host.images.ensure("postgres:16")
