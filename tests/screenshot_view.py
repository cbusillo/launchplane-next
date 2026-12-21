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
FIXTURE_LOGIN = "screenshot-fixture"
VIEWPORTS: dict[str, ViewportSize] = {
    "desktop": {"width": 1440, "height": 1000},
    "phone": {"width": 390, "height": 844},
    "dark": {"width": 1440, "height": 1000},
}

SEED = """
from datetime import datetime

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
    "group_ids": [Command.set([env.ref("launchplane.group_agent").id])],
})
asks = env["launchplane.question"].with_user(seat)
questions = asks.create([
    {
        "product_id": products[1].id, "subject": "Release the fix for the parts search?",
        "why": "Searching parts by model number finds nothing today. The fix is small and passed on a preview.",
        "recommendation": "Release it tonight, after the shop closes.", "otherwise": "Staff keep searching by name.",
        "yes_label": "Release it", "no_label": "Not yet",
    },
    {
        "product_id": products[0].id, "subject": "Send the new price list to the suppliers?",
        "why": "Three suppliers still quote last year's prices.",
        "recommendation": "Send it Monday morning. You see the draft first.",
        "otherwise": "Orders keep arriving at the old prices.", "yes_label": "Send Monday", "no_label": "Hold it",
    },
    {
        "product_id": products[2].id, "subject": "Move the catalog's images to cheaper storage?",
        "why": "Image storage is most of the catalog's hosting bill.",
        "recommendation": "Move them over a weekend. Visitors see no change.",
        "otherwise": "The bill stays the same.", "yes_label": "Move them", "no_label": "Leave them",
    },
    {
        "step": "41", "subject": "Rename the testing bucket?", "why": "Two names confuse the testers.",
        "recommendation": "Use the short name.", "otherwise": "Both names stay.",
        "yes_label": "Rename it", "no_label": "Keep both",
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
env["launchplane.decision"].with_user(viewer)._decide(questions[3], "Rename it")
env.cr.commit()
"""


def compose_files(directory: Path) -> Path:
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
                        "environment": {"LAUNCHPLANE_DEFAULT_HOST": ""},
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
def fixture(directory: Path, password: str) -> Generator[str]:
    config = compose_files(directory)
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
    context = browser.new_context(viewport=VIEWPORTS[variant], color_scheme="dark" if dark else "light")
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
                    capture_view(
                        context.new_page(),
                        origin,
                        view,
                        ready,
                        output / f"{view.replace('/', '-')}-{variant}.png",
                        dark=variant == "dark",
                    )
                finally:
                    context.close()
        finally:
            browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Capture a Launchplane view from a disposable Odoo fixture.")
    parser.add_argument("view", help="Home or the Launchplane view name from its /odoo/ URL")
    parser.add_argument("--output", required=True, type=Path, help="Directory for the screenshots")
    parser.add_argument("--ready", help="CSS selector that signals a view has rendered")
    args = parser.parse_args()
    view = HOME if args.view.casefold() == "home" else args.view
    if not re.fullmatch(r"launchplane-[a-z0-9-]+(/[0-9]+)?", view):
        parser.error("Use Home or a launchplane-* view name from its /odoo/ URL.")
    ready = args.ready or (".lp_home_product" if view == HOME else ".o_action")
    args.output.mkdir(parents=True, exist_ok=True)
    password = secrets.token_hex()
    with tempfile.TemporaryDirectory(prefix="fixture-", dir=args.output) as scratch, fixture(Path(scratch), password) as origin:
        capture_fixture(origin, view, ready, args.output, password)


if __name__ == "__main__":
    main()
