import os

import pytest
import requests


@pytest.fixture
def odoo_url() -> str:
    url = os.getenv("LAUNCHPLANE_ODOO_URL")
    if not url:
        pytest.skip("needs the Launchplane Odoo addon")
    return url


def test_unavailable_request_record_is_reported_as_a_plain_http_error(odoo_url: str) -> None:
    response = requests.get(f"{odoo_url}/requests", timeout=10)
    assert response.status_code == 501
    assert "request record" in response.json()["error"]


def test_raw_json_cancel_reports_that_the_addon_cannot_cancel(odoo_url: str) -> None:
    request_id = 987654321
    response = requests.post(f"{odoo_url}/requests/{request_id}/cancel", json={}, timeout=10, allow_redirects=False)
    assert response.status_code == 501
    assert str(request_id) in response.json()["error"]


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
