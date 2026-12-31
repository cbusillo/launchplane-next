import argparse
import json
import re
import secrets
import subprocess
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import requests
from playwright.sync_api import Browser, BrowserContext, Page, ViewportSize, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
ODOO = ROOT / "deploy" / "odoo"
HOME = "launchplane-home"
READY = {HOME: ".lp_home_cell:visible", "seat": '[name="launchplane_seat_product_ids"]'}
FIXTURE_LOGIN = "screenshot-fixture"
VIEWPORTS: dict[str, ViewportSize] = {
    "desktop": {"width": 1440, "height": 1000},
    "phone": {"width": 390, "height": 844},
    "ipad": {"width": 834, "height": 1194},
    "ipad-wide": {"width": 1194, "height": 834},
    "dark": {"width": 1440, "height": 1000},
}

SEED = """
from datetime import datetime, timedelta

from odoo import Command
from launchplane.public_check import Outcome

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
    ("example-catalog", "Example Catalog", Outcome.STUCK),
):
    address = f"https://{slug}.example.invalid"
    contact = env["res.partner"].create({"name": f"{label} Client"})
    product = env["launchplane.product"].create({
        "name": slug, "label": label, "description": {"health_path": "/"},
        "public_address": address, "client_id": contact.id, "responsible_id": viewer.id,
    })
    checked = datetime.now().replace(microsecond=0)
    env["launchplane.public.check"].create({
        "product_id": product.id, "address": address, "health_path": "/", "outcome": outcome,
        "observed": checked, "checked": checked, "latest": True,
    })
    products.append(product)
seat = env["res.users"].create({
    "name": "Example seat", "login": "example-seat",
    "launchplane_seat_product_ids": [Command.set([product.id for product in products])],
    "group_ids": [Command.set([env.ref("launchplane.group_agent").id])],
})
now = datetime.now().replace(microsecond=0)
preview = env["launchplane.lane.registration"].create({"product_id": products[2].id, "name": "preview-12"})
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
env.cr.commit()
"""


def compose_files(directory: Path, lane: str) -> Path:
    (directory / "tls").mkdir()
    for name in ("reader", "events", "merge-fixture", "host-backups"):
        (directory / "private" / name).mkdir(parents=True)
    for name in ("odoo", "postgres"):
        (directory / f"{name}-password").write_text(secrets.token_hex())
    override = directory / "compose.json"
    override.write_text(
        json.dumps(
            {
                "services": {
                    "odoo": {
                        "build": {"context": str(ROOT)},
                        "command": ["odoo", "-c", "/etc/odoo.conf", "--workers=0", "--max-cron-threads=0"],
                        "environment": {"LAUNCHPLANE_DEFAULT_HOST": "", "PLATFORM_INSTANCE": lane},
                    },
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


@contextmanager
def fixture(directory: Path, password: str, lane: str) -> Generator[str]:
    config = compose_files(directory, lane)
    command = [
        "docker",
        "compose",
        "--project-directory",
        str(directory),
        "-p",
        f"launchplane-shots-{uuid4().hex[:12]}",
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
