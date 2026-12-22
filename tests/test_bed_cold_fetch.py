import json
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import requests

from launchplane.product import Product
from launchplane.storage import OVERLAY_IMAGE
from launchplane.workflow import Publisher
from tests import bed
from tests.bed_odoo import SignedIn, describe, retire_with_its_data
from tests.odoo_product import ATTACHMENT, ATTACHMENT_BYTES, first_start_product
from tests.test_bed_odoo import visit_attachment
from tests.website_builds import WEBSITE_A, WEBSITE_PAGE, prepare_websites

pytestmark = [
    bed.needs_test_bed,
    bed.optional_bed_fixture(
        not os.getenv("LAUNCHPLANE_COLD_FETCH_PROOF"), reason="requires the dedicated cold-fetch Odoo and scratch"
    ),
]

WORKFLOW = ".github/workflows/build.yml"


@dataclass(frozen=True)
class Publication:
    product: str
    repository: str
    run: int
    commit: str

    @property
    def image(self) -> str:
        return f"ghcr.io/{self.repository}"

    @property
    def move(self) -> str:
        return f"/lanes/{self.product}/testing/move"

    def published_image(self) -> str:
        args = [self.repository, str(self.run), self.commit, WORKFLOW]
        cmd = ["docker", "exec", "-i", os.environ["LAUNCHPLANE_CONTROL_CONTAINER"], "/venv/bin/python", "-", *args]
        return bed.on_control(shlex.join(cmd), given=Path(__file__).with_name("cold_publisher.py").read_text()).strip()

    def visit(self, path: str) -> bytes:
        connection = bed.scratch_connection(timeout=10)
        try:
            connection.request("GET", path, headers={"Host": f"testing.{self.product}.test"})
            response = connection.getresponse()
            content = response.read()
            if response.status != 200:
                raise bed.UnexpectedAnswer(f"{self.product} returned HTTP {response.status}")
            return content
        finally:
            connection.close()

    def move_by_run(self, image: str, *, actor: str | None = None) -> dict[str, Any]:
        headers = {"Idempotency-Key": uuid4().hex}
        status, admitted = bed.ask(self.move, {"run": self.run}, headers=headers)
        assert status == 202 and admitted["build"] == image
        public = requests.get(f"{bed.LAUNCHPLANE_URL}/requests", timeout=10)
        assert public.status_code == 401 and public.json() == {"error": "Sign in to see requests."}
        status, queue = bed.ask("/requests")
        assert status == 200
        assert admitted["id"] in {row["id"] for row in queue["unfinished"] + queue["ended"]}
        ended = bed.request_ended(admitted["id"], seconds=600)
        if actor:
            assert admitted["asked_by"] == ended["asked_by"] == actor
            status, replay = bed.ask(self.move, {"run": self.run}, headers=headers)
            assert status == 202 and replay["id"] == ended["id"]
            assert not ended.get("release_changes") and not replay.get("release_changes")
            assert "release_review" not in ended["answer"]
        return ended


SITE = Publication("cold-site", "cbusillo/sellyouroutboard", 44324709893, "676d047f66176709c72b5105c4d821123be7a114")
ODOO = Publication("cold-odoo", "cbusillo/odoo-tenant-tk", 46069914315, "785a68a9e55186a2c411c8151aebd5febfef79e4")


@pytest.fixture(scope="module")
def empty_cache() -> None:
    installed = bed.on_scratch("docker image ls --all --format '{{.Repository}}:{{.Tag}}'").splitlines()
    assert set(installed) <= {OVERLAY_IMAGE}, "Start the isolated watch with python -m tests.cold_watch."


def previous_site() -> str:
    if SITE.visit("/").strip() != WEBSITE_PAGE.encode():
        raise bed.UnexpectedAnswer("The previous website stopped serving its page.")
    return "previous site"


def check_denial(image: str, previous: str) -> None:
    label = shlex.quote(f"label=launchplane.build={image}")
    clock = "docker info --format '{{.SystemTime}}'"
    since = bed.on_scratch(clock).strip()
    worker = shlex.quote(os.environ["LAUNCHPLANE_COLD_WORKER"])
    identity = f"docker inspect --format '{{{{.Id}}}} {{{{.State.Pid}}}}' {worker}"
    original_worker = bed.on_control(identity)
    with bed.request_loop(previous_site) as visits:
        status, admitted = bed.ask(SITE.move, {"build": image})
        assert status == 202
        denied = bed.request_ended(admitted["id"], seconds=180)
        reason = (denied["error"] or "").lower()
        assert denied["stands"] == "failed" and f"fetching image {image}" in reason
        assert any(word in reason for word in ("unauthorized", "denied", "forbidden", "authentication required"))
        assert previous_site()
    assert bed.on_control(identity) == original_worker
    until = bed.on_scratch(clock).strip()
    events = f"docker events --since {shlex.quote(since)} --until {shlex.quote(until)} --filter type=container --filter event=create"
    assert not bed.on_scratch(f"{events} --filter {label}").strip()
    assert not bed.on_scratch(f"docker ps -aq --filter {label}").strip()
    assert not bed.on_scratch(f"docker image ls -q --filter reference={shlex.quote(image)}").strip()
    assert bed.on_scratch(f"docker inspect --format '{{{{.State.Running}}}}' {shlex.quote(previous)}").strip() == "true"
    assert visits.answers and not visits.failures
    print(  # noqa: T201
        f"Denied request {denied['id']}: no candidate; {len(visits.answers)} outside visits, zero failures."
    )


def check_delivery(publication: Publication, image: str, *, actor: str | None = None) -> dict[str, Any]:
    result = publication.move_by_run(image, actor=actor)
    ref = shlex.quote(image)
    received = json.loads(bed.on_scratch(f"docker image inspect --format '{{{{json .RepoDigests}}}}' {ref}"))
    assert image in received
    worker = shlex.quote(os.environ["LAUNCHPLANE_COLD_WORKER"])
    entry = bed.on_control(f"docker logs {worker} 2>&1 | grep -F -- {shlex.quote(f'Fetched {image} in ')} | tail -1")
    timing = re.search(rf"Fetched {re.escape(image)} in ([\d.]+) s", entry)
    assert timing
    print(f"{publication.repository} run {publication.run} commit {publication.commit}:")  # noqa: T201
    print(f"  publisher {image}\n  scratch   {next(item for item in received if item == image)}\n  pull {timing[1]} s")  # noqa: T201
    return result


def serving_container(result: dict[str, Any], image: str) -> str:
    assert result["stands"] == "done" and result["answer"]["outcome"] == "switched", (
        f"Request {result['id']} ended {result['stands']}: {result['error']}"
    )
    container = result["answer"]["container_receiving_visitors"]
    running = bed.on_scratch(f"docker inspect --format '{{{{.Image}}}}' {shlex.quote(container)}")
    assert running == bed.on_scratch(f"docker image inspect --format '{{{{.Id}}}}' {shlex.quote(image)}")
    return container


@pytest.fixture(scope="module")
def website_delivery(request: pytest.FixtureRequest) -> tuple[str, dict[str, Any]]:
    request.getfixturevalue("empty_cache")
    image = SITE.published_image()
    prepare_websites()
    describe(SITE.product, Product())
    status, original = bed.ask_and_wait(SITE.move, {"build": WEBSITE_A}, 240)
    assert status == 200 and original["outcome"] == "switched"
    status, refused = bed.ask(SITE.move, {"build": "nginx:1.30.6-alpine"})
    assert status == 202
    stock = bed.request_ended(refused["id"])
    assert stock["stands"] == "failed" and stock["answer"]["outcome"] == "check failed"
    assert previous_site()
    print(f"Stock nginx request {stock['id']} failed the page check; the original website still serves.")  # noqa: T201
    check_denial(image, original["container_receiving_visitors"])
    describe(SITE.product, Product(health_path="/api/health", port=3000, publisher=Publisher(SITE.repository, WORKFLOW, SITE.image)))
    return image, check_delivery(SITE, image)


def test_cold_published_build(website_delivery: tuple[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    check_website(*website_delivery)
    odoo = ODOO.published_image()
    describe(ODOO.product, first_start_product())
    prefix = f"cold-agent-{uuid4().hex[:8]}"
    setup = "from odoo.addons.launchplane.tests.people import prepare, remove"
    try:
        agent = json.loads(
            bed.odoo_shell(f"{setup}\nimport json\nprint(json.dumps(prepare(env, {prefix!r}, held=({ODOO.product!r},))['agent']))")
        )
        with monkeypatch.context() as identity:
            identity.setenv("LAUNCHPLANE_TEST_BEARER", agent["key"])
            result = check_delivery(ODOO, odoo, actor=agent["login"])
            for lane, expected in (("production", 403), ("preview-999", 422)):
                status, refused = bed.ask(f"/lanes/{ODOO.product}/{lane}/move", {"run": ODOO.run})
                assert status == expected, refused
        container = serving_container(result, odoo)
        assert b"csrf_token" in ODOO.visit("/web/login")
        attachment = visit_attachment(ODOO.product, container, odoo, ATTACHMENT)
        assert attachment == ATTACHMENT_BYTES
        with pytest.raises(SystemExit, match="Access Denied"):
            SignedIn(ODOO.product, "testing")
    finally:
        try:
            retire_with_its_data(ODOO.product, "testing")
        finally:
            bed.odoo_shell(f"{setup}\nremove(env, {prefix!r})")
    print(f"Outside Odoo login: HTTP 200. Odoo served {attachment!r}; factory login refused.")  # noqa: T201


def check_website(image: str, result: dict[str, Any]) -> None:
    serving_container(result, image)
    health = json.loads(SITE.visit("/api/health"))
    assert health["status"] == "ok" and health["revision"] == SITE.commit
    page = SITE.visit("/").lower()
    assert b"sellyouroutboard" in page and b"welcome to nginx!" not in page
    print(f"Outside website: published revision {health['revision']} and product homepage.")  # noqa: T201
