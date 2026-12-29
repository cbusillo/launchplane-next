import io
import json
import os
import socket
import sys
from collections.abc import Generator
from contextlib import closing, contextmanager, redirect_stdout
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import sleep
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import docker
import requests
import urllib3
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID
from docker.models.containers import Container
from docker.types import EndpointSpec

from launchplane import steps
from launchplane.act import Cancelled, Lanes, ReleaseWriteCheck, Scope
from launchplane.adoption import read_old_site
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import tar_of
from launchplane.instance import LaneBuild, OldSite, PageFailure, PageState, new_generation, web_address_of
from launchplane.prepare_serving_route import Site, prepare
from launchplane.product import Product
from launchplane.proxy import BACK_SOON_PAGE, INSTANCE_HEADER, TRAEFIK_IMAGE, TraefikProxy, public_ingress
from launchplane.record import Gate
from launchplane.steps import MoveResult, Outcome
from launchplane.telling import Witness

RELAY_PORT = 8025
KEYS = {"operator": "fixture-operator-key", "saved": "fixture-saved-key"}

RELAY = """
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Relay(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        key = KEYS.get(self.headers["X-Key"])
        if key:
            sys.stdout.write(f"{body} {key}\\n")
        self.send_response(204 if key else 401)
        self.end_headers()

    def log_message(self, *args):
        pass

ThreadingHTTPServer(("", PORT), Relay).serve_forever()
"""
SITE = """
import os, signal, sys, threading, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if BUILD == "leaky":
    sys.exit("could not sign in with " + os.environ["MAIL_KEY"])

class Site(BaseHTTPRequestHandler):
    def answer(self, status, text):
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer(200, BUILD)

    def do_POST(self):
        message = self.rfile.read(int(self.headers["Content-Length"]))
        try:
            sent = urllib.request.Request(RELAY, data=message, headers={"X-Key": os.environ["MAIL_KEY"]})
            urllib.request.urlopen(sent, timeout=5).close()
            self.answer(200, "sent")
        except (OSError, KeyError):
            self.answer(502, "not sent")

    def log_message(self, *args):
        pass

server = ThreadingHTTPServer(("", 80), Site)
server.daemon_threads = False
signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
server.serve_forever()
server.server_close()
"""


@dataclass
class Forms:
    origin: str
    address: str
    told_sent: list[str] = field(default_factory=list[str])
    told_failed: list[str] = field(default_factory=list[str])
    unanswered: list[str] = field(default_factory=list[str])
    served_by: list[str] = field(default_factory=list[str])

    def send(self) -> str:
        message = uuid4().hex
        try:
            answer = requests.post(self.origin, data=message, headers={"Host": self.address}, timeout=10, verify=False)  # noqa: S501
            if (served := answer.headers.get(INSTANCE_HEADER, "")) not in self.served_by[-1:]:
                self.served_by.append(served)
            told = {(200, "sent"): self.told_sent, (502, "not sent"): self.told_failed}.get(
                (answer.status_code, answer.text), self.unanswered
            )
        except requests.RequestException:
            told = self.unanswered
        told.append(message)
        return message

    @contextmanager
    def throughout(self) -> Generator[None]:
        over = Event()

        def visit() -> None:
            while not over.wait(0.05):
                self.send()

        visitor = Thread(target=visit)
        visitor.start()
        try:
            yield
        finally:
            over.set()
            visitor.join()


@dataclass
class Website:
    host: ContainerHost
    proxy: TraefikProxy
    product: str
    relay: Container
    forms: Forms
    images: dict[str, str]
    description: Product = field(default_factory=Product)

    @property
    def lanes(self) -> Lanes:
        return Lanes(self.host, self.proxy, lambda _name: self.description)

    def move(
        self,
        build: str,
        selected: Product,
        *,
        first: bool = False,
        rollback: bool = False,
        old_site: OldSite | None = None,
        witness: Witness | None = None,
    ) -> MoveResult:
        lane = self.lanes.read(Scope(lane=(self.product, "production"))).lane(self.product, "production")
        original, self.description = self.description, selected
        by = witness or Witness(generation=new_generation(), attempt=1)
        public_host = lane.route.public_host
        result = self.lanes.move_with_backup(
            LaneBuild(
                product=self.product,
                lane="production",
                build=self.images[build],
                settings_revision=selected.settings_revision,
                public_host=public_host,
            ),
            by.generation,
            by.attempt,
            by,
            old_site=old_site,
            previous_public_host=public_host,
            first_production=first,
            backup=(1, lambda _step: None),
            check_host_backup=lambda: None,
            original=None if first else original,
            original_instance=lane.active,
            requested_rollback=rollback,
            writes=ReleaseWriteCheck(lambda _position: None, lambda _position: None),
        )
        if result.outcome is not Outcome.SWITCHED:
            self.description = original
        return result

    def received(self) -> dict[str, str]:
        lines = self.relay.logs(stderr=False).decode().splitlines()
        assert len(lines) == len({line.split()[0] for line in lines}), "A form arrived twice."
        return dict(line.split() for line in lines)

    def check_forms(self, build: str, key: str) -> None:
        page = requests.get(self.forms.origin, headers={"Host": self.forms.address}, timeout=10, verify=False)  # noqa: S501
        assert page.text == build, page.text
        latest = self.forms.send()
        told_sent = set(self.forms.told_sent)
        received = self.received()
        for _ in range(20):
            if told_sent <= received.keys():
                break
            sleep(0.25)
            received = self.received()
        lost = told_sent - received.keys()
        assert not lost, f"{len(lost)} visitors were told their form was sent, and it never arrived."
        assert not self.forms.unanswered, f"{len(self.forms.unanswered)} visitors got no answer to their form."
        assert latest in told_sent
        assert received[latest] == key
        report = {
            "build": build,
            "key": key,
            "told sent": len(told_sent),
            "told it failed": len(self.forms.told_failed),
            "unanswered": len(self.forms.unanswered),
        }
        print(json.dumps(report), flush=True)  # noqa: T201

    def remove(self) -> None:
        self.lanes.retire(self.product, "production", witness=Witness(generation=new_generation(), attempt=1))
        final = self.lanes.read(Scope(lane=(self.product, "production"))).lane(self.product, "production")
        assert not final.instances
        assert not final.route.names


@contextmanager
def website(
    host: ContainerHost, proxy: TraefikProxy, base: str, relay_host: str, origin: str, address: str = ""
) -> Generator[Website]:
    urllib3.disable_warnings()
    product = f"form-proof-{uuid4().hex[:10]}"
    images: dict[str, str] = {}
    with closing(host.client):
        host.images.ensure(base, published=True)
        relay = host.client.containers.run(
            base,
            ["-u", "-c", f"KEYS, PORT = { ({value: name for name, value in KEYS.items()})!r}, {RELAY_PORT}\n{RELAY}"],
            entrypoint=["python3"],
            name=f"{product}-relay",
            ports={f"{RELAY_PORT}/tcp": RELAY_PORT},
            detach=True,
        )
        try:
            for build in ("one", "two", "leaky"):
                code = f"BUILD, RELAY = {build!r}, 'http://{relay_host}:{RELAY_PORT}'\n{SITE}"
                recipe = f"FROM {base}\nUSER 0\nENTRYPOINT {json.dumps(['python3', '-u', '-c', code])}\nCMD []\n"
                images[build] = f"launchplane-test-{product}:{build}"
                host.client.images.build(fileobj=io.BytesIO(recipe.encode()), tag=images[build], network_mode="none", rm=True)
            site = Website(host, proxy, product, relay, Forms(origin, address or web_address_of(product, "production")), images)
            try:
                yield site
            finally:
                site.remove()
        finally:
            relay.remove(force=True)
            for image in images.values():
                host.client.images.remove(image, force=True)


def keep_out_of_sight(site: Website, *shown: str) -> None:
    for image in site.images.values():
        built = site.host.client.images.get(image)
        shown = (*shown, json.dumps(built.attrs), json.dumps(built.history()))
    assert not [key for key in KEYS.values() if any(key in text for text in shown)]


def exercise_settings(base: str) -> None:
    host = ContainerHost.from_environment()
    origin = public_ingress(host.address, None)
    relay_host = socket.gethostbyname(str(urlsplit(host.address).hostname))
    assert origin
    proxy = TraefikProxy(host, attached_address=host.address)
    with TemporaryDirectory() as folder, website(host, proxy, base, relay_host, origin) as site:
        root = Path(folder).resolve()
        os.environ.update(
            {
                "LAUNCHPLANE_PRODUCTION_SETTINGS_DIR": f"{root}/operator",
                "LAUNCHPLANE_ODOO_SETTINGS_DIR": f"{root}/versions",
            }
        )
        for path, key in ((f"operator/{site.product}/production", "operator"), (f"versions/{site.product}/next", "saved")):
            (root / path).mkdir(parents=True)
            (root / path / "mail-key").write_text(KEYS[key])
        declared = Product(production_settings={"MAIL_KEY": "mail-key"})
        assert site.move("one", declared, first=True).outcome is Outcome.SWITCHED
        site.check_forms("one", "operator")

        saved = declared.model_copy(update={"odoo_bundle": "next"})
        with site.forms.throughout():
            changed = site.move("one", saved)
            assert changed.outcome is Outcome.SWITCHED, changed
        site.check_forms("one", "saved")

        with site.forms.throughout():
            refused = site.move("leaky", saved)
        assert refused.outcome is Outcome.CHECK_FAILED, refused
        site.check_forms("one", "saved")
        assert KEYS["saved"] in str(refused), "The failing build no longer shows its key, so nothing was hidden."
        recorded = Gate(site.host).clean(refused.model_dump(mode="json"))
        keep_out_of_sight(site, json.dumps(recorded))

        for build, rollback in (("two", False), ("one", True)):
            with site.forms.throughout():
                moved = site.move(build, saved, rollback=rollback)
                assert moved.outcome is Outcome.SWITCHED, moved
            site.check_forms(build, "saved")


# A website that keeps notes and a job that signs one note a second, each saying which private values its process has.
NOTES = """
import json, os, signal, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import psycopg2

def run(statement, *values):
    with psycopg2.connect(connect_timeout=3) as connection, connection.cursor() as cursor:
        cursor.execute(statement, values)
        return cursor.fetchall() if cursor.description else []

has = json.dumps({name: os.environ[name] for name in ("SITE_KEY", "JOB_KEY", "ADDRESS") if name in os.environ})

class Notes(BaseHTTPRequestHandler):
    def answer(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        notes = [body for [body] in run("SELECT body FROM notes ORDER BY id")]
        [[jobs]] = run("SELECT coalesce((SELECT has FROM jobs ORDER BY id DESC LIMIT 1), 'null')")
        self.answer({"site": json.loads(has), "job": json.loads(jobs), "notes": notes})

    def do_POST(self):
        run("INSERT INTO notes (body) VALUES (%s)", self.rfile.read(int(self.headers["Content-Length"])).decode())
        self.answer("kept")

    def log_message(self, *args):
        pass

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
if sys.argv[1:] == ["job"]:
    while True:
        run("INSERT INTO jobs (has) VALUES (%s)", has)
        time.sleep(1)
if "SITE_KEY" not in os.environ:
    sys.exit("This site needs its key.")
run("CREATE TABLE IF NOT EXISTS notes (id serial PRIMARY KEY, body text NOT NULL)")
run("CREATE TABLE IF NOT EXISTS jobs (id serial PRIMARY KEY, has text NOT NULL)")
ThreadingHTTPServer(("", 80), Notes).serve_forever()
"""
KEY_FILES = {"SITE_KEY": "site-key", "ADDRESS": "address", "JOB_KEY": "job-key"}


def keys_saying(word: str) -> dict[str, str]:
    return {name: f"fixture-{word}-{file}" for name, file in KEY_FILES.items()}


@dataclass
class NotesSite:
    host: ContainerHost
    proxy: TraefikProxy
    product: str
    image: str
    origin: str
    description: Product
    data_sets: set[str | None] = field(default_factory=set[str | None])

    def lanes(self, description: Product) -> Lanes:
        return Lanes(self.host, self.proxy, lambda _name: description)

    def move(self, lane: str, description: Product, *, first: bool = False) -> None:
        by = Witness(generation=new_generation(), attempt=1)
        lanes = self.lanes(description)
        active = lanes.read(Scope(lane=(self.product, lane))).lane(self.product, lane).active
        target = LaneBuild(
            product=self.product, lane=lane, build=self.image, settings_revision=description.settings_revision_for(lane)
        )
        if lane != "production":
            result = lanes.move(target, by.generation, by.attempt, by)
        else:
            with patch.object(self.host, "require_merge_snapshot"):
                result = lanes.move_with_backup(
                    target,
                    by.generation,
                    by.attempt,
                    by,
                    first_production=first,
                    backup=(1, lambda _step: None),
                    check_host_backup=lambda: None,
                    original=None if first else self.description,
                    original_instance=active,
                    settings_only=not first,
                    writes=ReleaseWriteCheck(lambda _position: None, lambda _position: None),
                )
            self.description = description
            self.data_sets.add(result.data_set)
        assert result.outcome is Outcome.SWITCHED, result

    def ask(self, lane: str, note: str = "") -> dict[str, Any]:
        headers = {"Host": web_address_of(self.product, lane)}
        method = "POST" if note else "GET"
        answer = requests.request(method, self.origin, data=note, headers=headers, timeout=10, verify=False)  # noqa: S501
        answer.raise_for_status()
        return {} if note else answer.json()

    def check(self, lane: str, site: dict[str, str], job: dict[str, str], notes: list[str]) -> None:
        said: dict[str, Any] = {}
        for _ in range(40):
            said = self.ask(lane)
            if said["job"] == job:
                break
            sleep(0.5)
        assert said == {"site": site, "job": job, "notes": notes}
        print(json.dumps({"lane": lane} | said), flush=True)  # noqa: T201

    def environments(self, lane: str) -> str:
        filters: dict[str, str | list[str] | bool] = {"label": f"launchplane.product={self.product}"}
        found = self.host.client.containers.list(all=True, filters=filters)
        return json.dumps([part.attrs["Config"] for part in found if part.labels["launchplane.lane"] == lane])

    def remove(self) -> None:
        for lane in ("testing", "production"):
            lanes, scope = self.lanes(self.description), Scope(lane=(self.product, lane))
            lanes.retire(self.product, lane, witness=Witness(generation=new_generation(), attempt=1))
            data = lanes.read(scope).lane(self.product, lane).data_sets
            for pair in sorted(data, key=lambda item: item.copy_of is None):
                by = Witness(generation=new_generation(), attempt=1)
                lanes.retire(self.product, lane, delete_data_set=pair.data_set, witness=by)
            left = lanes.read(scope).lane(self.product, lane)
            assert not [*left.instances, *left.background_services, *left.data_sets, *left.route.names]


def exercise_database_keys(base: str) -> None:
    urllib3.disable_warnings()
    host = ContainerHost.from_environment()
    origin = public_ingress(host.address, None)
    assert origin
    product = f"notes-proof-{uuid4().hex[:10]}"
    image = f"launchplane-test-{product}:one"
    command = ["python3", "-u", "-c", NOTES]
    declared = Product.model_validate(
        {
            "database": {"image": "postgres:18-alpine"},
            "production_settings": {name: KEY_FILES[name] for name in ("SITE_KEY", "ADDRESS")},
            "background_service": {"command": ["job"], "production_settings": {"JOB_KEY": "job-key"}},
        }
    )
    with TemporaryDirectory() as folder, closing(host.client):
        root = Path(folder).resolve()
        for setting, path, word in (
            ("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", f"operator/{product}/production", "first"),
            ("LAUNCHPLANE_ODOO_SETTINGS_DIR", f"versions/{product}/original", "first"),
            ("LAUNCHPLANE_ODOO_SETTINGS_DIR", f"versions/{product}/next", "next"),
            ("LAUNCHPLANE_TEST_SETTINGS_DIR", f"test/{product}/testing", "test"),
        ):
            os.environ[setting] = str(root / path.partition("/")[0])
            (root / path).mkdir(parents=True)
            for name, value in keys_saying(word).items():
                (root / path / KEY_FILES[name]).write_text(value)
        (root / "test" / product / "testing" / "address").unlink()
        host.images.ensure(base, published=True)
        recipe = f"FROM {base}\nUSER 0\nENTRYPOINT {json.dumps(command)}\nCMD []\n"
        host.client.images.build(fileobj=io.BytesIO(recipe.encode()), tag=image, network_mode="none", rm=True)
        site = NotesSite(host, TraefikProxy(host, attached_address=host.address), product, image, origin, declared)
        try:
            exercise_notes(site, declared)
        finally:
            site.remove()
            host.client.images.remove(image, force=True)


def exercise_notes(site: NotesSite, declared: Product) -> None:
    def parts(saying: str, *site_keys: str) -> tuple[dict[str, str], dict[str, str]]:
        keys = keys_saying(saying)
        return {name: keys[name] for name in site_keys}, {"JOB_KEY": keys["JOB_KEY"]}

    notes: list[str] = []
    site.move("production", declared, first=True)
    for version, word in (("", "first"), ("next", "next"), ("original", "first")):
        if version:
            site.move("production", declared.model_copy(update={"odoo_bundle": version}))
        site.check("production", *parts(word, "SITE_KEY", "ADDRESS"), notes)
        notes.append(f"written while the keys were {version or 'the first ones'}")
        site.ask("production", notes[-1])
    site.check("production", *parts("first", "SITE_KEY", "ADDRESS"), notes)
    assert len(site.data_sets) == 1, site.data_sets

    site.move("testing", declared)
    site.check("testing", *parts("test", "SITE_KEY"), [])
    environments = site.environments("testing")
    assert not [value for word in ("first", "next") for value in keys_saying(word).values() if value in environments]


ADDRESS = "form.example.invalid"
OLD, FRONT, INGRESS = "old-web", "old-front", "old-ingress"
REGISTRY_IMAGE = "registry:2"
TAKEOVER_BASE = "python:3.14-alpine"
TAKEOVER_IMAGES = (TAKEOVER_BASE, REGISTRY_IMAGE, TRAEFIK_IMAGE, BACK_SOON_PAGE.image)
OLD_ROUTES = f"""
tls: {{stores: {{default: {{defaultCertificate: {{certFile: /old/cert.pem, keyFile: /old/key.pem}}}}}}}}
http:
  routers:
    site: {{rule: Host(`{ADDRESS}`), entryPoints: [websecure], service: site, tls: {{}}}}
  services:
    site: {{loadBalancer: {{servers: [{{url: "http://{OLD}:80"}}]}}}}
"""


# A site as another tool runs it: a Swarm service behind that tool's own proxy, which holds the public port.
@dataclass
class OldTool:
    host: ContainerHost
    front: Container

    def write(self, name: str, text: str) -> None:
        assert self.front.put_archive("/old", tar_of(name, text.encode()))  # pyright: ignore[reportUnknownMemberType]
        self.run("mv", f"/old/{name}", f"/old/routes/{name}")
        sleep(3)

    def run(self, *command: str) -> None:
        result = self.front.exec_run(list(command))
        assert result.exit_code == 0, result.output

    def forget(self, name: str) -> None:
        self.run("rm", f"/old/routes/{name}")
        sleep(3)


@contextmanager
def old_tool(host: ContainerHost, folder: Path) -> Generator[OldTool]:
    client = host.client
    client.swarm.init(advertise_addr="127.0.0.1")
    client.networks.create(INGRESS, driver="overlay", attachable=True)
    key, name = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ADDRESS)])
    issued = x509.CertificateBuilder(name, name, key.public_key(), x509.random_serial_number())
    issued = issued.not_valid_before(datetime.now(UTC) - timedelta(days=1)).not_valid_after(datetime.now(UTC) + timedelta(days=1))
    signed = issued.add_extension(x509.SubjectAlternativeName([x509.DNSName(ADDRESS)]), critical=False).sign(key, hashes.SHA256())
    (folder / "cert.pem").write_bytes(signed.public_bytes(Encoding.PEM))
    (folder / "key.pem").write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    os.environ["CURL_CA_BUNDLE"] = str(folder / "cert.pem")
    front = client.containers.create(
        TRAEFIK_IMAGE,
        [
            "--entrypoints.websecure.address=:443",
            "--entrypoints.traefik.address=127.0.0.1:8080",
            "--api.insecure=true",
            "--providers.file.directory=/old/routes",
            "--providers.file.watch=true",
        ],
        name=FRONT,
        network=INGRESS,
        ports={"443/tcp": 443},
        volumes={FRONT: {"bind": "/old/routes", "mode": "rw"}},
    )
    try:
        for name in ("cert.pem", "key.pem"):
            assert front.put_archive("/old", tar_of(name, (folder / name).read_bytes()))  # pyright: ignore[reportUnknownMemberType]
        front.start()
        tool = OldTool(host, front)
        tool.write("site.yml", OLD_ROUTES)
        yield tool
    finally:
        front.remove(force=True)
        client.swarm.leave(force=True)


def publish(site: Website) -> None:
    client = site.host.client
    client.containers.run(REGISTRY_IMAGE, name="old-registry", ports={"5000/tcp": ("127.0.0.1", 5000)}, detach=True)
    for build, image in tuple(site.images.items()):
        name = f"127.0.0.1:5000/{site.product}"
        client.images.get(image).tag(name, build)
        for _ in range(20):
            answer: object = client.images.push(name, build)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if "errorDetail" not in str(answer):  # pyright: ignore[reportUnknownArgumentType]
                break
            sleep(0.5)
        digests: list[str] = client.images.get(f"{name}:{build}").attrs["RepoDigests"]
        site.images[build] = next(digest for digest in digests if digest.startswith(f"{name}@"))


class Killed(BaseException):
    pass


# The worker is lost right after the host took this step, so its reply never arrives.
@dataclass
class KilledAfter:
    step: type[steps.Event]
    to: str = ""

    @contextmanager
    def happens(self) -> Generator[None]:
        taken = Lanes.take

        def take(lanes: Lanes, action: steps.Action, witness: Witness, *, behind_back_soon: bool = False) -> steps.Event:
            event = taken(lanes, action, witness, behind_back_soon=behind_back_soon)
            if isinstance(event, self.step) and (not self.to or getattr(event, "to", "") == self.to):
                raise Killed
            return event

        with patch.object(Lanes, "take", take):
            yield


def take_over(site: Website, selected: Product, killed: KilledAfter, *, cancel: bool = False) -> MoveResult | None:
    lane = site.lanes.read(Scope(lane=(site.product, "production"), storage=False)).lane(site.product, "production")
    old_site = read_old_site(site.host, lane, site.images["one"])
    assert old_site is not None
    assert old_site.container == OLD
    generation, restore = new_generation(), site.description
    try:
        with killed.happens():
            site.move("one", selected, first=True, old_site=old_site, witness=Witness(generation=generation, attempt=1))
    except Killed:
        site.description = restore
    else:
        raise AssertionError(f"The takeover never reached {killed.step.__name__}.")
    again = Witness(generation=generation, attempt=2, cancel_asked=lambda: cancel)
    try:
        return site.move("one", selected, first=True, old_site=old_site, witness=again)
    except Cancelled:
        site.description = restore
        return None


def went_back(site: Website) -> None:
    lane = site.lanes.read(Scope(lane=(site.product, "production"), storage=False)).lane(site.product, "production")
    assert (lane.route.sends_visitors_to, lane.instances) == (OLD, ())
    site.check_forms("one", "operator")
    assert site.forms.served_by[-1] == OLD


# The new site answers Launchplane's private check, and its public page is wrong.
def public_page_is_wrong() -> Any:  # noqa: ANN401 the type of a patch is private to its module
    public = TraefikProxy.why_web_address_fails

    def visit(proxy: TraefikProxy, address: str, container: str, port: int = 80, health_path: str = "/") -> PageFailure | None:
        failure = public(proxy, address, container, port, health_path)
        return failure if container == OLD else PageFailure(PageState.WRONG, "The fixture's public page is wrong.", container)

    return patch.object(TraefikProxy, "why_web_address_fails", visit)


def exercise_takeover(base: str) -> None:
    client = docker.DockerClient(base_url="unix:///var/run/docker.sock")
    host = ContainerHost(client, "/var/run/docker.sock")
    for image in TAKEOVER_IMAGES:
        if not host.images.has_image(image):
            client.images.pull(image)
    proxy = TraefikProxy(host, direct_origin="https://127.0.0.1")
    gateway = str(client.networks.get("bridge").attrs["IPAM"]["Config"][0]["Gateway"])
    with (
        TemporaryDirectory() as folder,
        website(host, proxy, base, gateway, "https://127.0.0.1", ADDRESS) as site,
        old_tool(host, Path(folder)) as tool,
    ):
        root = Path(folder).resolve()
        os.environ["LAUNCHPLANE_PRODUCTION_SETTINGS_DIR"] = str(root)
        (root / site.product / "production").mkdir(parents=True)
        (root / site.product / "production" / "mail-key").write_text(KEYS["operator"])
        publish(site)
        # A container guest may not use Swarm's kernel load balancer, so the service's name leads to its container.
        client.services.create(  # pyright: ignore[reportUnknownMemberType]
            site.images["one"],
            name=OLD,
            networks=[INGRESS],
            env=[f"MAIL_KEY={KEYS['operator']}"],
            endpoint_spec=EndpointSpec(mode="dnsrr"),
        )
        for _ in range(60):
            if requests.get(site.forms.origin, headers={"Host": ADDRESS}, timeout=10, verify=False).ok:  # noqa: S501
                break
            sleep(1)
        site.check_forms("one", "operator")

        facts = {"docker_id": client.info()["ID"], "address": f"https://{ADDRESS}", "web": OLD, "web_port": 80, "events": False}
        old = Site.model_validate(
            facts | {"product": site.product, "ingress": FRONT, "routers": ("site@file",), "overlay": INGRESS, "health": "/"}
        )
        override = f"{old.rule_name}.yml"
        declared = Product(production_settings={"MAIL_KEY": "mail-key"})
        with site.forms.throughout():
            staged = io.StringIO()
            with redirect_stdout(staged):
                prepare(host, old, None)
            tool.write(override, staged.getvalue())
            prepare(host, old, "https://127.0.0.1")
            went_back(site)

            assert take_over(site, declared, KilledAfter(steps.StartInstance), cancel=True) is None
            went_back(site)

            with public_page_is_wrong():
                returned = take_over(site, declared, KilledAfter(steps.EditRoute, OLD))
            assert returned is not None
            assert returned.outcome is Outcome.PUBLIC_CHECK_FAILED, returned
            went_back(site)

            taken = take_over(site, declared, KilledAfter(steps.Switched))
            assert taken is not None
            assert taken.outcome is Outcome.SWITCHED, taken
            site.check_forms("one", "operator")
            assert site.forms.served_by[-1] == taken.container_receiving_visitors

            # The old site still runs, so the operator can lead the address straight to it, and back.
            tool.forget(override)
            site.check_forms("one", "operator")
            assert site.forms.served_by[-1] == ""
            tool.write(override, staged.getvalue())
            site.check_forms("one", "operator")
            assert site.forms.served_by[-1] == taken.container_receiving_visitors

            for build, rollback in (("two", False), ("one", True)):
                moved = site.move(build, declared, rollback=rollback)
                assert moved.outcome is Outcome.SWITCHED, moved
                site.check_forms(build, "operator")
        site.check_forms("one", "operator")
        assert not site.forms.told_failed
        print(json.dumps({"served by": site.forms.served_by}), flush=True)  # noqa: T201


if __name__ == "__main__":
    cases = {"settings": exercise_settings, "database": exercise_database_keys, "takeover": exercise_takeover}
    cases[sys.argv[1]](sys.argv[2])
