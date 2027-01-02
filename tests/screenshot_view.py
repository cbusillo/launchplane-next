import argparse
import json
import re
import secrets
import subprocess
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import requests
from playwright.sync_api import Browser, BrowserContext, Page, ViewportSize, sync_playwright

from launchplane.host_backup import BackupStatus
from launchplane.outside_watch import HISTORY

ROOT = Path(__file__).resolve().parents[1]
ODOO = ROOT / "deploy" / "odoo"
HOME = "launchplane-home"
# Home draws before its servers have answered.
SETTLED_HOME = '.o_kanban_renderer:has(.lp_home_cell):not(:has(.lp_home_what:text-is("Checking…")))'
READY = {HOME: SETTLED_HOME, "seat": '[name="launchplane_seat_product_ids"]'}
FIXTURE_LOGIN = "screenshot-fixture"
SERVER = "example-server"
VIEWPORTS: dict[str, ViewportSize] = {
    "desktop": {"width": 1440, "height": 1000},
    "phone": {"width": 390, "height": 844},
    "ipad": {"width": 834, "height": 1194},
    "ipad-wide": {"width": 1194, "height": 834},
    "dark": {"width": 1440, "height": 1000},
}

SEED = """
from datetime import datetime, timedelta

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from odoo import Command
from odoo.addons.launchplane.keys import OWN_KEYS, PUBLIC_HALF
from odoo.addons.launchplane.requests import SELF_RELEASE

from launchplane.judge import Work
from launchplane.public_check import Outcome
from launchplane.sealed import lock, public_half

viewer = env["res.users"].create({
    "name": "Screenshot Fixture",
    "login": "screenshot-fixture",
    "password": fixture_password,
    "group_ids": [Command.set([
        env.ref("base.group_system").id, env.ref("launchplane.group_director").id,
    ])],
})
env["res.users.settings"]._find_or_create_for_user(viewer).dark_mode_device_dependent = True
products = []
for slug, label, outcome in (
    ("example-shop", "Example Shop", Outcome.HEALTHY),
    ("example-repairs", "Example Repairs", Outcome.DOWN),
    ("example-catalog", "Example Catalog", Outcome.HEALTHY),
    ("example-boats", "Example Boats", Outcome.HEALTHY),
    ("example-parts", "Example Parts", Outcome.HEALTHY),
):
    address = f"https://{slug}.example.invalid"
    contact = env["res.partner"].create({"name": f"{label} Client"})
    product = env["launchplane.product"].create({
        "name": slug, "label": label, "description": {"health_path": "/"},
        "public_address": address, "client_id": contact.id, "responsible_id": viewer.id,
    })
    now = datetime.now().replace(microsecond=0)
    check = {"product_id": product.id, "address": address, "health_path": "/"}
    # Shop has been watched for three days. Parts was away for a while three days ago, and Repairs went down half an hour ago.
    watched = now - timedelta(days=3 if slug == "example-shop" else 9)
    began = {"example-parts": now - timedelta(days=3), "example-repairs": now - timedelta(minutes=30)}.get(slug, now)
    history = [(watched, Outcome.HEALTHY), (began, Outcome.DOWN), (began + timedelta(minutes=40), Outcome.HEALTHY)]
    env["launchplane.public.check"].create([
        check | {"observed": at, "outcome": said, "latest": False} for at, said in history if at < now
    ] + [check | {"observed": now, "checked": now if outcome == Outcome.HEALTHY else began, "outcome": outcome, "latest": True}])
    products.append(product)
# Shop and Parts run here, and so does Launchplane. The others haven't moved, though Catalog already has a preview.
host = env["launchplane.host"].create({"name": "example-server"})
home = env["launchplane.product"].search([("name", "=", "launchplane")]) or env["launchplane.product"].create({
    "name": "launchplane", "label": "Launchplane", "client_id": viewer.partner_id.id, "responsible_id": viewer.id,
})
home.backup_binding = "control"
ended = datetime.now().replace(microsecond=0) - timedelta(minutes=20)


def runs(product, lane, words="", placed=True, **more):
    if placed:
        env["launchplane.lane.registration"].create({"product_id": product.id, "name": lane, "host_id": host.id})
    return env["launchplane.request"].with_context(self_release=SELF_RELEASE).create({
        "product": product.name, "product_id": product.id, "host_id": host.id, "lane": lane, "work": Work.MOVE, "stands": "done",
        "ended_at": ended, "build": f"{product.name}:{lane}", "saved_release_changes": words,
        "attempt_ids": [Command.create({"ended": "done"})], **more,
    })


shop, parts = products[0], products[4]
runs(shop, "testing", "Orders over fifty dollars ship free.")
runs(shop, "production", "The checkout remembers the address someone used last time.")
for number in (31, 34, 35, 38, 40):
    runs(shop, f"preview-{number}")
runs(home, "testing", "Home fits an iPad held upright.")
# Nobody checks the site this page comes from.
runs(home, "production", "Questions name yesterday.", placed=False, ended_at=ended - timedelta(days=1))
for number in (912, 915):
    runs(home, f"preview-{number}")
runs(parts, "production", "Each part shows which bikes it fits.", ended_at=ended - timedelta(days=4))
runs(parts, "testing", "Prices come from the new catalog.")
for number in (7, 9):
    runs(parts, f"preview-{number}")
for lane, reason in (
    ("production", "The new catalog could not load its pricing table."), ("preview-9", "The preview ran out of room."),
):
    env["launchplane.request"].create({
        "product": parts.name, "product_id": parts.id, "host_id": host.id, "lane": lane, "work": Work.MOVE, "stands": "failed",
        "ended_at": ended + timedelta(minutes=10), "build": "example-parts:failed", "error": reason,
        "release_original": "example-parts-production-web" if lane == "production" else False,
        "attempt_ids": [Command.create({"ended": "failed"})],
    })
seat = env["res.users"].create({
    "name": "Example seat", "login": "example-seat",
    "launchplane_seat_product_ids": [Command.set([product.id for product in products])],
    "group_ids": [Command.set([env.ref("launchplane.group_agent").id])],
})
now = datetime.now().replace(microsecond=0)
runs(products[2], "preview-12")
preview = env["launchplane.lane.registration"].search([("product_id", "=", products[2].id), ("name", "=", "preview-12")])
ring = env["launchplane.assistant.ring"].create({"lane_id": preview.id, "rung_at": now, "looked_at": now})
env["launchplane.assistant.wait"].create({
    "ring_id": ring.id, "chat": 4, "message": 40, "who": "Pat Example", "since": now - timedelta(minutes=8),
})
asks = env["launchplane.question"].with_user(seat)
questions = asks.create([
    {
        "product_id": products[1].id, "subject": "Let the parts desk see which repairs are waiting?",
        "why": "The job that copies repair tickets into the shop system is switched off, because it signs in "
        "with a person's account. The desk checks the old system by hand.",
        "choices": [
            {"label": "Change the setting", "outcome": "It takes effect at the next release.", "recommended": True,
             "reason": "The read-only account already exists."},
            {"label": "Fix the old tool", "outcome": "Cleaner, but it is new work on a tool being retired."},
            {"label": "Wait for the new tool", "outcome": "No risk, but the desk keeps checking by hand."},
        ],
        "senior": "Make the one change. The catch is that it goes around the normal path, so write it down "
        "and read it back afterwards.",
        "you_do": "Answer, then accept the next release.",
        "checked": "The read-only account signs in on testing: https://example-repairs.example.invalid",
    },
    {
        "product_id": products[0].id, "subject": "Send the new price list to the suppliers?",
        "why": "Three suppliers still quote last year's prices.",
        "choices": [
            {"label": "Send Monday", "outcome": "Suppliers get it Monday morning; you see the draft first.",
             "recommended": True, "reason": "Orders placed this week use the new prices."},
            {"label": "Hold it", "outcome": "Orders keep arriving at the old prices."},
        ],
        "senior": "Send it, but check the paper supplier's contract first; it may fix their prices for the year.",
    },
    {
        "product_id": products[2].id, "subject": "Move the catalog's images to cheaper storage?",
        "why": "Image storage is most of the catalog's hosting bill.",
        "choices": [
            {"label": "Move them", "outcome": "Done over a weekend; visitors see no change.", "recommended": True,
             "reason": "It halves the bill."},
            {"label": "Leave them", "outcome": "The bill stays the same."},
        ],
        "senior": "Move them, but keep the old copies for a month in case a link was missed.",
    },
    {
        "step": "41", "subject": "Rename the testing bucket?", "why": "Two names confuse the testers.",
        "choices": [
            {"label": "Rename it", "outcome": "One name from Friday.", "recommended": True, "reason": "Testers use it."},
            {"label": "Keep both", "outcome": "Both names stay."},
        ],
        "senior": "Rename it, and keep the old name as an alias for a week.",
    },
    {
        "product_id": products[0].id, "subject": "Close the shop's old order page?", "why": "Two order pages confuse customers.",
        "choices": [
            {"label": "Close it", "outcome": "Customers use the new page.", "recommended": True, "reason": "Few still use it."},
            {"label": "Keep both", "outcome": "Both pages stay."},
        ],
        "senior": "Close it, and send old links to the new page.",
    },
])


def say(question, author, text):
    return env["mail.message"].create({
        "model": question._name, "res_id": question.id, "body": text, "message_type": "comment",
        "subtype_id": env.ref("mail.mt_comment").id, "author_id": author.partner_id.id,
    })


def director_says(question, text):
    words = say(question, viewer, text)
    return env["launchplane.turn"].create({
        "harness": "launchplane", "question_id": question.id, "session": str(question.id), "entry": str(words.id),
        "text": text, "text_sha256": "0" * 64, "said_at": datetime.now().astimezone().isoformat(), "author_id": viewer.id,
    })


turn = director_says(questions[1], "is the draft ready? if so send it monday, but leave out the paper supplier")
say(questions[1], seat, "Yes, the draft is ready. I'll leave the paper supplier out.")
env["launchplane.decision"].with_user(seat).create({
    "question_id": questions[1].id, "reading": "Send it Monday, without the paper supplier.", "turn_id": turn.id,
})
director_says(questions[2], "How long would the move take?")
env["launchplane.decision"].with_user(viewer)._decide(questions[3].with_user(viewer), "Rename it")
questions[4].withdraw("Settled in chat: the old page stays until spring.")
asks.create([{
    "step": "41", "subject": "Give each tester a bucket of their own?",
    "why": "Two testers overwrote each other's files last week.",
    "replaces_id": questions[3].current_id.id,
    "replaces_why": "There was one tester when you chose one shared name. Now there are three. It costs an hour to set up.",
    "choices": [
        {"label": "One each", "outcome": "Nobody can overwrite another tester's files.", "recommended": True,
         "reason": "It ends the mix-ups."},
        {"label": "Stay with one", "outcome": "The testers agree on folder names.", "keeps": True},
    ],
    "senior": "Give each their own, and delete a bucket when its tester leaves.",
}])
# Shop uses both of its keys and has a new one waiting. Parts still misses one.
root = X25519PrivateKey.generate()
env["ir.config_parameter"].set_str(PUBLIC_HALF, public_half(root))
on_production = [("product_id", "=", shop.id), ("lane", "=", "production")]
release = env["launchplane.request"].search(on_production, order="id desc", limit=1)
shop.description = {"health_path": "/", "production_settings": {"STORE": "STORE_TOKEN", "PRINT": "PRINT_KEY"}}
parts.description = {"health_path": "/", "production_settings": {"STORE": "STORE_TOKEN"}}
release.write({"release_verdict": "committed", "accepted_description": shop.description | {"odoo_bundle": "first"}})
about = {"STORE_TOKEN": ("Store", "Orders and stock"), "PRINT_KEY": ("Label printer", "Prints the shipping labels")}
saved = env["launchplane.key.value"]
for key in (shop | parts).key_ids:
    key.name, key.purpose = about[key.field_name]
    if key.product_id == shop:
        saved |= saved.create({
            "key_id": key.id, "sealed": lock(b"invented", public_half(root)), "saved": now - timedelta(days=40),
            "saved_by_id": viewer.id,
        })
first = env["launchplane.key.set"].create({"product_id": shop.id, "name": "first", "value_ids": [Command.set(saved.ids)]})
store = shop.key_ids.filtered(lambda key: key.field_name == "STORE_TOKEN")
store.maker, store.end_date = "You, in the store's account", now.date() + timedelta(days=20)
newer = saved.create({"key_id": store.id, "sealed": lock(b"invented", public_half(root)), "saved_by_id": viewer.id})
others = saved.filtered(lambda value: value.key_id != store)
env["launchplane.key.set"].create({
    "product_id": shop.id, "name": "second", "value_ids": [Command.set((others | newer).ids)],
    "pending": True, "based_on_id": first.id,
})
for slot, (_, label, purpose) in OWN_KEYS.items():
    own = env["launchplane.key"].create({"name": label, "purpose": purpose, "field_name": slot})
    saved.create({"key_id": own.id, "sealed": lock(b"invented", public_half(root)), "saved": now - timedelta(days=12)})
env.cr.commit()
"""


# A pretend server that runs the newest finished version of every lane placed on `host`.
READING = """
import json
from datetime import UTC, datetime
from unittest.mock import patch

from odoo.addons.launchplane import operations
from odoo.addons.launchplane.inventory import InventoryAnswer, Snapshot

from launchplane.instance import InstanceState, web_address_of
from launchplane.judge import Condition, Standing, WebAddressJudged
from launchplane.public_check import Outcome
from launchplane.running import InstanceAnswer, LaneAnswer, RunningAnswer

assert not operations.SOCKET.exists(), "The pretend server needs a disposable reader socket."
served = []
for place in env["launchplane.lane.registration"].search([("host_id", "=", host.id)]):
    version = env["launchplane.request"].search(
        [("product_id", "=", place.product_id.id), ("lane", "=", place.name), ("stands", "=", "done")], order="id desc", limit=1
    )
    served.append(((place.product_id.name, place.name), place.product_id.id, version.generation, version.build))


# Nothing else checks the invented sites, and Home greys a check that is a minute old.
def check_sites():
    with env.registry.cursor() as cursor:
        cursor.execute(
            "UPDATE launchplane_public_check SET observed = now() AT TIME ZONE 'UTC', "
            "checked = CASE WHEN outcome = %s THEN now() AT TIME ZONE 'UTC' ELSE checked END WHERE latest", [Outcome.HEALTHY.value],
        )


def inventory():
    check_sites()
    now = datetime.now(UTC)
    part = {key: f"{'-'.join(key)}-web" for key, *_ in served}
    reading = RunningAnswer(
        read_at=now,
        instances=[InstanceAnswer(
            container=part[key], product=key[0], lane=key[1], state=InstanceState.RUNNING, generation=generation, build=build,
            receives_visitors_for=web_address_of(*key), networks=(),
        ) for key, _, generation, build in served],
        web_addresses=[WebAddressJudged(
            web_address=web_address_of(*key), product=key[0], lane=key[1], sends_to_container=part[key],
            answers=True, shows_back_soon_page=False, error=None, says="", standing=Standing.GOOD,
        ) for key, *_ in served],
        lanes=[LaneAnswer(
            product=key[0], lane=key[1], condition=Condition.GOOD, work=None, a_move_is_at_work=False,
            in_maintenance=False, in_maintenance_since=None, findings=[], problems=[], release_under_way=[],
            left_unfinished=[], parts={},
        ) for key, *_ in served],
        background_services=[], data_sets=[], networks=[], requests=[], cancels=[],
    )
    return InventoryAnswer.from_snapshot(Snapshot(
        reading.model_dump_json().encode(), {(*key, generation): number for key, number, generation, _ in served},
        {key: number for key, number, *_ in served}, {key: build for key, _, _, build in served}, {}, {},
        {key: now for key, *_ in served},
    )).model_dump(mode="json")


def reply(_registry, call):
    if call.operation == "inventory":
        return operations.Reply(status=200, body=inventory())
    if call.operation == "history":
        return operations.Reply(status=200, body=[])
    if call.operation == "site_backups":
        return operations.Reply(status=200, body={"at": int(datetime.now(UTC).timestamp()) - 3600, "failed": False})
    return operations.Reply(status=404, body={})


print(json.dumps(details), flush=True)
# One pretend server answers for both of the real ones.
operations.PRIVATE_SETTINGS_SOCKET.unlink(missing_ok=True)
operations.PRIVATE_SETTINGS_SOCKET.symlink_to(operations.SOCKET)
try:
    with patch.multiple(operations, perform=reply, WORKER_OPERATIONS=()):
        operations.serve_operations(env.registry)
finally:
    operations.PRIVATE_SETTINGS_SOCKET.unlink()
"""


def compose_files(directory: Path, lane: str, project: str) -> Path:
    prepare_server(directory / "tls", SERVER)
    for name in ("reader", "events", "merge-fixture", "host-backups"):
        (directory / "private" / name).mkdir(parents=True)
    for name in ("odoo", "postgres"):
        (directory / f"{name}-password").write_text(secrets.token_hex())
    now = datetime.now(UTC)
    backup = BackupStatus(
        subject=SERVER,
        checked_at=now,
        valid_until=now + timedelta(days=1),
        newest_at=now - timedelta(hours=1),
        max_age_seconds=172800,
    )
    (directory / "private" / "host-backups" / "control.json").write_text(backup.model_dump_json())
    # Launchplane has been watched from outside for five days, and was away for a while two days ago.
    looked, away = int(now.timestamp()) + 120, int((now - timedelta(days=2)).timestamp())
    seen = ((int((now - timedelta(days=5)).timestamp()), "up"), (away, "down"), (away + 1200, "up"))
    (directory / "private" / "host-backups" / HISTORY).write_text(json.dumps({"looked": looked, "seen": seen}))
    override = directory / "compose.json"
    override.write_text(
        json.dumps(
            {
                "services": {
                    "odoo": {
                        "build": {"context": str(ROOT)},
                        "command": ["odoo", "-c", "/etc/odoo.conf", "--workers=0", "--max-cron-threads=0"],
                        "environment": {
                            "LAUNCHPLANE_DEFAULT_HOST": "",
                            "LAUNCHPLANE_CONTROL_DATASET": SERVER,
                            "PLATFORM_INSTANCE": lane,
                        },
                    },
                    "reader": {"image": f"{project}-odoo", "environment": {"LAUNCHPLANE_DEFAULT_HOST": ""}},
                },
                "secrets": {name + "_password": {"file": str(directory / f"{name}-password")} for name in ("odoo", "postgres")},
            }
        )
    )
    (directory / "ports.yaml").write_text(
        'services:\n  odoo:\n    image: !reset null\n    ports: !override\n      - "127.0.0.1::8069"\n'
    )
    return override


def compose(command: list[str], *args: str, input_text: str | None = None, capture: bool = False) -> str:
    result = subprocess.run(  # noqa: S603
        [*command, *args],
        input=input_text,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        check=True,
    )
    return result.stdout.strip() if capture else ""


def prepare_server(tls: Path, name: str) -> Path:
    prepared = tls / "hosts" / name
    if not prepared.exists():
        prepared.mkdir(parents=True)
        (prepared / "address").write_text("tcp://127.0.0.1:1\n")
        (prepared / "current").symlink_to("unused")
    return prepared


@contextmanager
def serve_reading(command: list[str], tls: Path, name: str, source: str) -> Generator[dict[str, str | int]]:
    prepared = prepare_server(tls, name)
    container = f"{name}-{uuid4().hex[:8]}"
    run = [
        *command,
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--name",
        container,
        "reader",
        "odoo",
        "shell",
        "-c",
        "/etc/odoo.conf",
        "--no-http",
        "--log-level=error",
    ]
    try:
        with subprocess.Popen(run, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:  # noqa: S603
            try:
                assert process.stdin and process.stdout
                process.stdin.write(f"{source}\n{READING}")
                process.stdin.close()
                if not (witness := process.stdout.readline()):
                    raise RuntimeError("The disposable Odoo reader exited before its server could answer.")
                details = json.loads(witness)
                compose(
                    command,
                    "exec",
                    "-T",
                    "odoo",
                    "sh",
                    "-ec",
                    "for n in $(seq 1 30); do test ! -S /run/launchplane-operations/reader.sock || exit 0; sleep 1; done; exit 1",
                )
                yield details
            finally:
                subprocess.run(["docker", "stop", "--time", "3", container], check=False, capture_output=True)  # noqa: S603, S607
    finally:
        (prepared / "current").unlink()
        (prepared / "address").unlink()
        prepared.rmdir()


@contextmanager
def fixture(directory: Path, password: str, lane: str) -> Generator[str]:
    project = f"launchplane-shots-{uuid4().hex[:12]}"
    config = compose_files(directory, lane, project)
    command = [
        "docker",
        "compose",
        "--project-directory",
        str(directory),
        "-p",
        project,
        "-f",
        str(ODOO / "compose.yaml"),
        "-f",
        str(config),
        "-f",
        str(directory / "ports.yaml"),
    ]
    for name in ("database.sql", "odoo.conf"):
        (directory / name).symlink_to(ODOO / name)
    try:
        compose(command, "build", "odoo")
        compose(
            command,
            "run",
            "--rm",
            "-T",
            "odoo",
            "odoo",
            "-c",
            "/etc/odoo.conf",
            "-i",
            "launchplane",
            "--without-demo=True",
            "--stop-after-init",
        )
        compose(
            command,
            "run",
            "--rm",
            "-T",
            # A copy's rows come from the live site. It can't make them itself.
            "-e",
            "PLATFORM_INSTANCE=",
            "odoo",
            "odoo",
            "shell",
            "-c",
            "/etc/odoo.conf",
            "--no-http",
            "--log-level=error",
            input_text=f"fixture_password = {password!r}\n{SEED}",
        )
        compose(command, "up", "-d", "--wait", "odoo")
        return_address = compose(command, "port", "odoo", "8069", capture=True)
        # A copy has no server to ask.
        server = f'details = {{}}\nhost = env["launchplane.host"].search([("name", "=", {SERVER!r})])'
        with nullcontext() if lane else serve_reading(command, directory / "tls", SERVER, server):
            yield f"http://{return_address}"
    finally:
        compose(command, "down", "--rmi", "local", "--volumes", "--remove-orphans")


def context_for(browser: Browser, origin: str, variant: str) -> BrowserContext:
    dark = variant == "dark"
    touch = variant in ("phone", "ipad", "ipad-wide")
    context = browser.new_context(viewport=VIEWPORTS[variant], has_touch=touch, color_scheme="dark" if dark else "light")
    context.add_cookies([{"name": "color_scheme", "value": "dark" if dark else "light", "url": origin}])
    return context


def capture_view(page: Page, origin: str, view: str, ready: str, image: Path, *, dark: bool) -> None:
    response = page.goto(f"{origin}/odoo/{view}", wait_until="domcontentloaded")
    if not response or not response.ok or page.url.split("?", 1)[0] != f"{origin}/odoo/{view}":
        raise RuntimeError(f"Odoo did not open {view}.")
    page.locator(ready).first.wait_for()
    if dark:
        page.locator("link[href*='assets_web_dark']").first.wait_for(state="attached")
    page.evaluate("document.fonts.ready")
    page.screenshot(path=image, animations="disabled")


def wait_for_odoo(origin: str) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            reply = requests.get(f"{origin}/web/health", timeout=2)
            if reply.ok:
                return
        except requests.ConnectionError:
            time.sleep(1)
        else:
            time.sleep(1)
    raise RuntimeError("The disposable Odoo fixture did not start.")


def capture_fixture(origin: str, view: str, ready: str, output: Path, password: str) -> None:
    wait_for_odoo(origin)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            for variant in VIEWPORTS:
                context = context_for(browser, origin, variant)
                try:
                    reply = context.request.post(
                        f"{origin}/web/session/authenticate",
                        data={
                            "jsonrpc": "2.0",
                            "method": "call",
                            "params": {
                                "db": "launchplane_odoo",
                                "login": FIXTURE_LOGIN,
                                "password": password,
                            },
                        },
                    )
                    if not reply.ok or not reply.json().get("result", {}).get("uid"):
                        raise RuntimeError("The screenshot fixture could not sign in to Odoo.")
                    target = seat_view(context, origin) if view == "seat" else view
                    capture_view(
                        context.new_page(),
                        origin,
                        target,
                        ready,
                        output / f"{view.replace('/', '-')}-{variant}.png",
                        dark=variant == "dark",
                    )
                finally:
                    context.close()
        finally:
            browser.close()


def seat_view(context: BrowserContext, origin: str) -> str:
    response = context.request.post(
        f"{origin}/web/dataset/call_kw/res.users/search_read",
        data={
            "jsonrpc": "2.0",
            "method": "call",
            "params": {
                "model": "res.users",
                "method": "search_read",
                "args": [[["login", "=", "example-seat"]], ["id"]],
                "kwargs": {},
            },
        },
    )
    [seat] = response.json()["result"]
    return f"users/{seat['id']}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Capture a Launchplane view from a disposable Odoo fixture.")
    parser.add_argument("view", help="Home, Seat, or the Launchplane view name from its /odoo/ URL")
    parser.add_argument("--output", required=True, type=Path, help="Directory for the screenshots")
    parser.add_argument("--ready", help="CSS selector that signals a view has rendered")
    parser.add_argument("--lane", choices=("", "testing", "preview"), default="", help="Show the view as this copy of Launchplane")
    args = parser.parse_args()
    requested: str = args.view
    view = {"home": HOME, "seat": "seat"}.get(requested.casefold(), requested)
    if view != "seat" and not re.fullmatch(r"launchplane-[a-z0-9-]+(/[0-9]+)?", view):
        parser.error("Use Home, Seat, or a launchplane-* view name from its /odoo/ URL.")
    ready = args.ready or READY.get(view, ".o_action")
    args.output.mkdir(parents=True, exist_ok=True)
    password = secrets.token_hex()
    with (
        tempfile.TemporaryDirectory(prefix="fixture-", dir=args.output) as scratch,
        fixture(Path(scratch), password, args.lane) as origin,
    ):
        capture_fixture(origin, view, ready, args.output, password)


if __name__ == "__main__":
    main()
