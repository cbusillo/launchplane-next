import os

import pytest
import requests

from launchplane.api import RequestsAnswer


@pytest.fixture
def odoo_url() -> str:
    url = os.getenv("LAUNCHPLANE_ODOO_URL")
    if not url:
        pytest.skip("needs the Launchplane Odoo addon")
    return url


def test_request_collection_answers_anonymous_http_clients(odoo_url: str) -> None:
    response = requests.get(f"{odoo_url}/requests", timeout=10)
    response.raise_for_status()
    body = response.json()
    RequestsAnswer.model_validate(body)
    assert body.keys() == RequestsAnswer.model_fields.keys()


def test_raw_json_post_for_an_absent_request_returns_a_plain_http_error(odoo_url: str) -> None:
    missing = 987654321
    response = requests.post(f"{odoo_url}/requests/{missing}/cancel", json={}, timeout=10, allow_redirects=False)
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
