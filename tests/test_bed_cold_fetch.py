import http.client
import json
import os
import re
import shlex
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from launchplane.product import Product
from launchplane.workflow import Publisher
from tests import bed
from tests.bed_odoo import SignedIn, describe
from tests.odoo_product import ATTACHMENT, ATTACHMENT_BYTES, first_start_product
from tests.test_bed_odoo import visit_attachment

pytestmark = [
    bed.needs_test_bed,
    pytest.mark.skipif(not os.getenv("LAUNCHPLANE_COLD_FETCH_PROOF"), reason="requires the dedicated cold-fetch Odoo and scratch"),
]

WORKFLOW = ".github/workflows/build.yml"
DENY = """services:
  worker:
    environment:
      LAUNCHPLANE_REGISTRY_USER: nonexistent-cold-watch-user
      LAUNCHPLANE_REGISTRY_PASSWORD: invalid-cold-watch-login
"""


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
        connection = http.client.HTTPConnection(bed.SCRATCH_ADDRESS, timeout=10)
        try:
            connection.request("GET", path, headers={"Host": f"testing.{self.product}.test"})
            response = connection.getresponse()
            content = response.read()
            if response.status != 200:
                raise bed.UnexpectedAnswer(f"{self.product} returned HTTP {response.status}")
            return content
        finally:
            connection.close()

    def move_by_run(self, image: str) -> dict[str, Any]:
        status, admitted = bed.ask(self.move, {"run": self.run})
        assert status == 202 and admitted["build"] == image
        return bed.request_ended(admitted["id"], seconds=600)


SITE = Publication("cold-site", "cbusillo/sellyouroutboard", 44324709893, "676d047f66176709c72b5105c4d821123be7a114")
ODOO = Publication("cold-odoo", "cbusillo/odoo-tenant-tk", 46069914315, "785a68a9e55186a2c411c8151aebd5febfef79e4")


@pytest.fixture(scope="module")
def empty_cache() -> Generator[None]:
    lock = "flock -n /run/lock/launchplane-cold-watch.lock sh -c 'echo locked; cat >/dev/null'"
    with subprocess.Popen([*bed.CONTROL_SHELL, lock], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:  # noqa: S603
        assert process.stdout and process.stdout.readline().strip() == "locked", "Another cold-fetch watch owns this bed."
        assert not bed.on_scratch("docker image ls --all --quiet").strip(), "The cold-fetch watch needs an empty scratch engine."
        yield


@contextmanager
def registry_denied() -> Generator[None]:
    restart = "up -d --no-deps --no-build --force-recreate --wait worker"
    try:
        bed.on_control(f"{bed.ODOO_COMPOSE} -f compose.yaml -f compose.override.yaml -f - {restart}", given=DENY)
        yield
    finally:
        bed.on_control(f"{bed.ODOO_COMPOSE} {restart}")


def previous_site() -> str:
    if b"Welcome to nginx!" not in SITE.visit("/"):
        raise bed.UnexpectedAnswer("The previous website stopped serving its page.")
    return "previous site"


def check_denial(image: str, previous: str) -> None:
    label = shlex.quote(f"label=launchplane.build={image}")
    clock = "docker info --format '{{.SystemTime}}'"
    since = bed.on_scratch(clock).strip()
    with bed.request_loop(previous_site) as visits, registry_denied():
        denied = SITE.move_by_run(image)
        reason = (denied["error"] or "").lower()
        assert denied["stands"] == "failed" and f"fetching image {image}" in reason
        assert any(word in reason for word in ("unauthorized", "denied", "forbidden", "authentication required"))
        assert previous_site()
    until = bed.on_scratch(clock).strip()
    events = f"docker events --since {shlex.quote(since)} --until {shlex.quote(until)} --filter type=container --filter event=create"
    assert not bed.on_scratch(f"{events} --filter {label}").strip()
    assert not bed.on_scratch(f"docker ps -aq --filter {label}").strip()
    assert not bed.on_scratch(f"docker image ls -q --filter reference={shlex.quote(image)}").strip()
    assert bed.on_scratch(f"docker inspect --format '{{{{.State.Running}}}}' {shlex.quote(previous)}").strip() == "true"
    assert visits.answers and not visits.failures
    print(f"Denied request {denied['id']}: no candidate created; {len(visits.answers)} outside nginx visits, zero failures.")  # noqa: T201


def check_delivery(publication: Publication, image: str) -> dict[str, Any]:
    result = publication.move_by_run(image)
    ref = shlex.quote(image)
    received = json.loads(bed.on_scratch(f"docker image inspect --format '{{{{json .RepoDigests}}}}' {ref}"))
    assert image in received
    entry = bed.on_control(f"{bed.ODOO_COMPOSE} logs --no-color worker | grep -F -- {shlex.quote(f'Fetched {image} in ')} | tail -1")
    timing = re.search(rf"Fetched {re.escape(image)} in ([\d.]+) s", entry)
    assert timing
    print(f"{publication.repository} run {publication.run} commit {publication.commit}:")  # noqa: T201
    print(f"  publisher {image}\n  scratch   {next(item for item in received if item == image)}\n  pull {timing[1]} s")  # noqa: T201
    return result


def serving_container(result: dict[str, Any], image: str) -> str:
    assert result["stands"] == "done" and result["answer"]["outcome"] == "switched", f"Read request {result['id']} for its outcome."
    container = result["answer"]["container_receiving_visitors"]
    running = bed.on_scratch(f"docker inspect --format '{{{{.Image}}}}' {shlex.quote(container)}")
    assert running == bed.on_scratch(f"docker image inspect --format '{{{{.Id}}}}' {shlex.quote(image)}")
    return container


@pytest.fixture(scope="module")
def website_delivery(empty_cache: None) -> tuple[str, dict[str, Any]]:
    image = SITE.published_image()
    describe(SITE.product, Product())
    status, original = bed.ask_and_wait(SITE.move, {"build": "nginx:1.30.6-alpine"}, 240)
    assert status == 200 and original["outcome"] == "switched"
    describe(SITE.product, Product(health_path="/api/health", publisher=Publisher(SITE.repository, WORKFLOW, SITE.image)))
    check_denial(image, original["container_receiving_visitors"])
    return image, check_delivery(SITE, image)


def test_cold_published_build(website_delivery: tuple[str, dict[str, Any]]) -> None:
    _, website = website_delivery
    if website["stands"] == "failed":
        assert website["answer"]["outcome"] == "check failed"
        assert previous_site()
        print(f"Website request {website['id']} failed its candidate check; the previous site still answers outside.")  # noqa: T201
    else:
        assert website["stands"] == "done" and website["answer"]["outcome"] == "switched"
    odoo = ODOO.published_image()
    describe(ODOO.product, first_start_product())
    result = check_delivery(ODOO, odoo)
    container = serving_container(result, odoo)
    assert b"csrf_token" in ODOO.visit("/web/login")
    attachment = visit_attachment(ODOO.product, container, odoo, ATTACHMENT)
    assert attachment == ATTACHMENT_BYTES
    with pytest.raises(SystemExit, match="Access Denied"):
        SignedIn(ODOO.product, "testing")
    print(f"Outside Odoo login: HTTP 200. Odoo served {attachment!r}; factory login refused.")  # noqa: T201


def test_published_website_answers_outside(website_delivery: tuple[str, dict[str, Any]]) -> None:
    image, result = website_delivery
    serving_container(result, image)
    health = json.loads(SITE.visit("/api/health"))
    assert health["status"] == "ok" and health["revision"] == SITE.commit
    assert b"Welcome to nginx!" not in SITE.visit("/")
