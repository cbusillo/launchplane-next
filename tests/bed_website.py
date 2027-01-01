import io
import json
import os
import socket
import subprocess
import sys
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager, redirect_stdout, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from importlib import import_module
from itertools import groupby, pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import quote, urlsplit
from uuid import uuid4

import docker
import psycopg
import requests
import urllib3
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID
from docker.errors import ImageNotFound
from docker.models.containers import Container
from docker.models.networks import Network
from docker.types import EndpointSpec, IPAMConfig, IPAMPool, Mount

from launchplane import host_images, proxy_swap, steps
from launchplane.act import Cancelled, Lanes, ReleaseWriteCheck, Scope, Stopped
from launchplane.adoption import (
    SWARM_SERVICE_LABEL,
    Adoption,
    prepare_rehearsal,
    read_adoption,
    read_old_site,
    source_parts,
)
from launchplane.container_host import ContainerHost, HelperContainer
from launchplane.docker_answers import ContainerHostError, tar_of
from launchplane.instance import LaneBuild, OldSite, PageFailure, PageState, new_generation, web_address_of
from launchplane.prepare_serving_route import PreparationError, Site, prepare
from launchplane.product import BackgroundService, Database, Product
from launchplane.proxy import BACK_SOON_PAGE, INSTANCE_HEADER, PROXY, PROXY_NAME, TRAEFIK_IMAGE, TraefikProxy, public_ingress
from launchplane.record import Gate
from launchplane.steps import MoveResult, Outcome
from launchplane.storage import DATA, OVERLAY_IMAGE
from launchplane.telling import Witness

RELAY_PORT = 8025
KEYS = {"operator": "fixture-operator-key", "saved": "fixture-saved-key", "stranger": "fixture-stranger-key"}
ADDONS = "/odoo/addons,/opt/project/addons,/opt/launchplane/addons,/opt/extra_addons"

RELAY = """
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Relay(BaseHTTPRequestHandler):
    def do_GET(self):
        account = KEYS.get(self.headers["X-Key"], "").encode()
        print("asked for", account.decode(), file=sys.stderr, flush=True)
        self.send_response(200 if account else 401)
        self.send_header("Content-Length", str(len(account)))
        self.end_headers()
        self.wfile.write(account)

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
# Each invented website's own check. The key works for any account the relay knows, and the site means only some of them.
CHECK = """
import os, sys, urllib.request

def end_as_check(key, *meant):
    if sys.argv[1:] == ["check"]:
        asked = urllib.request.Request("http://accounts.fixture:8025", headers={"X-Key": os.environ[key]})
        account = urllib.request.urlopen(asked, timeout=5).read().decode()
        print("checked with", os.environ[key], flush=True)
        sys.exit(0 if account in meant else 1)

"""
SITE = """
end_as_check("MAIL_KEY", "operator", "saved")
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
        # As a web server that takes an underscore for a hyphen.
        said = [value for name, value in self.headers.items() if name.replace("_", "-").lower() == "x-forwarded-for"]
        self.answer(200, ", ".join(said) if self.path == "/visitor" else BUILD)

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


def accounts_check(address: str) -> dict[str, Any]:
    endpoint = {"hostname": "accounts.fixture", "address": address, "port": RELAY_PORT, "private": True}
    return {"command": ["check"], "endpoint": endpoint}


def release_worker() -> Any:  # noqa: ANN401
    if "/odoo" not in sys.path:
        sys.path.insert(0, "/odoo")
    import_module("odoo.tools").config.parse_config([f"--addons-path={ADDONS}"])
    import_module("odoo.modules.module").initialize_sys_path()
    return import_module("odoo.addons.launchplane.self_move").BedLanes


# What the release worker itself decides must be checked, from the files and the two descriptions.
def destinations_to_check(host: ContainerHost, target: LaneBuild, selected: Product, serving: Product | None) -> Any:  # noqa: ANN401
    return release_worker().changed_destinations(host, target, selected, serving)


@dataclass
class Forms:
    origin: str
    address: str
    told_sent: list[str] = field(default_factory=list[str])
    told_failed: list[str] = field(default_factory=list[str])
    unanswered: list[str] = field(default_factory=list[str])
    served_by: list[str] = field(default_factory=list[str])
    sent_at: list[float] = field(default_factory=list[float])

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
        if told is self.told_sent:
            self.sent_at.append(monotonic())
        return message

    # How long no visitor could send a form while `action` ran.
    def pause_during(self, action: Callable[[], object]) -> float:
        self.wait_for_answer()
        first = len(self.sent_at) - 1
        action()
        self.wait_for_answer()
        sent = self.sent_at[first:]
        return round(max(after - before for before, after in pairwise(sent)), 1)

    def wait_for_answer(self) -> None:
        seen = len(self.sent_at)
        for _ in range(600):
            if len(self.sent_at) > seen + 1:
                return
            sleep(0.1)
        raise AssertionError("No visitor could send a form for a minute.")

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
        public_host = lane.route.public_host
        target = LaneBuild(
            product=self.product,
            lane="production",
            build=self.images[build],
            settings_revision=selected.settings_revision,
            public_host=public_host,
        )
        checks = destinations_to_check(self.host, target, selected, None if first else self.description)
        original, self.description = self.description, selected
        by = witness or Witness(generation=new_generation(), attempt=1)
        result = self.lanes.move_with_backup(
            target,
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
            destination_checks=checks,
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
    host: ContainerHost,
    proxy: TraefikProxy,
    base: str,
    relay_host: str,
    origin: str,
    address: str = "",
    *,
    page: str = CHECK + SITE,
    python: str = "python3",
) -> Generator[Website]:
    urllib3.disable_warnings()
    product = f"form-proof-{uuid4().hex[:10]}"
    images: dict[str, str] = {}
    with closing(host.client):
        host.images.ensure(base, published=True)
        relay = host.client.containers.run(
            base,
            ["-u", "-c", f"KEYS, PORT = { ({value: name for name, value in KEYS.items()})!r}, {RELAY_PORT}\n{RELAY}"],
            entrypoint=[python],
            name=f"{product}-relay",
            ports={f"{RELAY_PORT}/tcp": RELAY_PORT},
            detach=True,
        )
        try:
            for build in ("one", "two", "leaky"):
                code = f"BUILD, RELAY = {build!r}, 'http://{relay_host}:{RELAY_PORT}'\n{page}"
                recipe = f"FROM {base}\nUSER 0\nENTRYPOINT {json.dumps([python, '-u', '-c', code])}\nCMD []\n"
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
                with suppress(ImageNotFound):
                    host.client.images.remove(image, force=True)


def keep_out_of_sight(site: Website, *shown: str) -> None:
    for image in site.images.values():
        built = site.host.client.images.get(image)
        shown = (*shown, json.dumps(built.attrs), json.dumps(built.history()))
    assert not [key for key in KEYS.values() if any(key in text for text in shown)]


def check_wrong_key(refused: MoveResult, name: str, relay: Container, account: str) -> None:
    assert refused.outcome is Outcome.NOT_UPDATED, refused
    assert relay.logs(stdout=False).decode().splitlines()[-1:] == [f"asked for {account}"]
    assert f"The private check for {name} did not confirm the production destination." in str(refused.error), refused
    assert not [value for value in (*KEYS.values(), *keys_saying("wrong").values()) if value in str(refused)]


def check_missing_check(move: Callable[[], object]) -> None:
    refusal = ""
    try:
        move()
    except Stopped as error:
        refusal = str(error)
    assert "read-only check for the production destination" in refusal, refusal or "It was released without a check."


CLAIMED = "198.51.100.77"
CALL = """
import http.client, ssl, sys
link = http.client.HTTPSConnection(sys.argv[1], timeout=5, context=ssl._create_unverified_context())
try:
    claims = {"X-Forwarded-For": sys.argv[3], "X_Forwarded_For": "198.51.100.78"}
    link.request("GET", "/visitor", headers={"Host": sys.argv[2], **claims})
    answer = link.getresponse()
    print(answer.status, answer.read().decode())
except OSError:
    print("no connection")
"""


# An outside door is on a private network. Anyone else could write any address they like into the same header.
def only_a_door_is_believed(client: docker.DockerClient, web_address: str) -> None:
    proxy = client.containers.get(PROXY_NAME)

    def called(network: Network, server: str) -> str:
        command = ["python", "-c", CALL, server, web_address, CLAIMED]
        seen: bytes = client.containers.run(TAKEOVER_BASE, command, network=network.name, remove=True)
        return seen.decode().strip()

    with caller_network(client, "10.213.7.0/24") as door:
        assert called(door, "10.213.7.1") == f"200 {CLAIMED}"
    with caller_network(client, "203.0.113.0/24") as internet:
        # Docker hides the address of a caller on the server itself, so this one calls the proxy and not the server.
        internet.connect(proxy, ipv4_address="203.0.113.9")  # pyright: ignore[reportUnknownMemberType]
        try:
            assert called(internet, "203.0.113.9") == "200"
        finally:
            internet.disconnect(proxy)  # pyright: ignore[reportUnknownMemberType]
    with caller_network(client, "2001:db8:15::/64") as internet:
        assert called(internet, "[2001:db8:15::1]") == "no connection"


# The installed worker looks for cut-off proxy updates all the time, and would undo one it doesn't know of.
@contextmanager
def proxy_turn() -> Generator[None]:
    release_worker()
    turn = import_module("odoo.addons.launchplane.proxy_updates").PROXY_TURN
    password = Path("/run/secrets/odoo_password").read_text().strip()
    with closing(
        psycopg.connect(host="/var/run/postgresql", dbname="launchplane_odoo", user="odoo", password=password, autocommit=True)
    ) as connection:
        connection.execute("SELECT pg_advisory_lock(%s, %s)", turn)
        yield


def updates_its_proxy(site: Website) -> None:
    def update(wanted: HelperContainer) -> None:
        with patch.object(proxy_swap, "PROXY", wanted):
            before = proxy_swap.read_answers(site.proxy, site.lanes)
            proxy_swap.replace_proxy(site.host, before, lambda: proxy_swap.read_answers(site.proxy, site.lanes))

    def update_and_go_back(wanted: HelperContainer) -> None:
        try:
            update(wanted)
        except proxy_swap.SwapFailed:
            return
        raise AssertionError("A proxy that can't work was kept.")

    def with_flag(flag: str) -> HelperContainer:
        return replace(PROXY, command=[*PROXY.command, flag])

    with proxy_turn(), site.forms.throughout():
        away = {
            "to other settings": site.forms.pause_during(lambda: update(with_flag("--log.level=INFO"))),
            "to today's": site.forms.pause_during(lambda: update(PROXY)),
            "back from one that can't start": site.forms.pause_during(lambda: update_and_go_back(with_flag("--no.such.flag=1"))),
        }
    print(json.dumps({"seconds away while the proxy was replaced": away}), flush=True)  # noqa: T201
    assert proxy_swap.runs_as(site.host.client.containers.get(PROXY_NAME), PROXY)
    assert max(away.values()) < 10, away


@contextmanager
def caller_network(client: docker.DockerClient, subnet: str) -> Generator[Network]:
    pools = IPAMConfig(pool_configs=[IPAMPool(subnet=subnet)])
    network = client.networks.create(f"caller-{uuid4().hex[:8]}", ipam=pools, enable_ipv6=":" in subnet)
    try:
        yield network
    finally:
        network.remove()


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
        for path, key in (
            (f"operator/{site.product}/production", "operator"),
            (f"versions/{site.product}/next", "saved"),
            (f"versions/{site.product}/wrong", "stranger"),
        ):
            (root / path).mkdir(parents=True)
            (root / path / "mail-key").write_text(KEYS[key])
        facts = {"production_settings": {"MAIL_KEY": "mail-key"}}
        declared = Product.model_validate(facts | {"production_destinations": {"mail-key": accounts_check(relay_host)}})
        assert site.move("one", declared, first=True).outcome is Outcome.SWITCHED
        site.check_forms("one", "operator")

        saved = declared.model_copy(update={"odoo_bundle": "next"})
        with site.forms.throughout():
            changed = site.move("one", saved)
            assert changed.outcome is Outcome.SWITCHED, changed
        site.check_forms("one", "saved")

        with site.forms.throughout():
            wrong = saved.model_copy(update={"odoo_bundle": "wrong"})
            check_wrong_key(site.move("one", wrong), "mail-key", site.relay, "stranger")
            check_missing_check(lambda: site.move("one", wrong.model_copy(update={"production_destinations": {"mail-key": None}})))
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
        only_a_door_is_believed(host.client, site.forms.address)
        updates_its_proxy(site)


# A website that keeps notes and a job that signs one note a second, each saying which private values its process has.
NOTES = """
end_as_check("JOB_KEY", "shop")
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

    def move(self, lane: str, description: Product, *, first: bool = False) -> MoveResult:
        by = Witness(generation=new_generation(), attempt=1)
        lanes = self.lanes(description)
        active = lanes.read(Scope(lane=(self.product, lane))).lane(self.product, lane).active
        target = LaneBuild(
            product=self.product, lane=lane, build=self.image, settings_revision=description.settings_revision_for(lane)
        )
        if lane != "production":
            result = lanes.move(target, by.generation, by.attempt, by)
        else:
            checks = destinations_to_check(self.host, target, description, None if first else self.description)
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
                    destination_checks=checks,
                    writes=ReleaseWriteCheck(lambda _position: None, lambda _position: None),
                )
            if result.outcome is Outcome.SWITCHED:
                self.description = description
                self.data_sets.add(result.data_set)
        return result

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
    command = ["python3", "-u", "-c", CHECK + NOTES]
    declared = Product.model_validate(
        {
            "database": {"image": "postgres:18-alpine"},
            "production_settings": {name: KEY_FILES[name] for name in ("SITE_KEY", "ADDRESS")},
            "background_service": {"command": ["job"], "production_settings": {"JOB_KEY": "job-key"}},
            "production_destinations": {"job-key": accounts_check(socket.gethostbyname(str(urlsplit(host.address).hostname)))},
        }
    )
    accounts = {keys_saying(word)["JOB_KEY"]: account for word, account in (("first", "shop"), ("next", "shop"), ("wrong", "other"))}
    with TemporaryDirectory() as folder, closing(host.client):
        root = Path(folder).resolve()
        for setting, path, word in (
            ("LAUNCHPLANE_PRODUCTION_SETTINGS_DIR", f"operator/{product}/production", "first"),
            ("LAUNCHPLANE_ODOO_SETTINGS_DIR", f"versions/{product}/original", "first"),
            ("LAUNCHPLANE_ODOO_SETTINGS_DIR", f"versions/{product}/next", "next"),
            ("LAUNCHPLANE_ODOO_SETTINGS_DIR", f"versions/{product}/wrong", "wrong"),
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
        relay = host.client.containers.run(
            base,
            ["-u", "-c", f"KEYS, PORT = {accounts!r}, {RELAY_PORT}\n{RELAY}"],
            entrypoint=["python3"],
            name=f"{product}-relay",
            ports={f"{RELAY_PORT}/tcp": RELAY_PORT},
            detach=True,
        )
        try:
            exercise_notes(site, declared, relay)
        finally:
            relay.remove(force=True)
            site.remove()
            host.client.images.remove(image, force=True)


def exercise_notes(site: NotesSite, declared: Product, relay: Container) -> None:
    def parts(saying: str, *site_keys: str) -> tuple[dict[str, str], dict[str, str]]:
        keys = keys_saying(saying)
        return {name: keys[name] for name in site_keys}, {"JOB_KEY": keys["JOB_KEY"]}

    notes: list[str] = []

    def put(lane: str, description: Product, *, first: bool = False) -> None:
        moved = site.move(lane, description, first=first)
        assert moved.outcome is Outcome.SWITCHED, moved

    put("production", declared, first=True)
    for version, word in (("", "first"), ("next", "next"), ("original", "first")):
        if version:
            put("production", declared.model_copy(update={"odoo_bundle": version}))
        site.check("production", *parts(word, "SITE_KEY", "ADDRESS"), notes)
        notes.append(f"written while the keys were {version or 'the first ones'}")
        site.ask("production", notes[-1])
    wrong = declared.model_copy(update={"odoo_bundle": "wrong"})
    check_wrong_key(site.move("production", wrong), "job-key", relay, "other")
    check_missing_check(lambda: site.move("production", wrong.model_copy(update={"production_destinations": {"job-key": None}})))
    site.check("production", *parts("first", "SITE_KEY", "ADDRESS"), notes)
    assert len(site.data_sets) == 1, site.data_sets

    put("testing", declared)
    site.check("testing", *parts("test", "SITE_KEY"), [])
    environments = site.environments("testing")
    assert not [value for word in ("first", "next", "wrong") for value in keys_saying(word).values() if value in environments]


ADDRESS = "form.example.invalid"
OLD, FRONT, INGRESS = "old-web", "old-front", "old-ingress"
REGISTRY_IMAGE = "registry:2"
TAKEOVER_BASE = "python:3.14-alpine"
TAKEOVER_DATABASE = "postgres:18-alpine"
TAKEOVER_IMAGES = (TAKEOVER_BASE, REGISTRY_IMAGE, TRAEFIK_IMAGE, BACK_SOON_PAGE.image, OVERLAY_IMAGE, TAKEOVER_DATABASE)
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

    def address(self) -> str:
        self.front.reload()
        return str(self.front.attrs["NetworkSettings"]["Networks"][INGRESS]["IPAddress"])

    # A server restart hands out the overlay's addresses again, and this proxy rarely gets its own back.
    def restart_elsewhere(self) -> None:
        before, network = self.address(), self.host.client.networks.get(INGRESS)
        self.front.stop()
        network.disconnect(self.front)  # pyright: ignore[reportUnknownMemberType]
        network.connect(self.front)  # pyright: ignore[reportUnknownMemberType]
        self.front.start()
        assert self.address() != before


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


# Another product's container on the shared network could name any visitor it likes.
def refuses_a_neighbor(host: ContainerHost, site: Site) -> None:
    neighbor = host.client.containers.run(TAKEOVER_BASE, ["sleep", "infinity"], name="bakery-web", network=INGRESS, detach=True)
    try:
        prepare(host, site, None)
    except PreparationError as refusal:
        assert "bakery-web" in str(refusal), refusal
    else:
        raise AssertionError("The preparation accepted another product on the shared network.")
    finally:
        neighbor.remove(force=True)
    assert host.find_container("launchplane-proxy") is None


def visitor_seen(site: Website) -> str:
    for _ in range(20):
        with suppress(requests.RequestException):
            answer = requests.get(f"{site.forms.origin}/visitor", headers={"Host": ADDRESS}, timeout=5, verify=False)  # noqa: S501
            if answer.ok and INSTANCE_HEADER in answer.headers:
                return answer.text
        sleep(1)
    raise AssertionError("The site did not answer through both proxies.")


def staged_site(site: Website) -> tuple[str, Site]:
    facts = {"docker_id": site.host.client.info()["ID"], "address": f"https://{ADDRESS}", "web": OLD, "web_port": 80}
    behind = {"ingress": FRONT, "routers": ("site@file",), "overlay": INGRESS, "health": "/", "events": False}
    old = Site.model_validate(facts | behind | {"product": site.product})
    return f"{old.rule_name}.yml", old


def publish(site: Website) -> Container:
    client = site.host.client
    registry = client.containers.run(REGISTRY_IMAGE, name="old-registry", ports={"5000/tcp": ("127.0.0.1", 5000)}, detach=True)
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
    return registry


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
    host = ContainerHost(client, "unix:///var/run/docker.sock")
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

        override, old = staged_site(site)
        declared = Product(production_settings={"MAIL_KEY": "mail-key"})
        with site.forms.throughout():
            refuses_a_neighbor(host, old)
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
        visitor = visitor_seen(site)
        assert visitor
        tool.restart_elsewhere()
        assert visitor_seen(site) == visitor
        print(json.dumps({"served by": site.forms.served_by}), flush=True)  # noqa: T201


OLD_JOB = f"{OLD}-job"
DB, PROJECT, VOLUME, LOGIN, PASSWORD = "old-db", "old-site", "old-db-data", "shop_owner", "in$vented/1"
CLUSTER = "/var/lib/postgresql/18/docker"
SHOP = """
import os, signal, socket, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import psycopg2

def run(statement, *values):
    with psycopg2.connect(os.environ.get("DATABASE_URL", ""), connect_timeout=3) as connection, connection.cursor() as cursor:
        cursor.execute(statement, values)

class Shop(BaseHTTPRequestHandler):
    def answer(self, statement, values, text):
        try:
            run(statement, *values)
            status, body = 200, text.encode()
        except psycopg2.Error:
            status, body = 502, b"not sent"
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer("SELECT 1", (), BUILD)

    def do_POST(self):
        message = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.answer("INSERT INTO entries (body) VALUES (%s)", (message,), "sent")

    def log_message(self, *args):
        pass

while True:
    try:
        run("CREATE TABLE IF NOT EXISTS entries (id bigserial PRIMARY KEY, body text NOT NULL)")
        run("CREATE TABLE IF NOT EXISTS job_runs (id bigserial PRIMARY KEY, ran_by text NOT NULL)")
        break
    except psycopg2.Error:
        time.sleep(0.2)
if sys.argv[1:] == ["job"]:
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    while os.environ["PLATFORM_INSTANCE"] == "prod":
        run("INSERT INTO job_runs (ran_by) VALUES (%s)", socket.gethostname())
        time.sleep(0.2)
server = ThreadingHTTPServer(("", 80), Shop)
server.daemon_threads = False
signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
server.serve_forever()
server.server_close()
"""
SEED = """
CREATE TABLE orders (id bigserial PRIMARY KEY, total numeric(9, 2), details jsonb, placed timestamptz);
INSERT INTO orders (total, details, placed)
SELECT n / 7.0, jsonb_build_object('note', 'order ' || n), timestamptz '2026-01-01' + n * interval '1 minute'
FROM generate_series(1, 5000) n;
CREATE SCHEMA billing;
CREATE TABLE billing.charges (id serial PRIMARY KEY, order_id bigint REFERENCES orders (id), paid boolean);
INSERT INTO billing.charges (order_id, paid) SELECT n, n % 2 = 0 FROM generate_series(1, 1200) n;
SELECT setval('billing.charges_id_seq', 9000);
CREATE TABLE never_used (id int);
"""
FINGERPRINTS = r"""
SELECT format('SELECT %L, count(*), md5(coalesce(string_agg(t::text, chr(10) ORDER BY t::text), %L)) FROM %I.%I t',
              schemaname || '.' || tablename, '', schemaname, tablename)
FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema') AND tablename NOT IN ('entries', 'job_runs')
ORDER BY 1 \gexec
SELECT sequencename, last_value FROM pg_sequences WHERE sequencename NOT IN ('entries_id_seq', 'job_runs_id_seq') ORDER BY 1;
"""


def docker_command(*arguments: str, given: str = "") -> str:
    result = subprocess.run(["docker", *arguments], input=given, capture_output=True, text=True, check=False)  # noqa: S603, S607
    assert result.returncode == 0, f"docker {arguments[0]} {arguments[1]}: {result.stderr}"
    return result.stdout


def ask_database(container: str, login: str, database: str, statements: str) -> list[str]:
    psql = ("psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", login, "-d", database)
    return docker_command("exec", "-i", container, *psql, given=statements).splitlines()


# The host operator's script, run as they run it.
@dataclass
class Pair:
    client: docker.DockerClient
    script: str

    def tasks(self, service: str) -> list[Container]:
        return self.client.containers.list(filters={"label": f"{SWARM_SERVICE_LABEL}={service}"})

    def run(self, action: str) -> None:
        arguments = (action, OLD, DB, *(["job"] if action == "swap" else []))
        subprocess.run([sys.executable, "-", *arguments], input=self.script, text=True, check=True, timeout=300)  # noqa: S603


def start_swarm_pair(site: Website, postgres: str, script: str) -> Pair:
    client = site.host.client
    dnsrr = EndpointSpec(mode="dnsrr")
    address = f"DATABASE_URL=postgresql://{LOGIN}:{quote(PASSWORD, safe='')}@{DB}:5432/shop"
    settings = [f"POSTGRES_USER={LOGIN}", f"POSTGRES_PASSWORD={PASSWORD}", "POSTGRES_DB=unused"]
    mounts = [Mount(CLUSTER, VOLUME)]
    client.services.create(postgres, name=DB, networks=[INGRESS], env=settings, mounts=mounts, endpoint_spec=dnsrr)  # pyright: ignore[reportUnknownMemberType]
    pair = Pair(client, script)
    # While the image sets a new cluster up, its server answers on the socket only and then restarts.
    for _ in range(180):
        if (tasks := pair.tasks(DB)) and not tasks[0].exec_run(["pg_isready", "-h", "127.0.0.1", "-U", LOGIN]).exit_code:
            break
        sleep(0.5)
    task = str(pair.tasks(DB)[0].id)
    ask_database(task, LOGIN, "unused", "CREATE DATABASE shop;")
    ask_database(task, LOGIN, "shop", SEED)
    client.services.create(site.images["one"], name=OLD, networks=[INGRESS], env=[address], endpoint_spec=dnsrr)  # pyright: ignore[reportUnknownMemberType]
    return pair


def entries_in(site: Website, container: str, login: str, database: str) -> list[str]:
    for _ in range(60):
        if site.forms.send() in site.forms.told_sent:
            break
        sleep(1)
    else:
        raise AssertionError("The site saved no form for a minute.")
    told = set(site.forms.told_sent)
    entries = ask_database(container, login, database, "SELECT body FROM entries ORDER BY id;")
    assert len(entries) == len(set(entries))
    lost = told.difference(entries)
    assert not lost, f"{len(lost)} visitors were told their form was sent, and it is not in the database."
    return entries


# Which containers ran the job, in turn. A second scheduler beside the first shows a name twice.
def turns_at_the_job(container: str, login: str, database: str, expected: str) -> list[str]:
    turns: list[str] = []
    for _ in range(60):
        turns = [name for name, _ in groupby(ask_database(container, login, database, "SELECT ran_by FROM job_runs ORDER BY id;"))]
        if turns and turns[-1] == expected:
            break
        sleep(0.5)
    assert turns[-1:] == [expected], turns
    assert len(turns) == len(set(turns)), turns
    return turns


WRITE_PROFILE = """
import pathlib, sys
folder = pathlib.Path(sys.argv[1])
folder.mkdir(mode=0o700, exist_ok=True)
(folder / "source.json").write_text(sys.argv[2])
"""


def rehearse(site: Website, postgres: str) -> Adoption:
    client, host = site.host.client, site.host
    serving = {
        "project": PROJECT,
        "database": client.containers.get(DB).id,
        "web": client.containers.get(OLD).id,
        "jobs": [client.containers.get(OLD_JOB).id],
    }
    arguments = ["python3", "-c", WRITE_PROFILE, f"/data/adopt-{site.product}", json.dumps({"serving": serving})]
    client.containers.run(OVERLAY_IMAGE, arguments, volumes={str(DATA): {"bind": "/data", "mode": "rw"}}, remove=True)
    lane = site.lanes.read(Scope(lane=(site.product, "production"), storage=False)).lane(site.product, "production")
    address, settings, build = f"https://{ADDRESS}", site.description.settings_revision, site.images["one"]
    prepare_rehearsal(
        host,
        lane,
        registration=1,
        build=build,
        address=address,
        settings=settings,
        image=postgres,
        keeps_files=False,
        hold=lambda: None,
    )
    proof = read_adoption(host, lane, registration=1, build=build, address=address, settings=settings)
    assert proof is not None
    return proof


# The worker's own takeover. The bed has no backup server and no request record, so those two stand in.
def adopt(site: Website, proof: Adoption, killed: KilledAfter, *, cancel: bool = False) -> MoveResult | None:
    bed_lanes = release_worker()
    store = Mock()
    store.release_recovery.return_value = (None, ReleaseWriteCheck(lambda _position: None, lambda _position: None))
    store.release_permission.return_value = None
    accepted = Mock(switch_recorded=False, description=site.description)
    accepted.invitation.registration = 1
    target = LaneBuild(product=site.product, lane="production", build=proof.build)
    generation, lanes = new_generation(), bed_lanes(site.host, site.proxy, store)

    def attempt(number: int) -> MoveResult:
        by = Witness(generation=generation, attempt=number, cancel_asked=lambda: cancel and number > 1)
        return lanes.adopt_on_host(site.lanes, site.host, target, accepted, proof, by)

    def check_backup(source: ContainerHost, *_facts: object, paused: bool) -> None:
        source_parts(source, proof, paused=paused)

    with (
        patch.object(lanes, "check_legacy_backup", check_backup),
        patch.object(bed_lanes, "bind_legacy_storage"),
        patch.object(lanes, "require_release_start"),
    ):
        try:
            with killed.happens():
                attempt(1)
        except Killed:
            pass
        else:
            raise AssertionError(f"The takeover never reached {killed.step.__name__}.")
        try:
            return attempt(2)
        except Cancelled:
            return None


# What the stopped old database holds, read from a copy so that the original stays as the takeover left it.
def read_old_database(client: docker.DockerClient, postgres: str) -> tuple[list[str], list[str]]:
    name = f"{VOLUME}-read"
    command = f"cp -a /old/. {CLUSTER}/ && exec docker-entrypoint.sh postgres"
    volumes = {VOLUME: {"bind": "/old", "mode": "ro"}, name: {"bind": CLUSTER, "mode": "rw"}}
    reader = client.containers.run(
        postgres, ["-c", command], entrypoint=["sh"], name=name, network_mode="none", volumes=volumes, detach=True
    )
    try:
        for _ in range(60):
            if reader.exec_run(["pg_isready", "-U", LOGIN, "-d", "shop"]).exit_code == 0:
                break
            sleep(0.5)
        bodies = ask_database(name, LOGIN, "shop", "SELECT body FROM entries ORDER BY id;")
        return ask_database(name, LOGIN, "shop", FINGERPRINTS), bodies
    finally:
        reader.remove(force=True, v=True)
        client.volumes.get(name).remove()


def exercise_database(base: str, postgres: str, script: str) -> None:
    client = docker.DockerClient(base_url="unix:///var/run/docker.sock")
    host = ContainerHost(client, "unix:///var/run/docker.sock", storage_root=str(DATA))
    for image in TAKEOVER_IMAGES:
        if not host.images.has_image(image):
            client.images.pull(image)
    proxy = TraefikProxy(host, direct_origin="https://127.0.0.1")
    gateway = str(client.networks.get("bridge").attrs["IPAM"]["Config"][0]["Gateway"])
    python = "/venv/bin/python"
    with (
        TemporaryDirectory() as folder,
        website(host, proxy, base, gateway, "https://127.0.0.1", ADDRESS, page=SHOP, python=python) as site,
        old_tool(host, Path(folder)) as tool,
    ):
        site.description = Product(database=Database(image=postgres), background_service=BackgroundService(command=["job"]))
        publish(site)
        pair = start_swarm_pair(site, postgres, script)
        forms, pauses = site.forms, dict[str, float]()
        with forms.throughout():
            forms.wait_for_answer()
            [task] = pair.tasks(DB)
            before = ask_database(str(task.id), LOGIN, "shop", FINGERPRINTS)

            pauses["swap to plain containers"] = forms.pause_during(lambda: pair.run("swap"))
            docker_command("service", "scale", "--detach", f"{DB}=1", f"{OLD}=1")
            sleep(5)
            assert not pair.tasks(DB) + pair.tasks(OLD), "Swarm started a second copy beside the plain pair."
            entries_in(site, DB, LOGIN, "shop")
            pauses["undo the swap"] = forms.pause_during(lambda: pair.run("undo"))
            [task] = pair.tasks(DB)
            entries_in(site, str(task.id), LOGIN, "shop")
            assert ask_database(str(task.id), LOGIN, "shop", FINGERPRINTS) == before
            pair.run("swap")

            override, old = staged_site(site)
            staged = io.StringIO()
            with redirect_stdout(staged):
                prepare(host, old, None)
            tool.write(override, staged.getvalue())
            prepare(host, old, "https://127.0.0.1")

            proofs: list[Adoption] = []
            unsent = len(forms.told_failed) + len(forms.unanswered)
            pauses["practice"] = forms.pause_during(lambda: proofs.append(rehearse(site, postgres)))
            assert len(forms.told_failed) + len(forms.unanswered) == unsent, "The practice kept a visitor from sending a form."
            [proof] = proofs
            assert proof.keeps_files is False
            pauses["takeover cancelled before the switch"] = forms.pause_during(
                lambda: adopt(site, proof, KilledAfter(steps.StartInstance), cancel=True)
            )
            entries_in(site, DB, LOGIN, "shop")
            assert forms.served_by[-1] == OLD
            assert ask_database(DB, LOGIN, "shop", FINGERPRINTS) == before
            runs = "SELECT count(*) FROM job_runs;"
            [ran] = ask_database(DB, LOGIN, "shop", runs)
            sleep(2)
            assert int(ask_database(DB, LOGIN, "shop", runs)[0]) > int(ran), "The old site came back without its job."

            proof = rehearse(site, postgres)
            results: list[MoveResult | None] = []
            pauses["takeover"] = forms.pause_during(lambda: results.append(adopt(site, proof, KilledAfter(steps.Switched))))
            [taken] = results
            assert taken is not None
            assert taken.outcome is Outcome.SWITCHED, taken
            assert forms.served_by[-1] == taken.container_receiving_visitors
        lane = site.lanes.read(Scope(lane=(site.product, "production"))).lane(site.product, "production")
        [database] = lane.databases
        after = ask_database(database.container, "postgres", "app", FINGERPRINTS)
        entries = entries_in(site, database.container, "postgres", "app")
        [job] = lane.background_services
        turns = turns_at_the_job(database.container, "postgres", "app", str(client.containers.get(job.container).short_id))
        old_tables, old_entries = read_old_database(client, postgres)
        assert after == old_tables == before
        assert entries[: len(old_entries)] == old_entries
        assert {client.containers.get(name).status for name in (DB, OLD, OLD_JOB)} == {"exited"}
        assert len(turns) == 3, "The job must run in the first swap, in the second one and at Launchplane."
        assert turns[1] == client.containers.get(OLD_JOB).short_id
        report = {
            "tables and sequences, the same before and after": after,
            "entries at the pause": len(old_entries),
            "entries now": len(entries),
            "last entry before the pause is in the new database": old_entries[-1] in entries,
            "containers that ran the job, one after another": turns,
            "seconds no form could be sent": pauses,
            "seconds the practice load took": round(proof.pause_seconds, 1),
        }
        print(json.dumps(report, indent=1), flush=True)  # noqa: T201


PLAIN_PAGE = """
from http.server import BaseHTTPRequestHandler, HTTPServer

class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(BUILD)))
        self.end_headers()
        self.wfile.write(BUILD.encode())

HTTPServer(("", 80), Page).serve_forever()
"""


def clean_up(site: Website, needed: set[str]) -> list[str]:
    with patch.object(host_images, "JUST_FETCHED", timedelta(0)):
        unused = site.host.images.unused({site.images["one"].partition("@")[0]})
        gone = [image for image in unused if site.host.images.remove(image, lambda image=image: image in needed)]
    return [build for build, image in site.images.items() if image in gone]


@contextmanager
def image_lost_once_fetched(site: Website, build: str) -> Generator[list[str]]:
    taken, lost = Lanes.take, list[str]()

    def take(lanes: Lanes, action: steps.Action, witness: Witness, *, behind_back_soon: bool = False) -> steps.Event:
        event = taken(lanes, action, witness, behind_back_soon=behind_back_soon)
        if isinstance(event, steps.PrepareBuild) and not lost:
            site.host.client.images.remove(site.images[build])
            lost.append(build)
        return event

    with patch.object(Lanes, "take", take):
        yield lost


def exercise_way_back(base: str) -> None:
    host = ContainerHost.from_environment()
    client = host.client
    origin = public_ingress(host.address, None)
    relay_host = socket.gethostbyname(str(urlsplit(host.address).hostname))
    assert origin
    host.images.ensure(REGISTRY_IMAGE)
    proxy = TraefikProxy(host, attached_address=host.address)
    with website(host, proxy, base, relay_host, origin, page=PLAIN_PAGE) as site:
        tags = [*site.images.values()]
        registry = publish(site)
        try:
            for build, tag in zip(site.images, tags, strict=True):
                client.images.remove(tag)
                client.images.remove(f"127.0.0.1:5000/{site.product}:{build}")
                host.images.ensure(site.images[build])
            for build in ("one", "two"):
                with image_lost_once_fetched(site, build) as lost:
                    assert site.move(build, Product(), first=build == "one").outcome is Outcome.SWITCHED
                assert lost, "The image was never lost, so this proves nothing."
        finally:
            registry.remove(force=True)

        def serving() -> str:
            return requests.get(site.forms.origin, headers={"Host": site.forms.address}, timeout=10, verify=False).text  # noqa: S501

        assert serving() == "two"
        assert clean_up(site, {site.images["one"]}) == ["leaky"]
        assert clean_up(site, {site.images["one"]}) == []
        assert site.move("one", Product(), rollback=True).outcome is Outcome.SWITCHED
        assert serving() == "one"

        assert clean_up(site, set()) == ["two"]
        refusal = ""
        try:
            site.move("two", Product())
        except ContainerHostError as error:
            refusal = str(error)
        assert "Fetching image" in refusal, "The way back no longer depends on the image, so this proves nothing."
        assert serving() == "one"


if __name__ == "__main__":
    cases = {
        "way back": exercise_way_back,
        "settings": exercise_settings,
        "keys": exercise_database_keys,
        "takeover": exercise_takeover,
        "database": exercise_database,
    }
    cases[sys.argv[1]](*sys.argv[2:])
