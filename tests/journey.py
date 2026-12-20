import base64
import hashlib
import json
import os
import re
import shlex
import signal
from argparse import ArgumentParser
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import Any
from uuid import uuid4

from launchplane.guest_backup import Archive
from launchplane.instance import web_address_of
from launchplane.odoo import SERVER
from tests.backup_fixture import people_site, require_clean_bed
from tests.bed import (
    CONTROL_SHELL,
    LAUNCHPLANE_URL,
    SCRATCH_SHELL,
    bed_addresses,
    on_scratch,
    read_page,
    request_ended,
    resolve_bed_clients,
)
from tests.bed_odoo import retire_with_its_data
from tests.journey_api import JourneyAPI, Receipt, oid, ticket
from tests.journey_git import FixtureGit, wait_for
from tests.journey_host import BedHost
from tests.journey_records import clear, clear_merge, hold_fixture, merge_is_clear, register, stage_merge
from tests.odoo_product import ADDONS_PATH

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/journey-ci.yml"
ATTACHMENT = b"Invented attachment for the Launchplane Journey.\n"


def fixture_data(repo: str, *, odoo: bool) -> dict[str, Any]:
    source = {"repository": repo, "workflow": WORKFLOW, "image": f"ghcr.io/{repo.lower()}"}
    if not odoo:
        return {"port": 8080, "health_path": "/index.html", "publisher": source}
    return {
        "health_path": "/lp_journey/static/src/index.html",
        "database": {"image": "postgres:18-alpine"},
        "odoo": source
        | {
            "addons_path": ADDONS_PATH,
            "modules": ["website", "lp_journey"],
            "update": ["lp_journey"],
            "attachment": "journey-check",
            "sha256": hashlib.sha256(ATTACHMENT).hexdigest(),
            "first_start": {"attachment": base64.b64encode(ATTACHMENT).decode()},
        },
    }


def product_files(text: str, *, odoo: bool) -> dict[str, str]:
    body = f"<!doctype html><html><body><h1>{text}</h1></body></html>\n"
    if not odoo:
        return {
            "Dockerfile": 'FROM busybox:1.37\nCOPY index.html /srv/index.html\nCMD ["httpd", "-f", "-p", "8080", "-h", "/srv"]\n',
            "index.html": body,
        }
    house = (ROOT / "deploy/odoo/Dockerfile").read_text().splitlines()[0].split()[1]
    return {
        "Dockerfile": f"FROM {house}\nCOPY lp_journey /opt/project/addons/lp_journey\n",
        "lp_journey/__init__.py": "",
        "lp_journey/__manifest__.py": repr(
            {"name": "Journey Website", "version": "1.0", "depends": ["website"], "license": "LGPL-3"}
        ),
        "lp_journey/static/src/index.html": body,
    }


def page(receipt: Receipt, name: str, lane: str, origin: str, path: str, expected: str, *, live: bool = False) -> None:
    started = monotonic()
    address = web_address_of(name, lane)

    def check() -> int | None:
        code, headers, body = read_page(address, path, origin=origin)
        if code != 200 or expected.encode() not in body:
            return None
        if ("noindex" in headers.get_all("X-Robots-Tag", [])) == live:
            raise RuntimeError(f"Search indexing does not match the release at {address}.")
        return code

    status = wait_for(f"{lane} page", check, seconds=30)
    receipt.record("served page", {"lane": lane, "address": address, "status": status, "marker": expected}, started=started)


def published_change(git: FixtureGit, label: str, text: str, *, odoo: bool) -> tuple[int, str, int]:
    number, revision = git.change(label, product_files(text, odoo=odoo))
    return number, revision, git.publication(revision, "pull_request")


def move(api: JourneyAPI, name: str, lane: str, run: int) -> dict[str, Any]:
    number = api.admit(f"{lane} verified build", name, lane, "move", {"run": run})
    return api.wait(f"{lane} move", number)


def refresh(api: JourneyAPI, name: str, bed: BedHost) -> dict[str, Any]:
    number = api.admit("testing restore", name, "testing", "refresh", {})
    return api.wait("testing restored from production", number, storage=bed.verify_archives)


def witness(
    receipt: Receipt, name: str, result: dict[str, Any], bed: BedHost, lane: str, *, write: str = "", expect: tuple[str, ...] = ()
) -> None:
    container = str(result["container_receiving_visitors"])
    label = '{{index .Config.Labels "launchplane.product"}}'
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]+", container):
        raise RuntimeError("The fixture move did not identify a container.")
    inspect = ["docker", "inspect", "--format", label, container]
    command = ["docker", "exec", "-i", container, SERVER, "shell", "--no-http", "--log-level=error"]
    code = (
        "import json\n"
        "param = env['ir.config_parameter'].sudo()\n"
        "key = 'lp_journey_witness'\n"
        "seen = json.loads(param.get_str(key, '[]'))\n"
        f"expect = {expect!r}\n"
        f"write = {write!r}\n"
        "assert all(item in seen for item in expect), 'The fixture database lost an expected record'\n"
        "if write and write not in seen:\n"
        "    seen.append(write)\n"
        "    param.set_str(key, json.dumps(seen))\n"
        "    env.cr.commit()\n"
        "print(json.dumps(seen))\n"
    )
    if lane == "production":
        guest = ("pct", "exec", str(bed.guest), "--")
        if bed.remote(*guest, *inspect).strip() != name:
            raise RuntimeError("Production did not identify the Journey instance.")
        reply = bed.remote(*guest, *command, given=code)
    else:
        if on_scratch(shlex.join(inspect)).strip() != name:
            raise RuntimeError("Testing did not identify the Journey instance.")
        reply = on_scratch(shlex.join(command), given=code)
    seen = json.loads(reply.strip().splitlines()[-1])
    receipt.record("fixture database witness", {"lane": lane, "seen": seen})


def production(api: JourneyAPI, bed: BedHost, number: int) -> dict[str, Any]:
    moved = api.wait("production switch", number, storage=bed.verify_archives)
    if moved.get("outcome") != "switched":
        raise RuntimeError("Launchplane did not confirm a full production switch.")

    row = api.reader.get(f"{LAUNCHPLANE_URL}/requests/{number}", timeout=30)
    row.raise_for_status()
    generation = str(row.json()["generation"])

    def verified() -> str | None:
        bed.verify_archives()
        for stored in map(Archive.model_validate, bed.archives()):
            proof = stored.release()
            if (
                proof
                and proof.facts.generation == generation
                and proof.facts.release_build == moved["build"]
                and stored.ctime in bed.checked
            ):
                return stored.volid
        return None

    archive = wait_for("exact PBS verification", verified)
    rows = json.loads(
        bed.remote(
            "pvesh",
            "get",
            f"/nodes/{bed.node}/lxc/{bed.guest}/snapshot",
            "--output-format",
            "json",
        )
    )
    snapshot = f"lp-{generation}"
    if snapshot not in {row["name"] for row in rows}:
        raise RuntimeError("The scoped production LXC did not report this release's snapshot.")
    api.receipt.record("production backup and snapshot", {"release": number, "snapshot": snapshot, "archive": archive})
    return moved


def release_tested(
    api: JourneyAPI, bed: BedHost, name: str, run: int, *, build: str, changes: str, source: str
) -> tuple[int, dict[str, Any]]:
    release = api.request_release(name, run, changes, source)
    review = ticket(api.wait("tested release review", release, storage=bed.verify_archives), "release_review")
    accepted = api.accept(oid(review.get("review")), build)
    active = production(api, bed, accepted)
    if active["build"] != build:
        raise RuntimeError("The site did not switch to the Client-accepted digest.")
    return accepted, active


def exercise(
    api: JourneyAPI, git: FixtureGit, bed: BedHost, name: str, description: dict[str, Any], source: str, *, odoo: bool
) -> None:
    start, wanted = f"{name}-before", f"{name}-after"
    outside = f"https://{bed.name}.{bed.settings['guest_domain']}"
    path = str(description["health_path"])
    _, _, baseline = published_change(git, "baseline", start, odoo=odoo)
    requested = api.request_release(name, baseline, "Start the empty Prelaunch fixture.", source)
    ready = api.wait("Prelaunch testing", requested)["release_review"]
    if not ready.get("standing_acceptance"):
        raise RuntimeError(f"Prelaunch did not queue on standing acceptance: {ready.get('waiting', '')}")
    first = oid(ready["request"])
    prelaunch = production(api, bed, first)
    page(api.receipt, name, "production", outside, path, start)
    if odoo:
        witness(api.receipt, name, prelaunch, bed, "production", write=start)
        testing = refresh(api, name, bed)
        witness(api.receipt, name, testing, bed, "testing", expect=(start,))

    api.first_live(name)
    baseline_release, original = release_tested(
        api,
        bed,
        name,
        baseline,
        build=str(prelaunch["build"]),
        changes="Accept the tested baseline for First live release.",
        source=source,
    )
    page(api.receipt, name, "production", outside, path, start, live=True)

    change, revision, run = published_change(git, "change", wanted, odoo=odoo)
    candidate = move(api, name, f"preview-{change}", run)
    page(api.receipt, name, f"preview-{change}", str(bed.settings["scratch_origin"]), path, wanted)
    review = api.prepare_change(name, change)
    api.approve_change(review, str(candidate["build"]), revision)
    landed = api.merge_change(name, change, revision)
    git.confirmed_merge(change, revision)
    clear_merge(name)
    tested = git.publication(landed, "push")
    verified = move(api, name, "testing", tested)
    page(api.receipt, name, "testing", str(bed.settings["scratch_origin"]), path, wanted)
    if odoo:
        refresh(api, name, bed)
    accepted, active = release_tested(
        api, bed, name, tested, build=str(verified["build"]), changes="Release the tested website change.", source=source
    )
    page(api.receipt, name, "production", outside, path, wanted, live=True)
    if odoo:
        witness(api.receipt, name, active, bed, "production", write=wanted, expect=(start,))

    move(api, name, "testing", baseline)
    if odoo:
        refresh(api, name, bed)
    restored = production(api, bed, api.rollback(name, accepted, earlier=baseline_release))
    page(api.receipt, name, "production", outside, path, start, live=True)
    if restored["build"] != original["build"] or (odoo and restored["data_set"] != active["data_set"]):
        raise RuntimeError("The rollback did not return to the earlier build on the current production data.")
    if odoo:
        witness(api.receipt, name, restored, bed, "production", expect=(start, wanted))


def settle_requests(api: JourneyAPI, name: str) -> None:
    deadline = monotonic() + 600
    while monotonic() < deadline:
        api.guard()
        response = api.reader.get(f"{LAUNCHPLANE_URL}/requests", timeout=30)
        response.raise_for_status()
        pending = [oid(item["id"]) for item in response.json()["unfinished"] if item["product"] == name]
        if not pending:
            return
        for number in pending:
            cancelled = api.reader.post(f"{LAUNCHPLANE_URL}/requests/{number}/cancel", json={}, timeout=30)
            if cancelled.status_code == 403:
                status, _ = api.post(f"/requests/{number}/rollback/cancel", {"csrf_token": api.csrf()})
            else:
                status = cancelled.status_code
            if status == 503:
                sleep(3)
                continue
            if status not in {200, 202, 409}:
                raise RuntimeError(f"Could not settle the scoped request {number} (HTTP {status}).")
            request_ended(number, seconds=max(1, deadline - monotonic()))
    raise RuntimeError("Launchplane still reports unfinished fixture requests.")


def retire_lanes(api: JourneyAPI, name: str) -> None:
    from tests.bed import read_running

    hold_fixture(name)
    settle_requests(api, name)
    running = read_running(complete_parts=True)
    lanes = {
        str(item["lane"])
        for part in ("instances", "data_sets")
        for item in running[part]
        if item["product"] == name and item.get("lane") != "production"
    }
    for lane in sorted(lanes):
        retire_with_its_data(name, lane, running=running)
    settle_requests(api, name)
    final = read_running(complete_parts=True)
    left = [
        item
        for field in ("instances", "data_sets")
        for item in final[field]
        if item["product"] == name and item.get("lane") != "production"
    ]
    if left:
        raise RuntimeError("Testing or preview parts belonging to this run remain.")
    api.receipt.record("testing and preview readback", {"product": name, "left": []})


def cleanup_call(action: Callable[[], object], errors: list[str], description: str) -> None:
    try:
        action()
    except (Exception, SystemExit, KeyboardInterrupt) as error:  # noqa: BLE001
        errors.append(f"{description}: {error}")


def pass_for(github: Path, settings: dict[str, Any], bed: BedHost, receipt: Receipt, *, odoo: bool) -> None:
    name = f"lp-journey-{uuid4().hex[:12]}-{'odoo' if odoo else 'site'}"
    git = FixtureGit(github, str(settings["odoo_repo" if odoo else "site_repo"]), name, receipt)
    description = fixture_data(git.repo, odoo=odoo)
    source = str(settings["issue"])
    if not merge_is_clear():
        raise RuntimeError("The bed still has merge settings from another fixture.")
    errors: list[str] = []
    old_key = os.environ.pop("LAUNCHPLANE_TEST_BEARER", None)
    unsettled = False
    passed = False
    signals = {number: signal.getsignal(number) for number in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}

    def after_settle(action: Callable[[], object], label: str) -> None:
        if unsettled:
            errors.append(f"{label}: this product still has unsettled work")
        else:
            cleanup_call(action, errors, label)

    def settle(session: JourneyAPI) -> None:
        nonlocal unsettled
        retire_lanes(session, name)
        unsettled = False
        cleanup_call(lambda: session.remove_fixture_images(git.repo), errors, "remove scratch fixture images")

    try:
        with TemporaryDirectory(prefix=name + "-", dir=receipt.path.parent) as private, ExitStack() as cleanup:
            cleanup.callback(cleanup_call, git.remove_package, errors, "remove fixture package")
            cleanup.callback(cleanup_call, git.close_traces, errors, "close fixture PRs and branches")
            cleanup.callback(cleanup_call, git.restore_starting_files, errors, "restore the protected fixture tree")
            cleanup.callback(
                after_settle, lambda: receipt.record("Odoo readback", clear(name, bed.attachment)), "clear Odoo records"
            )
            cleanup.callback(after_settle, bed.remove, "destroy guest and PBS archives")
            cleanup.callback(after_settle, bed.detach, "remove attachment certificates")
            try:
                bed.create(name, Path(private))
                accounts = register(name, bed.attachment, description)
                os.environ["LAUNCHPLANE_TEST_BEARER"] = accounts["bearer"]
                api = JourneyAPI(receipt, accounts, bed.require_booking)
                cleanup.callback(api.close)
                cleanup.callback(cleanup_call, lambda: settle(api), errors, "settle requests and retire testing and preview")
                cleanup.callback(cleanup_call, lambda: clear_merge(name), errors, "revoke fixture merge token")
                stage_merge(name, git.repo, git.id, github)
                unsettled = True
                exercise(api, git, bed, name, description, source, odoo=odoo)
                passed = True
            finally:
                for number in signals:
                    signal.signal(number, signal.SIG_IGN)
    finally:
        for number, handler in signals.items():
            signal.signal(number, handler)
        if old_key is None:
            os.environ.pop("LAUNCHPLANE_TEST_BEARER", None)
        else:
            os.environ["LAUNCHPLANE_TEST_BEARER"] = old_key
        receipt.record("teardown", {"product": name, "passed": passed, "errors": errors})
        if errors:
            raise RuntimeError("Journey teardown has items left. See the receipt.")


def stop_run(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def retry_package_cleanup(github: Path, settings: dict[str, Any], prior: Path, receipt: Receipt) -> None:
    events = [json.loads(line) for line in prior.read_text().splitlines()]
    teardowns = [index for index, event in enumerate(events) if event["step"] == "teardown"]
    if not teardowns:
        raise RuntimeError("The prior receipt does not record a teardown.")
    last = events[teardowns[-1]]["answer"]
    name = str(last["product"])
    if not re.fullmatch(r"lp-journey-[0-9a-f]{12}-(odoo|site)", name) or not last.get("errors"):
        raise RuntimeError("The prior receipt does not identify a failed fixture cleanup.")
    attempt = events[(teardowns[-2] + 1) if len(teardowns) > 1 else 0 : teardowns[-1]]
    readbacks = {
        "guest and backup readback": "left",
        "Odoo readback": "remaining",
        "fixture refs and PR readback": "branches",
    }
    completed = {
        event["step"] for event in attempt if event["step"] in readbacks and event["answer"].get(readbacks[event["step"]]) == []
    }
    if completed != readbacks.keys():
        raise RuntimeError("Settle the fixture guest, lanes and protected tree before retrying package cleanup.")
    repo = str(settings["odoo_repo" if name.endswith("-odoo") else "site_repo"])
    fixture = FixtureGit(github, repo, name, receipt)
    fixture.revisions.update(str(event["answer"]["commit"]) for event in attempt if event["step"] == "fixture publishing")
    if not fixture.revisions:
        raise RuntimeError("The prior receipt does not identify a publishing revision.")
    fixture.remove_package()


def main() -> None:
    parser = ArgumentParser(description="Run both protected Launchplane Journey fixtures and prove teardown.")
    parser.add_argument(
        "bed_config", type=Path, help="Private configuration for the booked disposable bed and fixture repositories."
    )
    parser.add_argument("receipt", type=Path, help="New receipt file inside the task-evidence directory.")
    parser.add_argument("--preflight", action="store_true", help="Check inventory and fixture metadata without changing a resource.")
    parser.add_argument(
        "--retry-package-cleanup", type=Path, help="Retry the marked registry cleanup from a prior teardown receipt."
    )
    args = parser.parse_args()
    if not LAUNCHPLANE_URL or not args.receipt.parent.is_dir() or args.receipt.exists():
        parser.error("Supply the disposable control URL and a new receipt in the existing task-evidence directory.")
    settings = json.loads(args.bed_config.read_text())
    if not re.fullmatch(r"https://github\.com/[^/]+/[^/]+/issues/[0-9]+", settings["issue"]):
        parser.error("Use the owning Journey issue URL as the source of the fixture changes.")
    receipt = Receipt(args.receipt)
    host = BedHost(settings, receipt)
    github = Path(settings["github_helper"])
    if args.preflight:
        host.preflight()
        require_clean_bed(CONTROL_SHELL, [SCRATCH_SHELL], people_site())
        for key in ("odoo_repo", "site_repo"):
            FixtureGit(github, settings[key], "lp-journey-preflight", receipt)
        if not merge_is_clear():
            raise RuntimeError("The bed still has merge settings from another fixture.")
        return
    for signum in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(signum, stop_run)
    with host.booking(), resolve_bed_clients(bed_addresses()):
        if args.retry_package_cleanup:
            retry_package_cleanup(github, settings, args.retry_package_cleanup, receipt)
            return
        require_clean_bed(CONTROL_SHELL, [SCRATCH_SHELL], people_site())
        pass_for(github, settings, host, receipt, odoo=True)
        pass_for(github, settings, host, receipt, odoo=False)


if __name__ == "__main__":
    main()
