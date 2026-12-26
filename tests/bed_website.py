import io
import json
import os
import socket
import sys
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from urllib.parse import urlsplit
from uuid import uuid4

import requests
import urllib3
from docker.models.containers import Container

from launchplane.act import Lanes, ReleaseWriteCheck, Scope
from launchplane.container_host import ContainerHost
from launchplane.instance import LaneBuild, new_generation, web_address_of
from launchplane.product import Product
from launchplane.proxy import TraefikProxy, public_ingress
from launchplane.record import Gate
from launchplane.steps import MoveResult, Outcome
from launchplane.telling import Witness

RELAY_PORT = 8025
KEYS = {"operator": "fixture-operator-key", "saved": "fixture-saved-key"}

RELAY = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Relay(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        key = KEYS.get(self.headers["X-Key"])
        if key:
            print(body, key, flush=True)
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

    def send(self) -> str:
        message = uuid4().hex
        try:
            answer = requests.post(self.origin, data=message, headers={"Host": self.address}, timeout=10, verify=False)  # noqa: S501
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
    product: str
    relay: Container
    forms: Forms
    images: dict[str, str]
    description: Product = field(default_factory=Product)

    @property
    def lanes(self) -> Lanes:
        proxy = TraefikProxy(self.host, attached_address=self.host.address)
        return Lanes(self.host, proxy, lambda _name: self.description)

    def move(self, build: str, selected: Product, *, first: bool = False, rollback: bool = False) -> MoveResult:
        lane = self.lanes.read(Scope(lane=(self.product, "production"))).lane(self.product, "production")
        original, self.description = self.description, selected
        generation = new_generation()
        result = self.lanes.move_with_backup(
            LaneBuild(
                product=self.product,
                lane="production",
                build=self.images[build],
                settings_revision=selected.settings_revision,
            ),
            generation,
            1,
            Witness(generation=generation, attempt=1),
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
        received = self.received()
        lost = set(self.forms.told_sent) - received.keys()
        assert not lost, f"{len(lost)} visitors were told their form was sent, and it never arrived."
        assert latest in self.forms.told_sent
        assert received[latest] == key
        report = {
            "build": build,
            "key": key,
            "told sent": len(self.forms.told_sent),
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
def website(base: str) -> Generator[Website]:
    urllib3.disable_warnings()
    host = ContainerHost.from_environment()
    product = f"form-proof-{uuid4().hex[:10]}"
    images: dict[str, str] = {}
    with closing(host.client):
        host.images.ensure(base, published=True)
        relay_host = socket.gethostbyname(str(urlsplit(host.address).hostname))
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
            origin = public_ingress(host.address, None)
            assert origin
            site = Website(host, product, relay, Forms(origin, web_address_of(product, "production")), images)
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
    with TemporaryDirectory() as folder, website(base) as site:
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


if __name__ == "__main__":
    exercise_settings(sys.argv[1])
