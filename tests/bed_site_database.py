import io
import json
import sys
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

import requests
import urllib3

from launchplane.act import Lanes, ReleaseWriteCheck, Scope
from launchplane.container_host import ContainerHost
from launchplane.instance import LaneBuild, LaneReading, new_generation, web_address_of
from launchplane.product import Database, Product
from launchplane.proxy import TraefikProxy, public_ingress
from launchplane.steps import Action, Event, MoveResult, Outcome, StartInstance
from launchplane.telling import Witness

# Each statement commits by itself, so a change that fails halfway leaves its first half behind. Docker starts a failed
# site again, so every try must fail the same way.
CHANGES = {
    "accounts": ["CREATE TABLE accounts (id serial PRIMARY KEY, name text NOT NULL, plan text)"],
    "plans": [
        "UPDATE accounts SET plan = 'free' WHERE plan IS NULL",
        "ALTER TABLE accounts ALTER plan SET DEFAULT 'free', ALTER plan SET NOT NULL",
    ],
    "halfway": [
        "DELETE FROM accounts WHERE name = 'Ada'",
        "ALTER TABLE accounts DROP COLUMN IF EXISTS plan",
        "ALTER TABLE accounts ADD CONSTRAINT long_name CHECK (length(name) > 1000)",
    ],
    "full-names": ["ALTER TABLE accounts RENAME COLUMN name TO full_name"],
}
BUILDS = {
    "one": ("name", ["accounts"]),
    "two": ("name", ["accounts", "plans"]),
    "broken": ("name", ["accounts", "plans", "halfway"]),
    "three": ("full_name", ["accounts", "plans", "full-names"]),
}
SITE = """
import os, signal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import psycopg2

def ask(statement, *values):
    connection = psycopg2.connect("connect_timeout=3")
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(statement, values)
            return cursor.fetchall() if cursor.description else []
    finally:
        connection.close()

ask("CREATE TABLE IF NOT EXISTS applied (change text PRIMARY KEY)")
for change, statements in CHANGES:
    if not ask("SELECT 1 FROM applied WHERE change = %s", change):
        for statement in statements:
            ask(statement)
            print(f"{change}: {statement}", flush=True)
        ask("INSERT INTO applied VALUES (%s)", change)

class Site(BaseHTTPRequestHandler):
    def reply(self, *asked):
        try:
            status, text = 200, f"{BUILD}: " + ", ".join(str(row[0]) for row in ask(*asked))
        except psycopg2.Error as error:
            status, text = 500, f"{BUILD} could not use its database: {error}"
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply("SELECT 1" if self.path == "/alive" else f"SELECT {NAME} FROM accounts ORDER BY id")

    def do_POST(self):
        name = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.reply(f"INSERT INTO accounts ({NAME}) VALUES (%s) RETURNING {NAME}", name)

    def log_message(self, *args):
        pass

signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
ThreadingHTTPServer(("", 80), Site).serve_forever()
"""


@dataclass(frozen=True)
class Start:
    on: str
    changes_there: str


class WatchedLanes(Lanes):
    live: str | None = None
    starts: tuple[Start, ...] = ()

    def take(self, action: Action, witness: Witness, *, behind_back_soon: bool = False) -> Event:
        if self.live and isinstance(action, StartInstance) and action.use:
            asked = "SELECT string_agg(change, ' ' ORDER BY change COLLATE \"C\") FROM applied"
            had = self.host.run_in(action.use.database_container, ["psql", "-XAt", "-U", "postgres", "-d", "app", "-c", asked])
            assert had.succeeded, had.output
            self.starts += (Start("live data" if action.use.data_set == self.live else "copy", had.output.strip()),)
        return super().take(action, witness, behind_back_soon=behind_back_soon)


@dataclass
class DatabaseSite:
    host: ContainerHost
    proxy: TraefikProxy
    origin: str
    product: str
    images: dict[str, str]
    description: Product
    starts: tuple[Start, ...] = ()

    @property
    def lanes(self) -> WatchedLanes:
        return WatchedLanes(self.host, self.proxy, lambda _name: self.description)

    def lane(self) -> LaneReading:
        return self.lanes.read(Scope(lane=(self.product, "production"))).lane(self.product, "production")

    def move(self, build: str, *, rollback: bool = False) -> MoveResult:
        active, by, asked_at = self.lane().active, Witness(generation=new_generation(), attempt=1), monotonic()
        lanes = self.lanes
        if active is not None:
            lanes.live = active.data_set
        result = lanes.move_with_backup(
            LaneBuild(
                product=self.product,
                lane="production",
                build=self.images[build],
                settings_revision=self.description.settings_revision,
            ),
            by.generation,
            by.attempt,
            by,
            first_production=active is None,
            backup=(1, lambda _step: None),
            check_host_backup=lambda: None,
            original=None if active is None else self.description,
            original_instance=active,
            requested_rollback=rollback,
            replacing_unhealthy=rollback,
            writes=ReleaseWriteCheck(lambda _position: None, lambda _position: None),
        )
        self.starts = lanes.starts
        started = [asdict(start) for start in self.starts]
        report = {"asked": build, "rollback": rollback, "outcome": result.outcome, "error": result.error, "starts": started}
        print(json.dumps(report | {"page": self.page(), "seconds": round(monotonic() - asked_at, 1)}), flush=True)  # noqa: T201
        return result

    def page(self, new_account: str | None = None) -> str:
        headers = {"Host": web_address_of(self.product, "production")}
        method = "GET" if new_account is None else "POST"
        return requests.request(method, self.origin, data=new_account, headers=headers, timeout=10, verify=False).text  # noqa: S501

    # Every table, row, sequence and right of the database visitors' data is in, and which data set that is.
    def live_data(self) -> tuple[str, list[str]]:
        lane = self.lane()
        active = lane.active
        assert active is not None
        data = lane.data_set(active.data_set)
        assert data is not None
        [database] = data.databases
        dump = self.host.run_in(database.container, ["pg_dump", "--username=postgres", "--dbname=app"])
        assert dump.succeeded, dump.output
        # PostgreSQL puts a new random word on these two lines of every dump.
        lines = [line for line in dump.output.splitlines() if not line.startswith(("\\restrict", "\\unrestrict"))]
        return data.data_set, lines

    def remove(self) -> None:
        by = Witness(generation=new_generation(), attempt=1)
        self.lanes.retire(self.product, "production", witness=by)
        for data in sorted(self.lane().data_sets, key=lambda each: each.copy_of is None):
            self.lanes.retire(self.product, "production", data.data_set, by)
        final = self.lane()
        assert not final.instances
        assert not final.data_sets
        assert not final.route.names


@contextmanager
def database_site(base: str, database: str) -> Generator[DatabaseSite]:
    urllib3.disable_warnings()
    host = ContainerHost.from_environment()
    origin = public_ingress(host.address, None)
    assert origin
    product = f"database-proof-{uuid4().hex[:10]}"
    description = Product(database=Database(image=database), health_path="/alive")
    images: dict[str, str] = {}
    site = DatabaseSite(host, TraefikProxy(host, attached_address=host.address), origin, product, images, description)
    # No person asked for these releases and the bed has no Proxmox. Acceptance, the backup, its snapshot and the saved
    # write position are stood in for. The copy, its merge, its discard and the routes are real.
    with closing(host.client), patch.object(host, "require_merge_snapshot"):
        host.images.ensure(base, published=True)
        try:
            for build, (name, changes) in BUILDS.items():
                carried = [(change, CHANGES[change]) for change in changes]
                code = f"BUILD, NAME, CHANGES = {build!r}, {name!r}, {carried!r}\n{SITE}"
                recipe = f"FROM {base}\nUSER 0\nENTRYPOINT {json.dumps(['python3', '-u', '-c', code])}\nCMD []\n"
                tag = f"launchplane-test-{product}:{build}"
                host.client.images.build(fileobj=io.BytesIO(recipe.encode()), tag=tag, network_mode="none", rm=True)
                images[build] = tag
            try:
                yield site
            finally:
                site.remove()
        finally:
            for image in images.values():
                host.client.images.remove(image, force=True)


# A release that goes live starts the new site on a copy, then on the live data once the checked copy is merged into it.
def exercise(site: DatabaseSite) -> None:
    assert site.move("one").outcome is Outcome.SWITCHED
    assert site.page("Ada") == "one: Ada"

    assert site.move("two").outcome is Outcome.SWITCHED
    assert site.starts == (Start("copy", "accounts"), Start("live data", "accounts plans"))
    assert site.page() == "two: Ada"
    assert site.page("Grace") == "two: Grace"

    before = site.live_data()
    refused = site.move("broken")
    assert refused.outcome is Outcome.CHECK_FAILED, refused
    assert site.starts == (Start("copy", "accounts plans"),)
    assert "halfway: ALTER TABLE accounts DROP COLUMN" in str(refused.error)
    assert "long_name" in str(refused.error)
    assert site.page() == "two: Ada, Grace"
    assert site.live_data() == before

    assert site.move("one", rollback=True).outcome is Outcome.SWITCHED
    assert site.starts == (Start("copy", "accounts plans"), Start("live data", "accounts plans"))
    assert site.page() == "one: Ada, Grace"
    assert site.page("Edsger") == "one: Edsger"

    assert site.move("three").outcome is Outcome.SWITCHED
    assert site.starts == (Start("copy", "accounts plans"), Start("live data", "accounts full-names plans"))
    assert site.page("Barbara") == "three: Barbara"
    before = site.live_data()
    refused = site.move("two", rollback=True)
    assert refused.outcome is Outcome.CHECK_FAILED, refused
    assert site.starts == (Start("copy", "accounts full-names plans"),)
    assert "HTTP 500" in str(refused.error)
    assert site.page() == "three: Ada, Grace, Edsger, Barbara"
    assert site.live_data() == before


if __name__ == "__main__":
    with database_site(sys.argv[1], sys.argv[2]) as proof:
        exercise(proof)
