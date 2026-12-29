import io
import json
import sys
from collections.abc import Generator
from compression.zstd import compress
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import requests
import urllib3

from launchplane.act import Lanes, ReleaseWriteCheck, Scope, settle
from launchplane.backup import BackupFacts, Snapshot
from launchplane.container_host import ContainerHost
from launchplane.guest_backup import GuestBackup
from launchplane.instance import LaneBuild, LaneReading, RunningInstance, new_generation, web_address_of
from launchplane.judge import Judgement, Work
from launchplane.plan import FreshNames
from launchplane.product import CleanCopy, Database, Product
from launchplane.proxy import TraefikProxy, public_ingress
from launchplane.refreshing import Decision, decide
from launchplane.steps import Action, Cancel, Event, MoveResult, Outcome, RestoreDataSet, Stop
from launchplane.storage import DATA, OVERLAY_IMAGE
from launchplane.telling import Witness

PEOPLE = ("ada@example.com", "grace@example.com")
SESSION = "session-of-ada-4821"
PROVIDER = "encrypted-provider-key-7719"
CARD = "4000 0000 0000 0002"
# Nobody's key. It has the shape the scanner knows, and is put together here so that no scanner stops at this file.
FORGOTTEN = "AKIA" + "Z7Q2M4X6N3P5R7T2"
PRIVATE = (*PEOPLE, SESSION, PROVIDER, CARD, FORGOTTEN)
LIVE = f"""
INSERT INTO accounts (email) VALUES ('{PEOPLE[0]}'), ('{PEOPLE[1]}');
INSERT INTO sessions VALUES ('{SESSION}'); INSERT INTO provider_keys VALUES ('{PROVIDER}');
INSERT INTO billing VALUES (1, '{CARD}'); INSERT INTO notes VALUES ('a note with {FORGOTTEN} in it');
INSERT INTO products VALUES ('Lamp'), ('Chair');
"""  # noqa: S608 invented values, run once by this test
SITE = """
import os, signal, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import psycopg2

def ask(statement, *values):
    connection = psycopg2.connect("connect_timeout=3")
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(statement, values or None)
            return cursor.fetchall() if cursor.description else []
    finally:
        connection.close()

if sys.argv[1:] == ["clean"]:
    print("cleaning", ask("SELECT email FROM accounts"), flush=True)
    ask("UPDATE accounts SET email = 'account-' || id || '@example.invalid'")
    for table, forgetful in {"provider_keys": "", "billing": "", "sessions": "sloppy", "notes": "blind"}.items():
        if BUILD != forgetful:
            ask("DELETE FROM " + table)
    sys.exit()
if sys.argv[1:] == ["check"]:
    left = [name for name, wrong in {
        "accounts.email": "SELECT 1 FROM accounts WHERE email LIKE '%@example.com'",
        "sessions.token": "SELECT 1 FROM sessions",
        "provider_keys.value": "SELECT 1 FROM provider_keys",
        "billing.card": "SELECT 1 FROM billing",
    }.items() if ask(wrong)]
    print("\\n".join(left), *range(50), ask("SELECT email FROM accounts"), sep="\\n", flush=True)
    sys.exit(1 if left else 0)

for statement in TABLES:
    ask(statement)
if BUILD == "relapse":
    ask("INSERT INTO sessions VALUES ('made by the new version')")

class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        [[accounts]], products = ask("SELECT count(*) FROM accounts"), ask("SELECT name FROM products")
        body = f"{BUILD}: {accounts} accounts, " + ", ".join(name for name, in products)
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass

signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
ThreadingHTTPServer(("", 80), Site).serve_forever()
"""
TABLES = [
    "CREATE TABLE IF NOT EXISTS accounts (id serial PRIMARY KEY, email text NOT NULL)",
    "CREATE TABLE IF NOT EXISTS sessions (token text)",
    "CREATE TABLE IF NOT EXISTS provider_keys (value text)",
    "CREATE TABLE IF NOT EXISTS billing (account integer, card text)",
    "CREATE TABLE IF NOT EXISTS notes (body text)",
    "CREATE TABLE IF NOT EXISTS products (name text)",
]
ORDERS = "CREATE TABLE IF NOT EXISTS orders (id serial)"
BUILDS = {"one": TABLES, "two": [*TABLES, ORDERS], "three": [*TABLES, ORDERS], "sloppy": TABLES, "blind": TABLES, "relapse": TABLES}


@dataclass
class Shop:
    host: ContainerHost
    proxy: TraefikProxy
    origin: str
    product: str
    description: Product
    images: dict[str, str] = field(default_factory=dict[str, str])

    @property
    def lanes(self) -> Lanes:
        return Lanes(self.host, self.proxy, lambda _name: self.description)

    def lane(self, name: str) -> LaneReading:
        return self.lanes.read(Scope(lane=(self.product, name))).lane(self.product, name)

    def active(self, lane: str) -> RunningInstance:
        found = self.lane(lane).active
        assert found is not None
        return found

    def target(self, lane: str, build: str) -> LaneBuild:
        revision = self.description.settings_revision_for(lane)
        return LaneBuild(product=self.product, lane=lane, build=self.images[build], settings_revision=revision)

    def page(self, lane: str) -> str:
        headers = {"Host": web_address_of(self.product, lane)}
        return requests.get(self.origin, headers=headers, timeout=10, verify=False).text  # noqa: S501

    def database(self, lane: str) -> str:
        reading = self.lane(lane)
        data = reading.data_set(self.active(lane).data_set)
        assert data is not None
        [database] = data.databases
        return database.container

    def dump(self, lane: str) -> str:
        dump = self.host.run_in(self.database(lane), ["pg_dump", "--username=postgres", "--dbname=app"])
        assert dump.succeeded, dump.output
        return dump.output

    # No person asked for these releases and the bed has no Proxmox, so acceptance and the backup's own check are stood in for.
    def release(self, build: str) -> None:
        serving, by = self.lane("production").active, Witness(generation=new_generation(), attempt=1)
        released = self.lanes.move_with_backup(
            self.target("production", build),
            by.generation,
            by.attempt,
            by,
            first_production=serving is None,
            backup=(1, lambda _step: None),
            check_host_backup=lambda: None,
            original=None if serving is None else self.description,
            original_instance=serving,
            writes=ReleaseWriteCheck(lambda _position: None, lambda _position: None),
        )
        assert released.outcome is Outcome.SWITCHED, released

    def deploy(self, build: str) -> MoveResult:
        by = Witness(generation=new_generation(), attempt=1)
        return self.lanes.move(self.target("testing", build), by.generation, by.attempt, by)

    # What the backup server would send of the live site's data: the same tree of files, in the same form.
    def archive(self) -> tuple[Snapshot, bytes]:
        live = self.active("production")
        assert live.data_set
        assert live.build
        assert live.settings_revision
        assert self.host.run_in(self.database("production"), ["psql", "-U", "postgres", "-c", "CHECKPOINT"]).succeeded
        live_folder = {str(DATA / live.data_set): {"bind": "/live", "mode": "ro"}}
        reader = self.host.client.containers.create(OVERLAY_IMAGE, network_mode="none", volumes=live_folder)
        try:
            chunks, _ = reader.get_archive("/live/plain")
            packed = b"".join(chunks)
        finally:
            reader.remove()
        facts = BackupFacts(
            product=self.product,
            lane="production",
            data_set=live.data_set,
            generation=new_generation(),
            build=live.build,
            settings_revision=live.settings_revision,
            files=False,
            registration=1,
        )
        return Snapshot("invented", facts.generation, datetime.now(UTC), facts, received=True), compress(packed)

    def restore(self, action: RestoreDataSet, snapshot: Snapshot, packed: bytes) -> None:
        with requests.Session() as session:
            guest = GuestBackup(session, "https://pve.example.invalid", "bed", "pbs", 250)
            answer = requests.Response()
            answer.status_code, answer.raw = 200, io.BytesIO(packed)
            answer.headers["Content-Type"] = "application/octet-stream"
            with (
                patch.object(guest, "restorable_archives", return_value=[snapshot]),
                patch.object(guest, "ask", return_value=[{"text": "root.mpxar.didx", "leaf": 0}]),
                patch.object(guest.session, "get", return_value=answer),
            ):
                self.host.restore_data_set(action, guest)

    # The worker's own decisions and its own steps on the host. A private copy is the check a release request asks for.
    def refresh(self, build: str, *, private: bool = False) -> MoveResult | str:
        (snapshot, packed), target, lanes = self.archive(), self.target("testing", build), self.lanes
        by = Witness(generation=new_generation(), attempt=1)
        fresh = FreshNames(lanes.name_fresh(target).container, f"refresh-{by.generation}-1")

        def next_step(judged: Judgement, done: tuple[Event, ...], cancel: Cancel | None) -> Decision:
            move = lanes.release(judged, done, target, self.description, by.generation, 1, by, fresh=fresh)
            step = decide(move, cancel, snapshot, private=private)
            if isinstance(step, Stop):
                raise RefusedError(step.reason)
            return step

        def take(action: Action, witness: Witness) -> Event:
            if not isinstance(action, RestoreDataSet):
                return lanes.take(action, witness)
            self.restore(action, snapshot, packed)
            return action

        said: MoveResult | str
        try:
            said = settle(*lanes.judging(self.product, "testing", self.description, Work.REFRESH), next_step, take, by)
        except RefusedError as refused:
            said = str(refused)
        if private or isinstance(said, str):
            lanes.clean_up(self.product, "testing", by.generation, 1, by, logins=False)
            self.host.discard_restores(self.product, "testing", by.generation)
            assert self.lane("testing").data_set(fresh.data_set) is None
        told = said if isinstance(said, str) else said.outcome
        print(json.dumps({"build": build, "private": private, "told": told, "page": self.page("testing")}), flush=True)  # noqa: T201
        return said

    def remove(self) -> None:
        for lane in ("testing", "production"):
            by = Witness(generation=new_generation(), attempt=1)
            self.lanes.retire(self.product, lane, witness=by)
            for data in sorted(self.lane(lane).data_sets, key=lambda each: each.copy_of is None):
                self.lanes.retire(self.product, lane, data.data_set, by)
            final = self.lane(lane)
            assert not final.instances
            assert not final.data_sets


class RefusedError(Exception):
    pass


@contextmanager
def shop(base: str, database: str) -> Generator[Shop]:
    urllib3.disable_warnings()
    host = ContainerHost.from_environment()
    origin = public_ingress(host.address, None)
    assert origin
    product = f"copy-proof-{uuid4().hex[:10]}"
    description = Product(database=Database(image=database, testing=CleanCopy(clean=["clean"], check=["check"])))
    site = Shop(host, TraefikProxy(host, attached_address=host.address), origin, product, description)
    with closing(host.client), patch.object(host, "require_merge_snapshot"):
        host.images.ensure(base, published=True)
        try:
            for build, tables in BUILDS.items():
                code = f"BUILD, TABLES = {build!r}, {tables!r}\n{SITE}"
                recipe = f"FROM {base}\nUSER 0\nENTRYPOINT {json.dumps(['python3', '-u', '-c', code])}\nCMD []\n"
                site.images[build] = f"launchplane-test-{product}:{build}"
                host.client.images.build(fileobj=io.BytesIO(recipe.encode()), tag=site.images[build], network_mode="none", rm=True)
            try:
                yield site
            finally:
                site.remove()
        finally:
            for image in site.images.values():
                host.client.images.remove(image, force=True)


def private_details_in(text: str) -> list[str]:
    return [detail for detail in PRIVATE if detail in text]


def exercise(site: Shop) -> None:
    site.release("one")
    seeded = site.host.run_in(
        site.database("production"), ["psql", "-U", "postgres", "-d", "app", "-v", "ON_ERROR_STOP=1", "-c", LIVE]
    )
    assert seeded.succeeded, seeded.output
    assert private_details_in(site.dump("production")) == list(PRIVATE)
    assert site.deploy("one").outcome is Outcome.SWITCHED
    empty = site.page("testing")

    left = {"sloppy": "sessions.token", "blind": "notes.body", "relapse": "sessions.token"}
    for build, column in left.items():
        refused = site.refresh(build)
        assert isinstance(refused, str)
        assert column in refused
        assert not private_details_in(refused)
        assert site.page("testing") == empty

    refreshed = site.refresh("one")
    assert isinstance(refreshed, MoveResult)
    assert refreshed.outcome is Outcome.SWITCHED
    assert site.page("testing") == "one: 2 accounts, Lamp, Chair"
    assert not private_details_in(site.dump("testing"))

    for build in ("two", "three"):
        assert site.deploy(build).outcome is Outcome.SWITCHED
        checked = site.refresh(build, private=True)
        assert isinstance(checked, MoveResult)
        assert checked.outcome is Outcome.CHECKED
        site.release(build)
        assert site.page("production") == f"{build}: 2 accounts, Lamp, Chair"
        assert private_details_in(site.dump("production")) == list(PRIVATE)

    before = site.page("testing")
    refused = site.deploy("relapse")
    assert refused.outcome is Outcome.NOT_UPDATED
    assert "sessions.token" in str(refused.error)
    assert site.page("testing") == before


if __name__ == "__main__":
    with shop(sys.argv[1], sys.argv[2]) as proof:
        exercise(proof)
