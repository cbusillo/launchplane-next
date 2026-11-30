import json
import os
import shlex
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any
from uuid import uuid4

import pytest
import requests

from tests.bed import LAUNCHPLANE_URL, ODOO_COMPOSE, on_control, on_scratch, wait_for

pytestmark = pytest.mark.skipif(
    not os.getenv("LAUNCHPLANE_PEOPLE_PROOF"), reason="needs the worker and the Client backend group on a bed"
)

BROWSER_NAVIGATION = {
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
}


def odoo_shell(code: str) -> str:
    cmd = "export PGPASSWORD=$(cat /run/secrets/odoo_password); exec odoo shell -c /etc/odoo.conf --log-level=error"
    return on_control(f"{ODOO_COMPOSE} exec -T odoo sh -ec {shlex.quote(cmd)}", given=code)


@pytest.fixture(scope="module")
def people() -> Iterator[dict[str, Any]]:
    prefix = f"people-{uuid4().hex[:8]}"
    setup = "from odoo.addons.launchplane.tests.people import prepare, remove"
    with ExitStack() as cleanup:
        cleanup.callback(odoo_shell, f"{setup}\nremove(env, {prefix!r})")
        accounts = json.loads(odoo_shell(f"{setup}\nimport json\nprint(json.dumps(prepare(env, {prefix!r})))"))
        accounts["unregistered"] = f"{prefix}-unregistered"
        for name in (accounts["first"]["login"], accounts["second"]["login"], accounts["unregistered"]):
            network = on_scratch(
                f"docker network create --internal --label launchplane.product={name} --label launchplane.lane=testing "
                f"--label launchplane.data-set={name} {name}"
            ).strip()
            cleanup.callback(on_scratch, f"docker network rm {shlex.quote(network)}")
            container = on_scratch(
                f"docker run -d --name {name} --network {name} --label launchplane.product={name} --label launchplane.lane=testing "
                f"--label launchplane.build={name} busybox:1.37 sleep infinity"
            ).strip()
            cleanup.callback(on_scratch, f"docker rm -f {shlex.quote(container)}")
        yield accounts


def signed_in(account: dict[str, Any]) -> requests.Session:
    client = requests.Session()
    client.headers.update(BROWSER_NAVIGATION)
    credentials = {"db": "launchplane_odoo", "login": account["login"], "password": account["password"]}
    result = client.post(f"{LAUNCHPLANE_URL}/web/session/authenticate", json={"jsonrpc": "2.0", "params": credentials}, timeout=15)
    assert result.json()["result"]["uid"] == account["user"]
    return client


def rpc(client: requests.Session, model: str, method: str, args: list[Any]) -> dict[str, Any]:
    params: dict[str, Any] = {"model": model, "method": method, "args": args, "kwargs": {}}
    result = client.post(f"{LAUNCHPLANE_URL}/web/dataset/call_kw", json={"jsonrpc": "2.0", "params": params}, timeout=60)
    result.raise_for_status()
    return result.json()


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

    with signed_in(first) as old, signed_in(second) as new:
        path = f"{LAUNCHPLANE_URL}/requests/{first['request']}"
        assert old.get(path, timeout=15).status_code == 200
        assert new.get(path, timeout=15).status_code == 404
        try:
            assign(second["partner"])
            assert old.get(path, timeout=15).status_code == 404
            assert new.get(path, timeout=15).status_code == 200
            for session, visible in ((old, False), (new, True)):
                read = session.get(f"{LAUNCHPLANE_URL}/running", timeout=90)
                read.raise_for_status()
                assert (first["login"] in read.text) == visible
        finally:
            assign(first["partner"])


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
    product, lane = "executor-proof", "website"
    with requests.Session() as client:
        client.headers["Authorization"] = f"Bearer {agent['key']}"
        response = client.get(f"{LAUNCHPLANE_URL}/running", timeout=90)
        response.raise_for_status()
        [original] = [part["build"] for part in response.json()["instances"] if (part["product"], part["lane"]) == (product, lane)]
        other = next(build for build in ("nginx:1.30.6-alpine", "nginx:1.31.8-alpine") if build != original)

        def move(build: str) -> None:
            admitted = client.post(f"{LAUNCHPLANE_URL}/lanes/{product}/{lane}/move", json={"build": build}, timeout=15)
            assert admitted.status_code == 202
            assert admitted.json()["asked_by"] == agent["login"]

            def done() -> bool:
                row = client.get(f"{LAUNCHPLANE_URL}{admitted.headers['Location']}", timeout=15)
                row.raise_for_status()
                assert row.json()["stands"] in ("waiting", "working", "done")
                return row.json()["stands"] == "done"

            wait_for(done, seconds=120)
            server = on_scratch(f"curl -fsSI -H 'Host: {lane}.{product}.test' http://127.0.0.1/")
            assert f"nginx/{build.split(':')[1].removesuffix('-alpine')}" in server

        try:
            move(other)
            denied = client.post(f"{LAUNCHPLANE_URL}/lanes/{product}/production/move", json={"build": other}, timeout=15)
            assert denied.status_code == 403
        finally:
            move(original)
