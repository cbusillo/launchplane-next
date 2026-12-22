import json
import os
import shlex
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager
from time import monotonic
from typing import Any
from uuid import uuid4

import pytest
import requests

from tests.bed import LAUNCHPLANE_URL, TEST_WEBSITE, ask, move_lane, odoo_shell, on_scratch, wait_for
from tests.website_builds import WEBSITE_A, WEBSITE_B

CLIENT_INVENTORY_LIMIT_SECONDS = 20


@pytest.fixture(scope="module", autouse=True)
def require_people_watch() -> None:
    if os.getenv("LAUNCHPLANE_PEOPLE_PROOF") != "1" or not LAUNCHPLANE_URL or not os.getenv("LAUNCHPLANE_TEST_BEARER"):
        pytest.fail("The people watch requires its opt-in, bed URL and scoped bearer. Run the watch in the README.")


BROWSER_NAVIGATION = {
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
}


@contextmanager
def sample_people() -> Generator[dict[str, Any]]:
    prefix = f"people-{uuid4().hex[:8]}"
    setup = "from odoo.addons.launchplane.tests.people import prepare, remove"
    with ExitStack() as cleanup:
        cleanup.callback(odoo_shell, f"{setup}\nremove(env, {prefix!r})")
        accounts = json.loads(
            odoo_shell(f"{setup}\nimport json\nprint(json.dumps(prepare(env, {prefix!r}, held=({TEST_WEBSITE!r},))))")
        )
        ids = [accounts[role]["request"] for role in ("first", "second")]
        generations = json.loads(
            odoo_shell(f'import json\nprint(json.dumps(env["launchplane.request"].browse({ids!r}).mapped("generation")))')
        )
        for role, generation in zip(("first", "second"), generations, strict=True):
            accounts[role]["generation"] = generation
        accounts["unregistered"] = f"{prefix}-unregistered"
        for role in ("first", "second", "unregistered"):
            name = accounts[role] if role == "unregistered" else accounts[role]["login"]
            stamp = "" if role == "unregistered" else f"--label launchplane.generation={accounts[role]['generation']}"
            network = on_scratch(
                f"docker network create --internal --label launchplane.product={name} --label launchplane.lane=testing "
                f"--label launchplane.data-set={name} {stamp} {name}"
            ).strip()
            cleanup.callback(on_scratch, f"docker network rm {shlex.quote(network)}")
            container = on_scratch(
                f"docker run -d --name {name} --network {name} --label launchplane.product={name} --label launchplane.lane=testing "
                f"--label launchplane.build={name} {stamp} busybox:1.37 sleep infinity"
            ).strip()
            cleanup.callback(on_scratch, f"docker rm -f {shlex.quote(container)}")
        yield accounts


@pytest.fixture(scope="module")
def people() -> Iterator[dict[str, Any]]:
    with sample_people() as accounts:
        yield accounts


def signed_in(account: dict[str, Any]) -> requests.Session:
    client = requests.Session()
    client.headers.update(BROWSER_NAVIGATION)
    credentials = {"db": "launchplane_odoo", "login": account["login"], "password": account["password"]}
    result = client.post(f"{LAUNCHPLANE_URL}/web/session/authenticate", json={"jsonrpc": "2.0", "params": credentials}, timeout=15)
    assert result.json()["result"]["uid"] == account["user"]
    return client


def rpc(client: requests.Session, model: str, method: str, args: list[Any], **kwargs: object) -> dict[str, Any]:
    params: dict[str, Any] = {"model": model, "method": method, "args": args, "kwargs": kwargs}
    result = client.post(f"{LAUNCHPLANE_URL}/web/dataset/call_kw", json={"jsonrpc": "2.0", "params": params}, timeout=60)
    result.raise_for_status()
    return result.json()


@pytest.mark.parametrize("operator_role", ["staff", "staff_client"])
def test_staff_set_testing_holds_and_people_with_testing_access_can_clear_them(people: dict[str, Any], operator_role: str) -> None:
    owner = people["first"]
    staff = people[operator_role]
    url = f"{LAUNCHPLANE_URL}/lanes/{owner['login']}/testing/hold"
    domain = [["product", "=", owner["login"]], ["lane", "=", "testing"]]
    registration = [["product_id", "=", owner["product"]], ["name", "=", "testing"]]
    with signed_in(staff) as operator, signed_in(owner) as client:
        try:
            saved = operator.post(url, json={"keep": True}, timeout=15)
            assert saved.status_code == 200, saved.text
            assert client.post(url, json={"keep": True}, timeout=15).status_code == 403
            agent = {"Authorization": f"Bearer {people['agent']['key']}"}
            assert requests.post(url, json={"keep": True}, headers=agent, timeout=15).status_code == 403
            with signed_in(people["second"]) as other:
                assert other.post(url, json={"keep": False}, timeout=15).status_code == 404
            [lane] = rpc(client, "launchplane.lane", "search_read", [domain, ["staff_testing"]])["result"]
            assert lane["staff_testing"] == "Staff testing"
            [hold] = rpc(operator, "launchplane.lane.registration", "search_read", [registration, ["hold_by_id", "write_uid"]])[
                "result"
            ]
            assert hold["hold_by_id"][0] == hold["write_uid"][0] == staff["user"]
            assert rpc(operator, "launchplane.lane.registration", "write", [[hold["id"]], {"settings": {}}]).get("error")
            assert client.post(url, json={"keep": False}, timeout=15).json() == {"hold_since": None}
            assert operator.post(url, json={"keep": True}, timeout=15).status_code == 200
            assert requests.post(url, json={"keep": False}, headers=agent, timeout=15).json() == {"hold_since": None}
        finally:
            cleared = operator.post(url, json={"keep": False}, timeout=15)
            assert cleared.status_code == 200, cleared.text


def test_direct_production_reopen_cannot_skip_gated_recovery(people: dict[str, Any]) -> None:
    product = people["first"]["login"]
    status, _reply = ask(f"/lanes/{product}/production/maintenance/end", {})
    assert status == 403
    count = odoo_shell(
        f'print(env["launchplane.request"].search_count([("product", "=", {product!r}), '
        '("lane", "=", "production"), ("work", "=", "ending maintenance")]))'
    )
    assert count.strip() == "0"


@pytest.mark.parametrize(("viewer", "peer"), [("first", "second"), ("second", "first")])
def test_client_status_requests_and_rpc_follow_the_product(people: dict[str, Any], viewer: str, peer: str) -> None:
    own, other = people[viewer], people[peer]
    with signed_in(own) as client:
        for path in ("/running", "/requests"):
            response = client.get(f"{LAUNCHPLANE_URL}{path}", timeout=90)
            response.raise_for_status()
            assert own["login"] in response.text
            assert other["login"] not in response.text
            assert people["unregistered"] not in response.text

        for model in ("product", "request", "attempt", "event"):
            for target, allowed in ((own, True), (other, False)):
                ids = [target[model]]
                assert rpc(client, f"launchplane.{model}", "search", [[["id", "in", ids]]])["result"] == (ids if allowed else [])
                reply = rpc(client, f"launchplane.{model}", "read", [ids, ["id"]])
                if allowed:
                    assert reply["result"] == [{"id": ids[0]}]
                else:
                    assert reply["error"]["data"]["name"] == "odoo.exceptions.AccessError"

        with signed_in(people["staff"]) as staff:
            for model in ("lane", "instance", "data.set"):
                rows = rpc(client, f"launchplane.{model}", "search_read", [[], ["product", "lane"]])["result"]
                assert [(row["product"], row["lane"]) for row in rows] == [(own["login"], "testing")]
                [other_id] = rpc(staff, f"launchplane.{model}", "search", [[["product", "=", other["login"]]]])["result"]
                denied = rpc(client, f"launchplane.{model}", "read", [[other_id], ["product"]])
                assert not denied.get("result") and other["login"] not in json.dumps(denied)
        assert client.get(f"{LAUNCHPLANE_URL}/requests/{own['request']}", timeout=10).status_code == 200
        assert client.get(f"{LAUNCHPLANE_URL}/requests/{other['request']}", timeout=10).status_code == 404
        for action in ("action_issues", "action_file_issue"):
            denied = rpc(client, "launchplane.request", action, [[other["request"]]])
            assert denied["error"]["data"]["name"] == "odoo.exceptions.AccessError"


@pytest.mark.parametrize(("viewer", "peer"), [("first", "second"), ("second", "first")])
def test_client_cannot_list_or_open_the_other_clients_contact_or_user(people: dict[str, Any], viewer: str, peer: str) -> None:
    own, other = people[viewer], people[peer]
    with signed_in(own) as client:
        for model, field in (("res.partner", "partner"), ("res.users", "user")):
            listed = set(rpc(client, model, "search", [[]])["result"])
            assert {own[field], people["staff"][field]} <= listed
            assert listed.isdisjoint({other[field], people["visitor"][field]})
            denied = rpc(client, model, "read", [[other[field]], ["name"]])
            assert denied["error"]["data"]["name"] in ("odoo.exceptions.AccessError", "odoo.exceptions.MissingError")
            assert other["login"] not in json.dumps(denied)


def test_staff_status_follows_a_manual_stop_and_restart(people: dict[str, Any]) -> None:
    name = people["first"]["login"]
    with signed_in(people["staff"]) as client:

        def state() -> str:
            rows = rpc(client, "launchplane.instance", "search_read", [[["product", "=", name]], ["state"]])["result"]
            return rows[0]["state"]

        assert state() == "running"
        on_scratch(f"docker stop --time 1 {name}")
        try:
            assert state() == "stopped"
        finally:
            on_scratch(f"docker start {name}")
        assert state() == "running"
        for directory, field in (("res.users", "user"), ("res.partner", "partner")):
            clients = {people[role][field] for role in ("first", "second")}
            assert set(rpc(client, directory, "search", [[["id", "in", sorted(clients)]]])["result"]) == clients
        for path in ("/running", "/requests"):
            response = client.get(f"{LAUNCHPLANE_URL}{path}", timeout=90)
            response.raise_for_status()
            assert all(people[role]["login"] in response.text for role in ("first", "second"))
            if path == "/running":
                assert people["unregistered"] in response.text


def test_reassigning_a_product_changes_access_in_existing_sessions(people: dict[str, Any]) -> None:
    first, second = people["first"], people["second"]

    def assign(partner: int) -> None:
        odoo_shell(f'env["launchplane.product"].browse({first["product"]:d}).write({{"client_id": {partner:d}}})\nenv.cr.commit()')

    ticket = int(
        odoo_shell(
            f'p = env["launchplane.product"].browse({first["product"]:d})\n'
            't = env["helpdesk.ticket"].create({"name": p.name, "description": "Reassignment watch", '
            '"team_id": p.team_id.id, "partner_id": p.client_id.id})\n'
            "print(t.id)\nenv.cr.commit()"
        )
    )
    with signed_in(first) as old, signed_in(second) as new:
        path = f"{LAUNCHPLANE_URL}/requests/{first['request']}"
        assert old.get(path, timeout=15).status_code == 200
        assert new.get(path, timeout=15).status_code == 404
        assert rpc(old, "helpdesk.ticket", "search", [[["id", "=", ticket]]])["result"] == [ticket]
        assert rpc(new, "helpdesk.ticket", "search", [[["id", "=", ticket]]])["result"] == []
        try:
            assign(second["partner"])
            assert old.get(path, timeout=15).status_code == 404
            assert new.get(path, timeout=15).status_code == 200
            for session, visible in ((old, False), (new, True)):
                assert rpc(session, "helpdesk.ticket", "search", [[["id", "=", ticket]]])["result"] == ([ticket] if visible else [])
                read = session.get(f"{LAUNCHPLANE_URL}/running", timeout=90)
                read.raise_for_status()
                assert (first["login"] in read.text) == visible
            odoo_shell(
                f'p = env["launchplane.product"].browse({first["product"]:d})\n'
                f'p.team_id.write({{"portal_partner_id": {first["partner"]:d}}})\nenv.cr.commit()'
            )
            for session, visible in ((old, True), (new, False)):
                assert session.get(path, timeout=15).status_code == (200 if visible else 404)
                assert rpc(session, "helpdesk.ticket", "search", [[["id", "=", ticket]]])["result"] == ([ticket] if visible else [])
        finally:
            assign(first["partner"])
            odoo_shell(f'env["helpdesk.ticket"].browse({ticket:d}).unlink()\nenv.cr.commit()')


def test_a_signed_in_user_without_product_access_cannot_read_either_collection(people: dict[str, Any]) -> None:
    with signed_in(people["visitor"]) as client:
        for path in ("/running", "/requests"):
            response = client.get(f"{LAUNCHPLANE_URL}{path}", timeout=15)
            assert response.status_code == 403 and set(response.json()) == {"error"}
            for headers in ({}, {"Authorization": f"Bearer {people['agent']['other_scope']}"}):
                refused = requests.get(f"{LAUNCHPLANE_URL}{path}", headers=headers, timeout=15, allow_redirects=False)
                assert refused.status_code == 401
                assert all(people[role]["login"] not in refused.text for role in ("first", "second"))


def test_anonymous_rpc_cannot_list_operational_records_or_directories(people: dict[str, Any]) -> None:
    with requests.Session() as anonymous:
        for model in ("launchplane.product", "launchplane.lane", "launchplane.request", "res.partner", "res.users"):
            reply = rpc(anonymous, model, "search", [[]])
            assert "error" in reply and not reply.get("result")
            assert all(people[role]["login"] not in json.dumps(reply) for role in ("first", "second"))


def test_the_machine_moves_a_website_but_cannot_start_production(people: dict[str, Any]) -> None:
    agent = people["agent"]
    product, lane = TEST_WEBSITE, "website"
    with requests.Session() as client:
        client.headers["Authorization"] = f"Bearer {agent['key']}"
        response = client.get(f"{LAUNCHPLANE_URL}/running", timeout=90)
        response.raise_for_status()
        [original] = [part["build"] for part in response.json()["instances"] if (part["product"], part["lane"]) == (product, lane)]
        other = next(build for build in (WEBSITE_A, WEBSITE_B) if build != original)

        def move(build: str) -> None:
            admitted = client.post(f"{LAUNCHPLANE_URL}/lanes/{product}/{lane}/move", json={"build": build}, timeout=15)
            assert admitted.status_code == 202
            request = admitted.json()
            assert request["asked_by"] == "Seat"
            author = json.loads(
                odoo_shell(f"""import json
admin = env(user=env.ref("base.user_admin"), su=False)
row = admin["launchplane.request"].browse({request["id"]:d})
print(json.dumps(row.read(["asked_by_id"])[0]["asked_by_id"]))
""")
            )
            assert author == [agent["user"], agent["login"]]

            def done() -> bool:
                row = client.get(f"{LAUNCHPLANE_URL}{admitted.headers['Location']}", timeout=15)
                row.raise_for_status()
                assert row.json()["stands"] in ("waiting", "working", "done")
                return row.json()["stands"] == "done"

            wait_for(done, seconds=120)
            server = on_scratch(f"curl -kfsSI -H 'Host: {lane}.{product}.test' https://127.0.0.1/")
            assert f"nginx/{build.split(':')[1].removesuffix('-alpine')}" in server

        try:
            move(other)
            denied = client.post(f"{LAUNCHPLANE_URL}/lanes/{product}/production/move", json={"build": other}, timeout=15)
            assert denied.status_code == 403
        finally:
            move(original)


def test_a_broken_routed_lane_remains_visible_without_a_serving_build(people: dict[str, Any]) -> None:
    product, lane = TEST_WEBSITE, "website"
    address = f"{lane}.{product}.test"
    with signed_in(people["staff"]) as staff:

        def lane_rows() -> list[dict[str, Any]]:
            domain = [["product", "=", product], ["lane", "=", lane]]
            return rpc(staff, "launchplane.lane", "search_read", [domain, ["serving_build", "condition"]])["result"]

        [original] = lane_rows()
        assert original["serving_build"]
        snapshot = staff.get(f"{LAUNCHPLANE_URL}/running", timeout=90)
        snapshot.raise_for_status()
        [instance] = [part for part in snapshot.json()["instances"] if part["receives_visitors_for"] == address]
        container = shlex.quote(instance["container"])
        try:
            on_scratch(f"docker stop --time 1 {container}")
            visit = f"curl -ksS -o /dev/null -w '%{{http_code}}' -H 'Host: {address}' https://127.0.0.1/"
            wait_for(lambda: on_scratch(visit) == "502", seconds=15)
            stopped = lane_rows()
            on_scratch(f"docker rm {container}")
            removed = lane_rows()
            assert on_scratch(visit) == "502"
        finally:
            assert move_lane(product, lane, original["serving_build"])[0] == 200
        observed = [[row["serving_build"] for row in rows] for rows in (stopped, removed)]
        assert observed == [[False], [False]], (stopped, removed)
        assert all(row["condition"] != "good" for row in stopped + removed)
        assert lane_rows()[0]["serving_build"] == original["serving_build"]


def test_replacement_registration_cannot_read_the_old_host_resources() -> None:
    with sample_people() as people, signed_in(people["first"]) as first, signed_in(people["second"]) as second:
        old = people["first"]
        name = old["login"]
        domain = [["product", "=", name]]
        models = ("launchplane.lane", "launchplane.instance", "launchplane.data.set")
        original_ids = {model: rpc(first, model, "search", [domain])["result"] for model in models}
        assert all(len(ids) == 1 for ids in original_ids.values())
        odoo_shell(
            f'products = env["launchplane.product"]\nproducts.browse({old["product"]:d}).unlink()\n'
            f'products.create({{"name": {name!r}, "client_id": {people["second"]["partner"]:d}, '
            f'"responsible_id": {people["staff"]["user"]:d}}})\nenv.cr.commit()'
        )
        assert rpc(second, "launchplane.product", "search_count", [[["name", "=", name]]])["result"] == 1
        response = second.get(f"{LAUNCHPLANE_URL}/running", timeout=90)
        response.raise_for_status()
        leaked = [
            key
            for key in ("lanes", "instances", "data_sets", "networks", "web_addresses")
            if name in json.dumps(response.json()[key])
        ]
        counts = {model: rpc(second, model, "search_count", [domain])["result"] for model in models}
        assert (leaked, list(counts.values())) == ([], [0, 0, 0]), (leaked, counts)
        with signed_in(people["staff"]) as staff:
            for model, ids in original_ids.items():
                assert not rpc(second, model, "read", [ids, ["product"]]).get("result")
                assert rpc(staff, model, "search_count", [domain])["result"] == 1


@contextmanager
def registered_website(people: dict[str, Any], *, legacy: bool = False) -> Generator[str]:
    person = people["first"]
    name = person["login"]
    image = f"{name}:health"
    lane = "database-watch"
    description = {"database": {"image": "postgres:18-alpine"}, "health_path": "/health"}
    product = f'env["launchplane.product"].browse({person["product"]:d})'
    original = json.loads(odoo_shell(f'import json\nprint(json.dumps({product}["description"]))'))
    with ExitStack() as cleanup:
        on_scratch(
            f"docker build -q -t {image} -",
            given="FROM nginx:1.30.6-alpine\n"
            "RUN echo 'server { listen 80; location = /health { return 200; } "
            "location = /replacement { return 404; } "
            'location / { if (-f /tmp/private-root) { return 401; } return 200 "Launchplane fixture page"; } }\''
            " > /etc/nginx/conf.d/default.conf\n",
        )
        cleanup.callback(on_scratch, f"docker image rm {image}")
        cleanup.callback(odoo_shell, f'{product}.exists().write({{"description": {original!r}}})\nenv.cr.commit()')
        odoo_shell(f'{product}["description"] = {description!r}\nenv.cr.commit()')
        cleanup.callback(
            odoo_shell,
            f"""from launchplane.act import Lanes
from launchplane.container_host import ContainerHost
from launchplane.proxy import TraefikProxy
from launchplane.product import Product
host = ContainerHost.from_environment()
lanes = Lanes(host, TraefikProxy(host), lambda _: Product.model_validate({description!r}))
target = ({name!r}, {lane!r})
for pair in host.read(target).data_sets:
    if (pair.product, pair.lane) == target:
        lanes.retire(*target, pair.data_set)
lanes.retire(*target)
""",
            executor=True,
        )
        if legacy:
            odoo_shell(
                "from odoo.addons.launchplane.tests.people import move_with_unstamped_volume\n"
                f"move_with_unstamped_volume(env, {name!r}, {lane!r}, {image!r})",
                executor=True,
            )
        status, answer = move_lane(name, lane, image)
        assert status == 200, answer
        yield image


@pytest.fixture(scope="module")
def postgres_website(people: dict[str, Any]) -> Iterator[str]:
    with registered_website(people) as image:
        yield image


def test_client_sees_the_data_set_of_a_normal_move_and_staff_see_its_result(people: dict[str, Any], postgres_website: str) -> None:
    check_client_data_set_and_last_move(people, postgres_website)


def timed_client_inventory(client: requests.Session) -> requests.Response:
    started = monotonic()
    response = client.get(f"{LAUNCHPLANE_URL}/running", timeout=CLIENT_INVENTORY_LIMIT_SECONDS)
    elapsed = monotonic() - started
    response.raise_for_status()
    assert elapsed < CLIENT_INVENTORY_LIMIT_SECONDS, f"Client inventory took {elapsed:.2f} seconds."
    return response


def test_recent_completed_requests_do_not_delay_or_expand_client_inventory() -> None:
    with sample_people() as people:
        own, other = people["first"], people["second"]
        expected = int(
            odoo_shell(f"""from odoo import fields
requests = env["launchplane.request"].with_context(tracking_disable=True)
actor = env.ref("base.user_admin")
now = fields.Datetime.now()
base = {{"work": "moving", "asked_by": actor.login, "asked_by_id": actor.id, "ended_at": now}}
requests.create([
    base | {{"product_id": {own["product"]:d}, "product": {own["login"]!r}, "lane": f"completed-{{i}}", "stands": "done"}}
    for i in range(32)
])
own, other = requests.create([
    base | {{"product_id": product, "product": name, "lane": "testing", "stands": "cancelled",
            "cancel_asked_at": now, "cancel_asked_by": name, "cancel_asked_by_id": user}}
    for product, name, user in (
        ({own["product"]:d}, {own["login"]!r}, {own["user"]:d}), ({other["product"]:d}, {other["login"]!r}, {other["user"]:d})
    )
])
env.cr.commit()
print(own.id)
""")
        )
        with signed_in(own) as client:
            response = timed_client_inventory(client)
            [request_view] = rpc(client, "launchplane.request", "web_read", [[expected], {"cancel_asked_by": {}}])["result"]
        body = response.json()
        [cancelled] = body["cancels"]
        assert cancelled["id"] == expected
        assert cancelled["asked_by_id"] is None
        assert cancelled["cancel_asked_by_id"] is None
        assert cancelled["cancel_asked_by"] == request_view["cancel_asked_by"] == own["login"]
        assert not body["requests"] and other["login"] not in response.text


def check_client_data_set_and_last_move(people: dict[str, Any], image: str) -> None:
    product, lane = people["first"]["login"], "database-watch"
    domain = [["product", "=", product], ["lane", "=", lane]]
    with signed_in(people["first"]) as client, signed_in(people["staff"]) as staff:
        body = timed_client_inventory(client)
        sets = [row["data_set"] for row in body.json()["data_sets"] if (row["product"], row["lane"]) == (product, lane)]
        rows = rpc(client, "launchplane.data.set", "search_read", [domain, ["data_set"]])["result"]
        [moved] = rpc(staff, "launchplane.lane", "search_read", [domain, ["last_move_id", "last_move_status"]])["result"]
        assert (len(sets), [row["data_set"] for row in rows], moved["last_move_status"]) == (1, sets, "done")
        [request] = rpc(staff, "launchplane.request", "read", [[moved["last_move_id"][0]], ["build"]])["result"]
        assert request["build"] == image


def test_a_site_with_a_private_root_serves_the_build_that_passes_its_health_path(
    people: dict[str, Any], postgres_website: str
) -> None:
    product, lane = people["first"]["login"], "database-watch"
    visit = f"curl -ksS -o /dev/null -w '%{{http_code}}' -H 'Host: {lane}.{product}.test'"
    container = on_scratch(
        f"docker ps -q --filter label=launchplane.product={product} --filter label=launchplane.build={postgres_website}"
    ).strip()
    with signed_in(people["staff"]) as staff, ExitStack() as cleanup:
        cleanup.callback(on_scratch, f"docker exec {container} rm -f /tmp/private-root")
        on_scratch(f"docker exec {container} touch /tmp/private-root")
        assert [on_scratch(f"{visit} https://127.0.0.1{path}") for path in ("/", "/health")] == ["401", "200"]
        domain = [["product", "=", product], ["lane", "=", lane]]
        [row] = rpc(staff, "launchplane.lane", "search_read", [domain, ["serving_build"]])["result"]
        assert row["serving_build"] == postgres_website
        status, answer = move_lane(product, lane, postgres_website)
        assert status == 200, answer


def test_the_creating_request_keeps_an_unstamped_volume_visible_after_a_later_move() -> None:
    with sample_people() as people, registered_website(people, legacy=True) as image:
        product = people["first"]["login"]
        labels = f"--filter label=launchplane.product={product} --filter label=launchplane.lane=database-watch"
        [volume] = on_scratch(f"docker volume ls -q {labels}").split()
        assert not on_scratch(f"docker volume inspect -f '{{{{index .Labels \"launchplane.generation\"}}}}' {volume}").strip()
        check_client_data_set_and_last_move(people, image)
        odoo_shell(
            "from launchplane.steps import CreateDataSetVolume\nfrom launchplane.telling import named\n"
            f'rows = env["launchplane.request"].search([("product_id", "=", {people["first"]["product"]:d}), '
            '("lane", "=", "database-watch")], order="id")\n'
            'first, later = rows\nassert first["answer"]["data_set"] == later["answer"]["data_set"]\n'
            'note = named(CreateDataSetVolume(first["product"], first["lane"], first["answer"]["data_set"]))\n'
            'proof = first["attempt_ids"]["event_ids"].filtered(lambda event: event["did"] == note)\n'
            "proof.ensure_one()\nproof.unlink()\nenv.cr.commit()"
        )
        with signed_in(people["first"]) as client:
            domain = [["product", "=", product], ["lane", "=", "database-watch"]]
            assert rpc(client, "launchplane.data.set", "search_count", [domain])["result"] == 0
            body = timed_client_inventory(client)
            assert not any(d["product"] == product and d["lane"] == "database-watch" for d in body.json()["data_sets"])


def test_a_replacement_description_cannot_change_which_build_staff_see_serving() -> None:
    with sample_people() as people, registered_website(people) as image, signed_in(people["staff"]) as staff:
        person = people["first"]
        product, lane = person["login"], "database-watch"
        container = on_scratch(f"docker ps -q --filter label=launchplane.build={image}").strip()
        on_scratch(f"docker exec {container} touch /tmp/private-root")
        odoo_shell(
            f'products = env["launchplane.product"]\nproducts.browse({person["product"]:d}).unlink()\n'
            f'products.create({{"name": {product!r}, "description": {{"health_path": "/replacement"}}, '
            f'"client_id": {people["second"]["partner"]:d}, "responsible_id": {people["staff"]["user"]:d}}})\nenv.cr.commit()'
        )
        visit = f"curl -ksS -o /dev/null -w '%{{http_code}}' -H 'Host: {lane}.{product}.test'"
        assert [on_scratch(f"{visit} https://127.0.0.1{p}") for p in ("/", "/health", "/replacement")] == ["401", "200", "404"]
        domain = [["product", "=", product], ["lane", "=", lane]]
        [row] = rpc(staff, "launchplane.lane", "search_read", [domain, ["serving_build"]])["result"]
        assert row["serving_build"] == image
        with signed_in(people["second"]) as replacement:
            assert rpc(replacement, "launchplane.instance", "search_count", [domain])["result"] == 0


def test_request_chatter_and_files_follow_the_registered_product(people: dict[str, Any]) -> None:
    own, other = people["first"], people["second"]
    request = own["request"]
    records = json.loads(
        odoo_shell(f"""import json
r = env["launchplane.request"].browse({request})
note = r.message_post(body="Private note", subtype_xmlid="mail.mt_note",
                      attachments=[("private.txt", b"private request attachment")])
print(json.dumps([note.id, note.attachment_ids.id]))
env.cr.commit()
""")
    )
    note, attachment = records
    with signed_in(own) as viewer, signed_in(other) as peer, signed_in(people["staff"]) as staff:
        body = {
            "thread_model": "launchplane.request",
            "thread_id": request,
            "post_data": {"body": "Customer request update", "message_type": "comment", "subtype_xmlid": "mail.mt_comment"},
        }
        message = {"jsonrpc": "2.0", "params": body}
        url = f"{LAUNCHPLANE_URL}/mail/message/post"
        posted = viewer.post(url, json=message, timeout=15).json()
        assert posted.get("result"), posted["error"]["data"]["message"]
        number = posted["result"]["message_id"]
        visible = rpc(viewer, "mail.message", "search", [[["id", "in", [number, note]]]])
        assert visible["result"] == [number]
        assert rpc(peer, "mail.message", "search", [[["id", "=", number]]])["result"] == []
        assert not peer.post(url, json=message, timeout=15).json().get("result")
        assert rpc(peer, "launchplane.request", "message_post", [[request]], body="External")["error"]
        path = f"{LAUNCHPLANE_URL}/web/content/{attachment}"
        served = staff.get(path, timeout=15)
        assert served.status_code == 200 and served.content == b"private request attachment"
        for client in (viewer, peer):
            assert client.get(path, timeout=15).status_code in (403, 404)
            assert not rpc(client, "ir.attachment", "search", [[["id", "=", attachment]]])["result"]
        response = viewer.get(f"{LAUNCHPLANE_URL}/requests/{request}", timeout=15)
        assert response.status_code == 200
        assert response.json()["product_id"] == own["product"]
