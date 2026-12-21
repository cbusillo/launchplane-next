from email.message import Message
from io import BytesIO
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from tests import bed, bed_odoo


def failed_response(request: Request, media: str, body: bytes) -> HTTPError:
    headers = Message()
    headers["Content-Type"] = media
    return HTTPError(request.full_url, 503, "Unavailable", headers, BytesIO(body))


@pytest.mark.parametrize(("media", "body"), [("text/html", b"<html>private-body</html>"), ("application/json", b"{private-body")])
def test_the_first_invalid_control_reply_keeps_its_http_details(monkeypatch: pytest.MonkeyPatch, media: str, body: bytes) -> None:
    monkeypatch.setattr(bed, "LAUNCHPLANE_URL", "https://bed.invalid")

    def unavailable(request: Request, **_options: object) -> None:
        raise failed_response(request, media, body)

    monkeypatch.setattr(bed.urllib.request, "urlopen", unavailable)
    with pytest.raises(bed.BedResponseError) as failure:
        bed.ask("/requests?key=private-query", {"name": "private-request"})
    message = str(failure.value)
    assert "POST" in message and "/requests" in message and "503" in message and media in message
    assert "private-" not in message


def test_rpc_reports_the_http_failure_without_the_reply_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(request: Request, **_options: object) -> None:
        raise failed_response(request, "text/html", b"<html>private-body</html>")

    monkeypatch.setattr(bed_odoo, "visitor_url", Mock(return_value="https://bed.invalid/web/session/authenticate"))
    monkeypatch.setattr(bed_odoo, "bed_tls", Mock(return_value=None))
    opener = Mock(open=Mock(side_effect=unavailable))
    monkeypatch.setattr(bed_odoo.urllib.request, "build_opener", Mock(return_value=opener))
    with pytest.raises(bed.UnexpectedAnswer) as failure:
        bed_odoo.SignedIn("sample", "testing")
    assert all(
        part in str(failure.value) for part in ("testing.sample.test", "POST", "/web/session/authenticate", "503", "text/html")
    )
    assert "private-body" not in str(failure.value)


def test_inventory_logs_a_transient_non_json_reply_and_keeps_polling(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    url = "https://bed.invalid"
    request = Request("https://bed.invalid/running")
    failure = failed_response(request, "text/html", b"<html>private-body</html>")
    headers = Message()
    headers["Content-Type"] = "application/json"
    running = HTTPError(request.full_url, 200, "OK", headers, BytesIO(b'{"instances": []}'))
    ask = Mock(side_effect=[failure, running])
    monkeypatch.setattr(bed, "LAUNCHPLANE_URL", url)
    monkeypatch.setattr(bed.urllib.request, "urlopen", ask)
    assert bed.read_running() == {"instances": []}
    assert ask.call_count == 2
    assert all(part in caplog.text for part in ("GET", "/running", "503", "text/html"))
    assert "private-body" not in caplog.text
