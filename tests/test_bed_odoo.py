import base64
import hashlib
import http.client
import os
import shlex
import socket
import subprocess
import uuid
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from launchplane.data_set import SET_UP_COMPLETE, SET_UP_PATH, SET_UP_SCRIPT
from launchplane.host_images import PULL_SECONDS
from launchplane.odoo import FILES_PATH, SERVER, UPDATE_DEADLINE_SECONDS, USER
from launchplane.product import Product
from launchplane.proxy import INSTANCE_HEADER, PROXY_NAME, RETRY_AFTER_SECONDS
from tests import bed
from tests.bed import (
    ask,
    ask_and_wait,
    needs_test_bed,
    on_scratch,
    remove_product_copies,
    request_ended,
    retire,
    wait_for,
)
from tests.bed_odoo import (
    SignedIn,
    data_set_of,
    describe,
    pull_builds,
    retire_with_its_data,
    seed,
    serve_recorded_git_host,
    stop_recorded_git_host,
)
from tests.odoo_product import ATTACHMENT_SHA256, MODULES, first_start_product
from tests.recorded_git_host import LATER_RUN, RUN, build_of
from tests.watch import forward
from tests.website_builds import WEBSITE_A, WEBSITE_B, WEBSITE_PAGE

pytestmark = [needs_test_bed, pytest.mark.usefixtures("website_builds")]

PRODUCT, LANE = "test-bed-tk", "testing"
WEB_ADDRESS = f"{LANE}.{PRODUCT}.test"
OUTSIDE_ADDRESS = "1.1.1.1"
NO_BYTES = hashlib.sha256(b"").hexdigest()
# noinspection SqlResolve
JOBS_RUN = "select count(*) from ir_cron where lastcall is not null"
# noinspection SqlResolve
STORED_FILE = "select store_fname from ir_attachment where name = 'launchplane-check'"


def move_to(run: int) -> dict[str, Any]:
    return ask_and_wait(f"/lanes/{PRODUCT}/{LANE}/move", {"run": run})[1]


def clear_the_lane() -> None:
    retire_with_its_data(PRODUCT, LANE)
    remove_product_copies(PRODUCT)


def site_answer() -> str:
    return on_scratch(f"curl --insecure --silent --show-error --max-time 20 --header 'Host: {WEB_ADDRESS}' https://127.0.0.1/")


def in_the_lanes_database(statement: str) -> str:
    database = f"{PRODUCT}-{LANE}-database-{data_set_of(PRODUCT, LANE)}"
    return on_scratch(
        f'docker exec {database} psql --username=postgres --dbname=app --tuples-only --no-align --command="{statement}"'
    ).strip()


# One lane of TK from nothing to serving, with each answer kept: a lane's seed alone takes most of a minute.
@dataclass(frozen=True)
class Story:
    never_installed: dict[str, Any]
    base_alone: dict[str, Any]
    seeded: dict[str, Any]
    again: dict[str, Any]
    serving: str


@contextmanager
def prepare_story() -> Generator[Story]:
    try:
        pull_builds()
    except subprocess.CalledProcessError as error:
        pytest.skip(f"the scratch host does not have TK's builds and could not pull them: {error.stderr}")
    serve_recorded_git_host()
    try:
        describe(PRODUCT)
        clear_the_lane()
        try:
            never_installed = move_to(RUN)
            seed(PRODUCT, LANE, ["base"], attachment=False)
            base_alone = move_to(RUN)
            seed(PRODUCT, LANE)
            seeded = move_to(RUN)
            again = move_to(RUN)
            yield Story(never_installed, base_alone, seeded, again, seeded["container_receiving_visitors"] or "")
        finally:
            clear_the_lane()
    finally:
        stop_recorded_git_host()


@pytest.fixture(scope="module")
def story_setup() -> Iterator[Callable[[], Story]]:
    prepared = None
    attempted = False
    with ExitStack() as cleanup:

        def setup() -> Story:
            nonlocal attempted, prepared
            if prepared is None:
                if attempted:
                    pytest.skip("The shared Odoo story setup did not complete.")
                attempted = True
                prepared = cleanup.enter_context(prepare_story())
            return prepared

        yield setup


@pytest.fixture
def story(story_setup: Callable[[], Story]) -> Story:
    return story_setup()


def test_a_lane_odoo_was_never_installed_in_fails_its_check_with_odoos_words_and_keeps_the_data_set_it_made(story: Story) -> None:
    answer = story.never_installed
    assert (answer["outcome"], answer["container_receiving_visitors"]) == ("check failed", None)
    assert "Database app not initialized" in answer["error"]
    data_set = data_set_of(PRODUCT, LANE)
    made = ("network", "database volume", "files volume", "database server")
    assert answer["did"][:4] == [f"made the {part} of the data set {data_set}" for part in made]


def test_a_database_without_the_declared_modules_fails_the_check_of_the_kind_though_the_login_page_answers(story: Story) -> None:
    answer = story.base_alone
    assert (answer["outcome"], answer["container_receiving_visitors"]) == ("check failed", None)
    assert "answers the proxy, and the check of its kind, run in it, failed" in answer["error"]
    assert "does not have these modules installed" in answer["error"]
    assert "tk_website" in answer["error"]


def test_a_move_to_a_verified_build_serves_that_digest_as_the_kind_runs_it_on_the_lanes_own_files(story: Story) -> None:
    assert (story.seeded["outcome"], story.seeded["build"]) == ("switched", build_of(RUN))
    assert story.seeded["did"][-3:] == [f"make {story.serving}", f"start {story.serving}", f"wrote the route to {story.serving}"]
    form = "{{.Image}} {{.Config.User}} {{range .Mounts}}{{.Name}}:{{.Destination}}{{end}}"
    image, user, mounted = on_scratch(f"docker inspect --format '{form}' {story.serving}").split()
    on_host = on_scratch(f"docker image inspect --format '{{{{.Id}}}}' {build_of(RUN)}").strip()
    assert (image, user, mounted) == (on_host, USER, f"launchplane-data-{data_set_of(PRODUCT, LANE)}-files:{FILES_PATH}")
    assert "Coastal Towne Realty" in site_answer()


def test_a_second_move_to_the_same_build_changes_nothing(story: Story) -> None:
    assert (story.again["outcome"], story.again["did"], story.again["container_receiving_visitors"]) == (
        "unchanged",
        [],
        story.serving,
    )


@pytest.mark.usefixtures("story")
def test_the_lane_shows_good_with_no_finding_and_its_instance_is_read_as_its_build() -> None:
    running = ask("/running")[1]
    [lane] = [each for each in running["lanes"] if each["product"] == PRODUCT]
    [instance] = [each for each in running["instances"] if each["product"] == PRODUCT]
    assert (lane["condition"], lane["findings"], instance["other_image"]) == ("good", [], None)


def test_the_instance_has_no_way_out_and_runs_no_scheduled_job(story: Story) -> None:
    reached = on_scratch(
        f"docker exec {story.serving} bash -c 'timeout 5 bash -c \"echo > /dev/tcp/{OUTSIDE_ADDRESS}/443\" 2>&1; echo exit=$?'"
    )
    assert "exit=0" not in reached
    assert on_scratch(f"docker exec {story.serving} printenv ODOO_MAX_CRON_THREADS").strip() == "0"
    assert in_the_lanes_database(JOBS_RUN) == "0"


@pytest.mark.usefixtures("story")
def test_a_build_given_as_text_is_refused_for_the_odoo_product_and_nothing_is_kept() -> None:
    status, body = ask(f"/lanes/{PRODUCT}/{LANE}/move", {"build": build_of(LATER_RUN)})
    assert (status, 'names its build as {"run": <number>' in body["error"]) == (422, True)
    assert [each for each in ask("/requests")[1]["unfinished"] if each["product"] == PRODUCT] == []


def test_a_missing_attachment_file_fails_the_check_of_the_next_build_and_the_lane_keeps_serving_the_old_one(story: Story) -> None:
    stored = in_the_lanes_database(STORED_FILE)
    file, held = f"{FILES_PATH}/filestore/app/{stored}", f"{FILES_PATH}/held-by-the-test"
    on_scratch(f"docker exec {story.serving} mv {file} {held}")
    try:
        answer = move_to(LATER_RUN)
        assert "Coastal Towne Realty" in site_answer()
        [instance] = [each for each in ask("/running")[1]["instances"] if each["product"] == PRODUCT]
        assert (instance["container"], instance["build"]) == (story.serving, build_of(RUN))
    finally:
        on_scratch(f"docker exec {story.serving} mv {held} {file}")
    assert (answer["outcome"], answer["container_receiving_visitors"]) == ("check failed", story.serving)
    assert f"must be there once with the SHA-256 {ATTACHMENT_SHA256}" in answer["error"]
    assert f"it has: {NO_BYTES}" in answer["error"]
    with_the_file_back = move_to(LATER_RUN)
    assert with_the_file_back.get("outcome") == "switched", with_the_file_back.get("error", with_the_file_back)
    assert with_the_file_back["build"] == build_of(LATER_RUN)


@pytest.mark.usefixtures("story")
def test_a_refused_update_reopens_the_serving_build_with_its_previous_schema_fault() -> None:
    [original] = [each for each in ask("/running")[1]["instances"] if each["product"] == PRODUCT]
    old_data = original["data_set"]
    stored = in_the_lanes_database(STORED_FILE)
    database = f"{PRODUCT}-{LANE}-database-{old_data}"
    column = "crm_lead.probability"

    def rename_column(statement: str) -> None:
        command = shlex.join(
            [
                "docker",
                "exec",
                database,
                "psql",
                "-X",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "postgres",
                "-d",
                "app",
                "-c",
                statement,
            ]
        )
        on_scratch(command)

    rename_column("ALTER TABLE crm_lead RENAME COLUMN probability TO launchplane_held_probability")
    try:
        assert site_answer()
        next_run = RUN if original["build"] == build_of(LATER_RUN) else LATER_RUN
        with bed.launchplane_held():
            bed.hold("before.proxy.check_instance")
            status, requested = ask(f"/lanes/{PRODUCT}/{LANE}/move", {"run": next_run})
            assert status == 202, requested
            bed.wait_until_stopped_at("before.proxy.check_instance", seconds=180)
            [candidate] = [
                each
                for each in ask("/running")[1]["instances"]
                if each["product"] == PRODUCT and each["generation"] == requested["generation"]
            ]
            assert candidate["data_set"] != old_data
            candidate_db = f"{PRODUCT}-{LANE}-database-{candidate['data_set']}"
            repair = (
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM information_schema.columns "
                "WHERE table_name = 'crm_lead' AND column_name = 'probability') THEN "
                "ALTER TABLE crm_lead RENAME COLUMN launchplane_held_probability TO probability; END IF; END; $$;"
            )
            on_scratch(
                shlex.join(
                    [
                        "docker",
                        "exec",
                        candidate_db,
                        "psql",
                        "-X",
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-U",
                        "postgres",
                        "-d",
                        "app",
                        "-c",
                        repair,
                    ]
                )
            )
            on_scratch(shlex.join(["docker", "exec", candidate["container"], "rm", f"{FILES_PATH}/filestore/app/{stored}"]))
            bed.let_go()
            ended = request_ended(requested["id"], seconds=180)
        answer = ended["answer"]
        assert ended["release_verdict"] == "none" and answer["container_receiving_visitors"] == original["container"]
        assert answer["reopened_with_previous_problem"] and column in answer["error"]
        assert any("Read through Odoo from its file" in (event["error"] or "") for event in ended["events"])
        running = ask("/running")[1]
        [serving] = [each for each in running["instances"] if each["product"] == PRODUCT]
        [route] = [each for each in running["web_addresses"] if each["web_address"] == WEB_ADDRESS]
        assert (serving["build"], serving["data_set"]) == (original["build"], old_data)
        assert route["answers"] and route["sends_to_container"] == original["container"]
    finally:
        rename_column("ALTER TABLE crm_lead RENAME COLUMN launchplane_held_probability TO probability")


def probe_command(command: str, *arguments: str) -> str:
    container = os.environ["LAUNCHPLANE_CONTROL_CONTAINER"]
    script = 'cd "${LAUNCHPLANE_HOLDS:?}"; ' + command
    return bed.on_control(shlex.join(["docker", "exec", container, "sh", "-ec", script, "holds", *arguments]))


def hold(point: str) -> None:
    if not os.getenv("LAUNCHPLANE_FIRST_START_PROBE"):
        bed.hold(point)
        return
    name, _, only = point.partition("?only=")
    probe_command('printf %s "$2" > "$1"', name, only)


def let_go(point: str = "") -> None:
    if not os.getenv("LAUNCHPLANE_FIRST_START_PROBE"):
        bed.let_go(point)
        return
    if point:
        probe_command('rm -f -- "$1"', point)
    else:
        probe_command("rm -f -- first-start-* before.host.* after.host.* refuse.host.* fail.logins.*")


def wait_until_stopped_at(point: str) -> None:
    if not os.getenv("LAUNCHPLANE_FIRST_START_PROBE"):
        bed.wait_until_stopped_at(point)
        return
    wait_for(
        lambda: probe_command('test -f "$1" && ! flock -xn "$1" true && echo reached || true', point).strip() == "reached",
        seconds=90,
    )


def watch_description(modules: tuple[str, ...] | None = None) -> Product:
    supplied = os.getenv("LAUNCHPLANE_FIRST_START_DESCRIPTION")
    return Product.model_validate_json(supplied) if supplied else first_start_product(modules=modules)


def retire_first_start(product: str) -> None:
    status, answer = retire(product, LANE)
    assert status == 200, answer
    on_scratch(
        f"docker ps --quiet --filter label=launchplane.product={shlex.quote(product)} "
        "--filter label=launchplane.part=database | xargs -r docker stop"
    )


@pytest.fixture
def odoo(request: pytest.FixtureRequest) -> Iterator[str]:
    product = f"step78-{uuid.uuid4().hex[:16]}"
    modules: tuple[str, ...] | None = getattr(request, "param", None)
    if os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
        if not os.getenv("LAUNCHPLANE_FIRST_START_PROBE"):
            pytest.fail("Install and enable the first-start test probe on the assigned throwaway before running this watch.")
        recorded = not os.getenv("LAUNCHPLANE_FIRST_START_DESCRIPTION")
        if recorded:
            serve_recorded_git_host()
        try:
            describe(product, watch_description(modules))
            let_go()
            yield product
        finally:
            let_go()
            retire_first_start(product)
            if recorded:
                stop_recorded_git_host()
        return
    serve_recorded_git_host()
    try:
        describe(product, first_start_product(modules=modules))
        with bed.launchplane_held():
            yield product
    finally:
        retire_first_start(product)
        stop_recorded_git_host()


def visit_attachment(product: str, container: str, build: str, attachment: str) -> bytes:
    lookup = f"""attachment = env["ir.attachment"].search([("name", "=", {attachment!r})])
print(attachment.id, attachment._get_raw_access_token())
"""
    # Only the visitor gets the file authorization, over stdin and then in the HTTPS form body on loopback.
    visit = f"""import base64, sys
import requests
from lxml import html
record, authorization = sys.stdin.read().strip().splitlines()[-1].split()
with requests.Session() as visitor:
    visitor.trust_env = False
    visitor.verify = False
    visitor.headers["Host"] = "{LANE}.{product}.test"
    page = visitor.get("https://127.0.0.1/web/login", timeout=30)
    page.raise_for_status()
    [csrf] = html.fromstring(page.content).xpath("//form[.//input[@name='password']]//input[@name='csrf_token']/@value")
    form = {{"csrf_token": csrf, "access_token": authorization}}
    download = visitor.post(f"https://127.0.0.1/web/content/{{int(record)}}", data=form, allow_redirects=False, timeout=30)
    if download.status_code != 200:
        raise SystemExit(f"Odoo answered the attachment download with HTTP {{download.status_code}}.")
    print(base64.b64encode(download.content).decode())
"""
    reader = shlex.join(["docker", "run", "--rm", "-i", "--network", "host", "--entrypoint", "python3", build, "-c", visit])
    content = on_scratch(f"docker exec -i {container} {SERVER} shell --no-http --log-level=error | {reader}", given=lookup)
    return base64.b64decode(content.strip(), validate=True)


@contextmanager
def outside_product_door() -> Generator[str]:
    host = socket.gethostbyname(bed.SCRATCH_ADDRESS)
    name = f"lp-origin-proof-{uuid.uuid4().hex[:10]}"
    config = f"""
map $http_upgrade $origin_connection {{
    default upgrade;
    '' close;
}}
server {{
    listen 8080;
    location / {{
        proxy_pass https://{host};
        proxy_ssl_verify off;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $origin_connection;
    }}
}}
"""
    try:
        on_scratch(
            f'set -eu; file=$(mktemp); trap \'rm -f "$file"\' EXIT; cat > "$file"; '
            f"docker create --publish 127.0.0.1::8080 --name {name} {WEBSITE_A} >/dev/null; "
            f'docker cp "$file" {name}:/etc/nginx/conf.d/default.conf; docker start {name} >/dev/null',
            given=config,
        )
        published = on_scratch(f"docker port {name} 8080")
        port = int(published.partition(":")[2])
        with forward(bed.SCRATCH_SHELL[0], "127.0.0.1", port) as address:
            yield address
    finally:
        on_scratch(f"if docker inspect {name} >/dev/null 2>&1; then docker rm --force {name} >/dev/null; fi")


def visit_door(origin: str, host: str, path: str, *, upgrade: bool = False) -> tuple[int, http.client.HTTPMessage, bytes]:
    headers: dict[str, str] = {}
    if upgrade:
        headers |= {
            "Connection": "Upgrade",
            "Upgrade": "websocket",
            "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": base64.b64encode(uuid.uuid4().bytes).decode(),
            "Origin": f"https://{host}",
        }
    return bed.read_page(host, path, origin=origin, headers=headers)


def set_testing_address(product: str, host: str | None) -> None:
    address = f"https://{host}" if host else False
    bed.odoo_shell(
        f'env["launchplane.product"].search([("name", "=", {product!r})]).write({{"testing_address": {address!r}}})\nenv.cr.commit()'
    )


def prove_product_door(site: str, odoo: str, instance: str) -> None:
    assert "80/tcp" not in on_scratch(f"docker port {PROXY_NAME}")
    endpoint = "https://identity.example.test/authorize"
    setup = f"""
providers = env["auth.oauth.provider"]
name = env["res.users"]._authentik_provider_name()
provider = providers.search([("name", "=", name)], limit=1)
values = {{
    "name": name, "body": "Fixture sign-in", "client_id": "fixture-client", "enabled": True, "scope": "openid profile email",
    "auth_endpoint": {endpoint!r}, "validation_endpoint": "https://identity.example.test/userinfo",
}}
if provider:
    provider.write(values)
else:
    providers.create(values)
env.cr.commit()
"""
    on_scratch(f"docker exec -i {shlex.quote(instance)} {SERVER} shell --no-http --log-level=error", given=setup)
    with outside_product_door() as door:
        for product, path in ((site, "/"), (odoo, "/web/login")):
            internal_name = f"testing.{product}.test"
            host = f"{product}.example.com"
            status, headers, _page = visit_door(door, host, path)
            assert status == 200 and headers.get(INSTANCE_HEADER)
            assert visit_door(door, internal_name, path)[1][INSTANCE_HEADER] == headers[INSTANCE_HEADER]
            address = next(each for each in bed.read_running()["web_addresses"] if each["web_address"] == internal_name)
            assert address["public_host"] == host and address["answers"] is True
            if product == odoo:
                assert headers[INSTANCE_HEADER] == instance
                sign_in_status, sign_in_headers, _page = visit_door(door, host, "/authentik/login")
                sign_in = sign_in_headers["Location"]
                assert sign_in_status == 303 and sign_in.startswith(endpoint)
                assert parse_qs(urlsplit(sign_in).query)["redirect_uri"] == [f"https://{host}/auth_oauth/signin"]
                assert visit_door(door, host, "/websocket", upgrade=True)[0] == 101
            assert ask_and_wait(f"/lanes/{product}/testing/maintenance/begin", {})[0] == 200
            try:
                for stopped_path in (path, "/websocket") if product == odoo else (path,):
                    status, stopped, _body = visit_door(door, host, stopped_path, upgrade=stopped_path == "/websocket")
                    assert (status, stopped["Retry-After"], stopped["Cache-Control"]) == (503, str(RETRY_AFTER_SECONDS), "no-store")
            finally:
                assert ask_and_wait(f"/lanes/{product}/testing/maintenance/end", {})[0] == 200
            status, reopened, _body = visit_door(door, host, path)
            assert status == 200 and reopened[INSTANCE_HEADER] == headers[INSTANCE_HEADER]
        prove_website_changes(door, site)
        prove_production_rollback(door, site)


def production_website_move(site: str, build: str | None, *, rollback: bool = False) -> None:
    bed.odoo_shell(f"""
from contextlib import closing

from odoo.addons.launchplane.boundary import process_secrets
from odoo.addons.launchplane.hosts import lane_host
from launchplane.act import Lanes, ReleaseWriteCheck, Scope
from launchplane.instance import LaneBuild, new_generation
from launchplane.product import Product
from launchplane.proxy import TraefikProxy
from launchplane.public_check import lane_public_host
from launchplane.steps import Outcome

product = env["launchplane.product"].search([("name", "=", {site!r})], limit=1)
destination = lane_host(env, {site!r}, "testing")
host = destination.connect(process_secrets)
with closing(host.client):
    proxy = TraefikProxy(host, attached_address=destination.address)
    lanes = Lanes(host, proxy, lambda _: Product())
    build = {build!r}
    if build is None:
        lanes.retire({site!r}, "production")
        product.public_address = False
        env.cr.commit()
    else:
        description = Product()
        original = lanes.read(Scope(lane=({site!r}, "production"), storage=False)).lane({site!r}, "production").active
        product.public_address = "https://production." + {site!r} + ".example.com"
        target = LaneBuild(
            product={site!r}, lane="production", build=build, public_host=lane_public_host(product.public_address),
        )
        answer = lanes.move_with_backup(
            target, new_generation(), 1, backup=(product.id, lambda _: None),
            first_production=original is None, original=description if original else None, original_instance=original,
            requested_rollback={rollback!r}, writes=ReleaseWriteCheck(lambda _: None, lambda _: None),
        )
        assert answer.outcome is Outcome.SWITCHED, answer
        env.cr.commit()
""")


def prove_production_rollback(door: str, site: str) -> None:
    host = f"production.{site}.example.com"
    try:
        production_website_move(site, WEBSITE_A)
        original = visit_door(door, host, "/")
        production_website_move(site, WEBSITE_B)
        second = visit_door(door, host, "/")
        assert original[0] == second[0] == 200 and original[2] != second[2]
        production_website_move(site, WEBSITE_A, rollback=True)
        returned = visit_door(door, host, "/")
        assert returned[0] == 200 and returned[2] == original[2]
        assert returned[1][INSTANCE_HEADER] == visit_door(door, f"production.{site}.test", "/")[1][INSTANCE_HEADER]
    finally:
        production_website_move(site, None)
    assert visit_door(door, host, "/")[0] == 404


def prove_website_changes(door: str, site: str) -> None:
    move = f"/lanes/{site}/testing/move"
    host = f"{site}.example.com"
    first = visit_door(door, host, "/")[2]
    assert ask_and_wait(move, {"build": WEBSITE_B})[0] == 200
    second = visit_door(door, host, "/")
    assert second[0] == 200 and second[2] != first
    assert ask_and_wait(move, {"build": WEBSITE_A})[0] == 200
    assert visit_door(door, host, "/")[2] == first
    changed = f"new-{site}.example.com"
    set_testing_address(site, changed)
    assert ask_and_wait(move, {"build": WEBSITE_A})[0] == 200
    assert visit_door(door, changed, "/")[2] == first
    assert visit_door(door, host, "/")[0] == 404
    set_testing_address(site, None)
    assert ask_and_wait(move, {"build": WEBSITE_A})[0] == 200
    assert visit_door(door, changed, "/")[0] == 404
    assert visit_door(door, f"testing.{site}.test", "/")[2] == first


@pytest.mark.parametrize("odoo", [(*MODULES, "auth_oauth")], indirect=True)
def test_first_start_from_descriptions(odoo: str, request: pytest.FixtureRequest) -> None:
    site, failing = f"{odoo}-website", f"{odoo}-refused"
    describe(site, Product())
    request.addfinalizer(lambda: retire_first_start(site))
    describe(failing, watch_description())
    request.addfinalizer(lambda: retire_first_start(failing))
    for product in (site, odoo):
        set_testing_address(product, f"{product}.example.com")
        request.addfinalizer(lambda name=product: set_testing_address(name, None))
    print(f"New watch: website at testing.{site}.test and Odoo at testing.{odoo}.test/web/login", flush=True)  # noqa: T201
    assert ask_and_wait(f"/lanes/{site}/testing/move", {"build": WEBSITE_A})[0] == 200
    status, _headers, page = bed.read_page(f"testing.{site}.test")
    assert status == 200 and page.decode().strip() == WEBSITE_PAGE
    before = [copy for copy in bed.read_running()["instances"] if copy["product"] == site and copy["lane"] == LANE]
    assert len(before) == 1
    status, admitted = ask(f"/lanes/{site}/{LANE}/move", {"build": WEBSITE_A})
    assert status == 202, admitted
    repeated = request_ended(admitted["id"])
    assert (repeated["stands"], repeated["answer"]["outcome"]) == ("done", "unchanged"), repeated
    assert [copy for copy in bed.read_running()["instances"] if copy["product"] == site and copy["lane"] == LANE] == before
    print("Website serves its build-specific page.", flush=True)  # noqa: T201
    move = f"/lanes/{odoo}/testing/move"
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    status, admitted = ask(move, {"run": RUN}, headers=headers)
    assert status == 202, admitted
    finished = request_ended(admitted["id"], seconds=int(PULL_SECONDS) + UPDATE_DEADLINE_SECONDS, with_answer=True)
    assert finished["stands"] == "done", finished["error"]
    moved = finished["answer"]
    assert moved["outcome"] == "switched", moved
    container = moved["container_receiving_visitors"]
    command = shlex.join(["docker", "inspect", "--format", '{{join .Config.Cmd " "}}', container])
    assert any(int(word.split("=")[1]) > 0 for word in on_scratch(command).split() if word.startswith("--workers="))
    assert bed.read_page(f"testing.{odoo}.test", "/websocket/health")[0] == 200
    kind = watch_description().odoo
    assert kind and kind.first_start
    downloaded = visit_attachment(odoo, container, admitted["build"], kind.attachment)
    assert downloaded == kind.first_start.attachment
    prove_product_door(site, odoo, container)
    with pytest.raises(SystemExit, match="Access Denied"):
        SignedIn(odoo, LANE)
    print(  # noqa: T201
        f"Odoo served all {len(downloaded)} bytes of {kind.attachment} through testing.{odoo}.test. Factory login refused.",
        flush=True,
    )
    status, replay = ask(move, {"run": RUN}, headers=headers)
    assert status == 202 and replay["id"] == admitted["id"], replay
    status, fresh = ask(move, {"run": RUN})
    assert status == 202, fresh
    finished_again = request_ended(fresh["id"], seconds=240)
    assert finished_again["stands"] == "done", finished_again
    again = finished_again["answer"]
    assert (again["outcome"], again["data_set"], again["container_receiving_visitors"], again["did"]) == (
        "unchanged",
        moved["data_set"],
        container,
        [],
    )
    print(f"Both repeat asks kept {container} on {moved['data_set']}.", flush=True)  # noqa: T201
    hold(f"first-start-refuse?only={failing}")
    status, refused = ask_and_wait(f"/lanes/{failing}/testing/move", {"run": RUN}, UPDATE_DEADLINE_SECONDS)
    assert status == 503 and "The bed refused the final transaction." in refused["error"], refused
    status, _headers, _page = bed.read_page(f"testing.{failing}.test")
    assert status == 404
    assert all(part["product"] != failing for part in ask("/running")[1]["instances"])
    [preserved] = first_start_pairs(failing)
    assert preserved["set_aside"] and preserved["files"] and preserved["volumes"]
    print("Forced initializer refusal left its data set aside and its address returned 404.", flush=True)  # noqa: T201


def first_start_pairs(odoo: str) -> list[dict[str, Any]]:
    return [pair for pair in bed.read_running()["data_sets"] if pair["product"] == odoo]


def query_pair(odoo: str, pair: str, sql: str) -> str:
    database = f"{odoo}-{LANE}-database-{pair}"
    return on_scratch(f"docker exec {database} psql -XAt -v ON_ERROR_STOP=1 -U postgres -d app -c {shlex.quote(sql)}").strip()


@pytest.mark.parametrize(
    ("when", "interruption"),
    [("before", "launchplane"), ("before", "initializer"), ("after", "launchplane"), ("before", "cancel"), ("after", "cancel")],
)
def test_first_start_recovers_from_the_committed_row(odoo: str, when: str, interruption: str) -> None:
    hold(f"first-start-{when}")
    status, requested = ask(f"/lanes/{odoo}/testing/move", {"run": RUN})
    assert status == 202
    select_writer = f"docker ps -q --filter label=launchplane.product={odoo} --filter label=launchplane.part=initializer"

    def at_commit() -> bool:
        return (
            on_scratch(
                f'writer=$({select_writer}); [ -n "$writer" ] && '
                'docker exec "$writer" test -e /tmp/held-at-commit && echo held || true'
            ).strip()
            == "held"
        )

    wait_for(at_commit, 160)
    [old] = first_start_pairs(odoo)
    pair = old["data_set"]
    completion = "select value from ir_config_parameter where key = 'launchplane.first_start'"
    assert query_pair(odoo, pair, completion) == (pair if when == "after" else "")
    modules = query_pair(odoo, pair, "select count(*) from ir_module_module where state = 'installed'")
    assert int(modules) > 0
    if interruption == "launchplane":
        if os.getenv("LAUNCHPLANE_CONTROL_CONTAINER"):
            bed.crash_odoo_service("worker")
        else:
            bed.kill_held_launchplane()
    elif interruption == "initializer":
        [writer] = on_scratch(select_writer).split()
        on_scratch(f"docker kill {shlex.quote(writer)}")
    else:
        assert ask(f"/requests/{requested['id']}/cancel", {})[0] == 202
    ended = request_ended(requested["id"], seconds=UPDATE_DEADLINE_SECONDS)
    if interruption == "cancel":
        assert ended["stands"] == "cancelled"
        [left] = first_start_pairs(odoo)
        assert left["data_set"] == pair and bool(left["set_aside"]) == (when == "before")
        assert not any(each["product"] == odoo for each in ask("/running")[1]["instances"])
        assert (
            query_pair(
                odoo, pair, "select count(*) from pg_roles where rolcanlogin and pg_has_role(oid, 'app', 'member') and not rolsuper"
            )
            == "0"
        )
        status, moved = ask_and_wait(f"/lanes/{odoo}/testing/move", {"run": RUN}, 240)
        assert status == 200, moved
    else:
        assert ended["stands"] == "done", ended["error"]
        moved = ended["answer"]
    pairs = first_start_pairs(odoo)
    [active] = [each for each in pairs if each["data_set"] == moved["data_set"]]
    assert not active["set_aside"]
    assert query_pair(odoo, active["data_set"], completion) == active["data_set"]
    if when == "before":
        [kept] = [each for each in pairs if each["set_aside"]]
        assert kept["data_set"] == pair != active["data_set"]
        assert (kept["volumes"], kept["files"]) == (old["volumes"], old["files"])
        assert query_pair(odoo, pair, "select count(*) from ir_module_module where state = 'installed'") == modules
    else:
        assert [active["data_set"]] == [each["data_set"] for each in pairs] == [pair]
    point = "fail.logins.read_logins"
    if when == "before":
        [old_server] = old["databases"]
        hold(f"{point}?only={old_server['container']}")
    try:
        running = ask("/running")[1]
        if when == "before":
            [old_pair] = [each for each in running["data_sets"] if each["data_set"] == pair]
            assert "why" in old_pair["databases"][0]["unheld_logins"]
        [lane] = [each for each in running["lanes"] if (each["product"], each["lane"]) == (odoo, "testing")]
        assert lane["condition"] == "good"
    finally:
        let_go(point)
    print(f"{interruption} {when} commit. Started on {pair}, serving from {active['data_set']}.", flush=True)  # noqa: T201


@pytest.mark.parametrize("planted", ["row-and-file", "files-only", "another-database", "empty-schema"])
def test_first_start_preserves_existing_contents(odoo: str, planted: str) -> None:
    point = "before.host.initialize"
    hold(point)
    status, request = ask(f"/lanes/{odoo}/testing/move", {"run": RUN})
    assert status == 202
    wait_until_stopped_at(point)
    [found] = first_start_pairs(odoo)
    pair = found["data_set"]
    [volume] = found["files"]
    mount = f"docker run --rm --network none -v {volume}:/files --entrypoint sh postgres:18-alpine -c "
    if planted in ("row-and-file", "files-only"):
        on_scratch(mount + "'echo kept > /files/planted'")
    if planted == "another-database":
        query_pair(odoo, pair, "create database imported")
    if planted == "empty-schema":
        query_pair(odoo, pair, "create schema imported")
    if planted == "row-and-file":
        query_pair(odoo, pair, "create schema planted; create table planted.note as select 'kept'::text as value")
    let_go(point)
    ended = request_ended(request["id"])
    assert ended["stands"] == "failed" and "set aside" in ended["error"]
    [kept] = first_start_pairs(odoo)
    assert kept["set_aside"] and kept["data_set"] == pair
    if planted in ("row-and-file", "files-only"):
        assert on_scratch(mount + "'cat /files/planted'").strip() == "kept"
    if planted == "another-database":
        assert query_pair(odoo, pair, "select datname from pg_database where datname = 'imported'") == "imported"
    if planted == "empty-schema":
        assert query_pair(odoo, pair, "select nspname from pg_namespace where nspname = 'imported'") == "imported"
    if planted == "row-and-file":
        assert query_pair(odoo, pair, "select value from planted.note") == "kept"
    assert query_pair(odoo, pair, "select to_regclass('ir_module_module') is null") == "t"


def test_first_start_cancel_before_postgres_shows_the_set_aside_pair(odoo: str) -> None:
    point = "before.host.create_data_set_volume"
    hold(point)
    status, asked = ask(f"/lanes/{odoo}/testing/move", {"run": RUN})
    assert status == 202
    wait_until_stopped_at(point)
    [partial] = first_start_pairs(odoo)
    assert not partial["databases"] and not partial["set_aside"]
    assert ask(f"/requests/{asked['id']}/cancel", {})[0] == 202
    let_go(point)
    assert request_ended(asked["id"])["stands"] == "cancelled"
    [pair] = first_start_pairs(odoo)
    assert not pair["databases"] and pair["set_aside"]


@pytest.mark.parametrize("checkpoint", ["postgres", "rules"])
def test_first_start_replaces_a_cluster_restarted_during_postgres_setup(odoo: str, checkpoint: str) -> None:
    hold(f"first-start-{checkpoint}")
    status, asked = ask(f"/lanes/{odoo}/testing/move", {"run": RUN})
    assert status == 202
    select_database = f"docker ps -q --filter label=launchplane.product={odoo} --filter label=launchplane.part=database"

    def setup_paused() -> bool:
        probe = 'test -s "$PGDATA/PG_VERSION" && test -e /tmp/held-setup'
        return (
            on_scratch(
                f'db=$({select_database}); [ -n "$db" ] && docker exec "$db" sh -c {shlex.quote(probe)} && echo held || true'
            ).strip()
            == "held"
        )

    wait_for(setup_paused, 60)
    [original] = first_start_pairs(odoo)
    [server] = original["databases"]
    check_app = "select datname from pg_database where datname = 'app'"
    read_app = f"docker exec {server['container']} psql -XAt -U postgres -d postgres -c {shlex.quote(check_app)}"
    assert on_scratch(read_app).strip() == ("app" if checkpoint == "rules" else "")
    on_scratch(f"docker restart {shlex.quote(server['container'])}")
    ended = request_ended(asked["id"], seconds=UPDATE_DEADLINE_SECONDS, with_answer=True)
    assert ended["stands"] == "done", ended["error"]
    [kept] = [pair for pair in first_start_pairs(odoo) if pair["set_aside"]]
    assert kept["data_set"] == original["data_set"] != ended["answer"]["data_set"]
    assert kept["volumes"] == original["volumes"] and kept["files"] == original["files"]
    assert on_scratch(read_app).strip() == ("app" if checkpoint == "rules" else "")


@pytest.fixture(scope="module")
def initdb_checkpoint_library() -> Iterator[str]:
    folder = shlex.quote(on_scratch("mktemp -d").strip())
    source = Path(__file__).with_name("initdb_checkpoint.c").read_text()
    try:
        on_scratch(
            f"""set -eu
cd {folder}
cat > checkpoint.c
docker build --quiet --output type=local,dest=. -f - . <<'DOCKERFILE'
FROM postgres:18-alpine AS compiler
RUN apk add --no-cache gcc musl-dev
COPY checkpoint.c /checkpoint.c
RUN cc -Wall -Wextra -Werror -fPIC -shared -o /checkpoint.so /checkpoint.c -ldl
FROM scratch
COPY --from=compiler /checkpoint.so /
DOCKERFILE""",
            given=source,
        )
        yield f"{folder}/checkpoint.so"
    finally:
        on_scratch(f"rm -rf {folder}")


def hold_initdb(database: str, checkpoint: str, library: str) -> None:
    before = "PG_VERSION" if checkpoint == "before-version" else "postgresql.conf"
    wrapper = f"""#!/bin/sh
echo $$ > /tmp/held-initdb
export LD_PRELOAD=/tmp/initdb-checkpoint.so INITDB_CHECKPOINT={before}
exec /usr/local/bin/initdb-real "$@"
"""
    on_scratch(
        f"""set -eu
folder=$(mktemp -d)
trap 'rm -rf "$folder"' EXIT
docker cp {database}:/usr/local/bin/initdb "$folder/initdb-real"
docker cp "$folder/initdb-real" {database}:/usr/local/bin/initdb-real
docker cp {library} {database}:/tmp/initdb-checkpoint.so
printf %s {shlex.quote(wrapper)} > "$folder/initdb"
chmod 755 "$folder/initdb"
docker cp "$folder/initdb" {database}:/usr/local/bin/initdb"""
    )


def kill_during_initdb(database: str, checkpoint: str) -> None:
    stopped = """\
p=$(cat /tmp/held-initdb)
grep -q '^State:[[:space:]]*T' "/proc/$p/status"
"""
    version = "test ! -e" if checkpoint == "before-version" else "test -s"
    probe = f"""test -d "$PGDATA/global"
{version} "$PGDATA/PG_VERSION"
! pg_isready -q -U postgres
"""
    try:
        wait_for(
            lambda: (
                on_scratch(f"docker exec {database} sh -ec {shlex.quote(stopped)} 2>/dev/null && echo held || true").strip()
                == "held"
            ),
            60,
        )
        if checkpoint == "legacy":
            old = f"printf %s {shlex.quote(SET_UP_SCRIPT)} > {SET_UP_PATH}"
            on_scratch(f"docker exec {database} sh -ec {shlex.quote(old)}")
        on_scratch(f"docker exec {database} sh -ec {shlex.quote(probe)}")
    finally:
        on_scratch(f"docker kill {database}")


@pytest.mark.parametrize("odoo", [("base",)], indirect=True)
@pytest.mark.parametrize("checkpoint", ["before-version", "after-version", "legacy"])
def test_first_start_killed_during_initdb_opens_on_a_fresh_pair(odoo: str, checkpoint: str, initdb_checkpoint_library: str) -> None:
    point = "before.host.start_set_up"
    hold(point)
    try:
        status, asked = ask(f"/lanes/{odoo}/testing/move", {"run": RUN})
        assert status == 202, asked
        wait_until_stopped_at(point)
        [original] = first_start_pairs(odoo)
        [server] = original["databases"]
        database = server["container"]
        hold_initdb(database, checkpoint, initdb_checkpoint_library)
    finally:
        let_go(point)
    kill_during_initdb(database, checkpoint)
    ended = request_ended(asked["id"], seconds=UPDATE_DEADLINE_SECONDS, with_answer=True)
    assert ended["stands"] == "done", ended
    pairs = first_start_pairs(odoo)
    [kept] = [pair for pair in pairs if pair["set_aside"]]
    [active] = [pair for pair in pairs if not pair["set_aside"]]
    assert ended["answer"]["data_set"] == active["data_set"] != kept["data_set"]
    [server] = kept["databases"]
    assert server["container"] == database and server["state"] == "stopped"
    assert kept["volumes"] == original["volumes"] and kept["files"] == original["files"]
    assert on_scratch(f"docker volume inspect {shlex.join(kept['volumes'] + kept['files'])} >/dev/null; echo kept").strip() == "kept"
    inventory = bed.read_running()
    [lane] = [each for each in inventory["lanes"] if each["product"] == odoo]
    assert lane["condition"] == "good"
    [address] = [each for each in inventory["web_addresses"] if each["product"] == odoo]
    assert address["answers"] and address["sends_to_container"] == ended["answer"]["container_receiving_visitors"]


@pytest.mark.parametrize("odoo", [("base",)], indirect=True)
def test_first_start_served_pair_without_witness_is_not_replaced(odoo: str) -> None:
    move = f"/lanes/{odoo}/{LANE}/move"
    point = "refuse.host.create_data_set_volume"
    hold(point)
    try:
        assert ask_and_wait(move, {"run": RUN})[0] == 503
        [partial] = first_start_pairs(odoo)
    finally:
        let_go(point)
    status, served = ask_and_wait(move, {"run": RUN}, UPDATE_DEADLINE_SECONDS)
    assert status == 200 and served["outcome"] == "switched", served
    [original] = first_start_pairs(odoo)
    assert original["data_set"] == partial["data_set"]
    [server] = original["databases"]
    database = server["container"]
    hide = f'mv "$PGDATA/{SET_UP_COMPLETE}" "$PGDATA/held-witness"; mv "$PGDATA/postgresql.conf" "$PGDATA/held-config"'
    restore = f'mv "$PGDATA/held-witness" "$PGDATA/{SET_UP_COMPLETE}"; mv "$PGDATA/held-config" "$PGDATA/postgresql.conf"'
    on_scratch(f"docker exec {database} sh -ec {shlex.quote(hide)}")
    try:
        assert retire(odoo, LANE)[0] == 200
        on_scratch(f"docker stop {database}; docker start {database}")
        wait_for(lambda: on_scratch(f"docker inspect --format '{{{{.State.Status}}}}' {database}").strip() == "restarting", 60)
        status, refused = ask_and_wait(move, {"run": RUN})
        assert status == 503 and "initialized or served before" in refused["error"], refused
        [kept] = first_start_pairs(odoo)
        assert kept["data_set"] == original["data_set"] and not kept["set_aside"]
        assert kept["volumes"] == original["volumes"] and kept["files"] == original["files"]
    finally:
        on_scratch(
            f"docker stop {database}; docker run --rm --network none --volumes-from {database} --entrypoint sh postgres:18-alpine "
            f"-ec {shlex.quote(restore)}; docker start {database}"
        )
