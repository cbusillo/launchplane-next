import os

import pytest
import requests

from launchplane.record import Kept, Request


@pytest.fixture
def odoo_url() -> str:
    url = os.getenv("LAUNCHPLANE_ODOO_URL")
    if not url:
        pytest.fail("Set the Odoo URL or run the watch in the README.")
    return url


@pytest.mark.parametrize("path", ["/running", "/requests"])
def test_anonymous_reader_cannot_read_launchplane_data(odoo_url: str, path: str) -> None:
    response = requests.get(f"{odoo_url}{path}", timeout=10, allow_redirects=False)
    assert response.status_code == 401
    if path == "/requests":
        assert response.json() == {"error": "Sign in to see requests."}


def test_request_collection_answers_an_authorized_reader(odoo_url: str) -> None:
    if not (token := os.getenv("LAUNCHPLANE_TEST_BEARER")):
        pytest.fail("A scoped bearer is required. Run the watch in the README.")
    response = requests.get(f"{odoo_url}/requests", headers={"Authorization": f"Bearer {token}"}, timeout=10)
    response.raise_for_status()
    body = response.json()
    assert set(body) == {"unfinished", "ended"}
    for row in body["unfinished"]:
        Kept.model_validate(row)
    for row in body["ended"]:
        Request.model_validate(row)


def test_anonymous_cancel_is_refused_before_lookup(odoo_url: str) -> None:
    reply = requests.post(f"{odoo_url}/requests/987654321/cancel", json={}, timeout=10, allow_redirects=False)
    assert reply.status_code == 401


def test_authorized_cancel_of_an_absent_request_returns_a_plain_http_error(odoo_url: str) -> None:
    if not (token := os.getenv("LAUNCHPLANE_TEST_BEARER")):
        pytest.fail("A scoped bearer is required. Run the watch in the README.")
    missing = 987654321
    response = requests.post(
        f"{odoo_url}/requests/{missing}/cancel",
        json={},
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
        allow_redirects=False,
    )
    assert response.status_code == 404
    assert str(missing) in response.json()["error"]


@pytest.mark.parametrize("password", ["admin", ""])
def test_factory_admin_password_login_is_refused(odoo_url: str, password: str) -> None:
    response = requests.post(
        f"{odoo_url}/web/session/authenticate",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "call",
            "params": {"db": "launchplane_odoo", "login": "admin", "password": password},
        },
        timeout=10,
    )
    assert response.json()["error"]["data"]["name"] == "odoo.exceptions.AccessDenied"
