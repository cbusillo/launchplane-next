import json
import shutil
import subprocess
from http.client import HTTPException, HTTPResponse
from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest

from launchplane.down_alert import CONTROL_PRODUCT_PAGE, RELEASE_GRACE, Door, Outcome, Watch, post_notice, read_door, watch_once

ADDRESS = "https://example.com"
WEBHOOK = "https://discord.com/api/webhooks/123/test-token"


def test_closed_release_is_quiet_across_restart_until_the_grace_expires() -> None:
    watch, sample = Watch().observe(Door.RELEASE, 100)
    assert sample is Outcome.STUCK
    assert watch.confirmed is Outcome.HEALTHY
    watch, sample = watch.observe(Door.RELEASE, 100 + RELEASE_GRACE - 1)
    assert sample is Outcome.STUCK
    watch, sample = watch.observe(Door.RELEASE, 100 + RELEASE_GRACE)
    assert sample is Outcome.DOWN
    assert watch.confirmed is Outcome.DOWN


def test_release_that_needs_a_person_pages_on_the_first_check() -> None:
    watch, _ = Watch().observe(Door.RELEASE, 100)
    watch, sample = watch.observe(Door.NEEDS_PERSON, 130)
    assert sample is Outcome.DOWN
    assert watch.confirmed is Outcome.DOWN


def test_release_grace_requires_a_closed_door_and_a_known_release() -> None:
    with patch("launchplane.down_alert.HTTPSConnection") as connection:
        status = Mock(spec=HTTPResponse, status=503)
        status.read.return_value = b"Release in progress."
        root = Mock(spec=HTTPResponse, status=503)
        connection.return_value.getresponse.side_effect = [status, root] * 2
        assert read_door(ADDRESS) is Door.RELEASE
        root.status = 502
        assert read_door(ADDRESS) is Door.FAILED


def test_release_needs_person_pages_while_sign_in_still_answers(tmp_path: Path) -> None:
    with (
        patch("launchplane.down_alert.HTTPSConnection") as connection,
        patch("launchplane.down_alert.post_notice", return_value=True) as post,
    ):
        root = Mock(spec=HTTPResponse, status=303)
        root.getheader.return_value = "/authentik/login?redirect=/odoo"
        status = Mock(spec=HTTPResponse, status=200)
        status.read.return_value = b"No release needs attention."
        connection.return_value.getresponse.side_effect = [status, root, status, root]
        state = tmp_path / "state.json"
        assert watch_once(ADDRESS, state, WEBHOOK)
        post.assert_not_called()
        status.status = 503
        status.read.return_value = b"<!doctype html><h1>Release needs a person</h1>"
        assert watch_once(ADDRESS, state, WEBHOOK)
        post.assert_called_once_with(WEBHOOK, "Launchplane public address", Outcome.DOWN, link=ADDRESS + CONTROL_PRODUCT_PAGE)
        assert connection.return_value.request.call_args_list.count(call("GET", "/launchplane/release-status", headers={})) == 2


@pytest.mark.parametrize("error", [TimeoutError, HTTPException, 502])
def test_unreadable_release_status_cannot_recover_a_down_notice(tmp_path: Path, error: type[Exception] | int) -> None:
    with (
        patch("launchplane.down_alert.HTTPSConnection") as connection,
        patch("launchplane.down_alert.post_notice", return_value=True) as post,
    ):
        root = Mock(spec=HTTPResponse, status=303)
        root.getheader.return_value = "/authentik/login?redirect=/odoo"
        status = Mock(spec=HTTPResponse, status=503)
        status.read.return_value = b"<h1>Release needs a person</h1>"

        def response() -> HTTPResponse:
            if connection.return_value.request.call_args.args[1] == "/":
                return root
            if isinstance(status.status, type):
                raise status.status()
            return status

        connection.return_value.getresponse.side_effect = response
        state = tmp_path / "state.json"
        assert watch_once(ADDRESS, state, WEBHOOK)
        status.status = error
        assert watch_once(ADDRESS, state, WEBHOOK)
        assert json.loads(state.read_text())["confirmed"] == Outcome.DOWN
        assert json.loads(state.read_text())["failed"]
        status.status = 503
        assert watch_once(ADDRESS, state, WEBHOOK)
        post.assert_called_once_with(WEBHOOK, "Launchplane public address", Outcome.DOWN, link=ADDRESS + CONTROL_PRODUCT_PAGE)
        status.status = 200
        status.read.return_value = b"No release needs attention."
        assert watch_once(ADDRESS, state, WEBHOOK)
        assert post.call_args.args[-1] == Outcome.HEALTHY


def test_watcher_retries_a_refused_down_after_restart_and_recovers_once(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    with (
        patch("launchplane.down_alert.read_door", return_value=Door.FAILED) as door,
        patch("launchplane.down_alert.post_notice", side_effect=[False, True, True]) as post,
    ):
        assert watch_once(ADDRESS, state, WEBHOOK)
        post.assert_not_called()
        assert not watch_once(ADDRESS, state, WEBHOOK)
        assert watch_once(ADDRESS, state, WEBHOOK)
        assert watch_once(ADDRESS, state, WEBHOOK)
        door.return_value = Door.ANSWERING
        assert watch_once(ADDRESS, state, WEBHOOK)
        assert watch_once(ADDRESS, state, WEBHOOK)
        assert [(notice.args[-1], notice.kwargs["link"]) for notice in post.call_args_list] == [
            (outcome, ADDRESS + CONTROL_PRODUCT_PAGE) for outcome in (Outcome.DOWN, Outcome.DOWN, Outcome.HEALTHY)
        ]


def test_recovery_discards_an_undelivered_down_without_sending_recovered(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    with (
        patch("launchplane.down_alert.read_door", return_value=Door.FAILED) as door,
        patch("launchplane.down_alert.post_notice", return_value=False) as post,
    ):
        assert watch_once(ADDRESS, state, WEBHOOK)
        assert not watch_once(ADDRESS, state, WEBHOOK)
        door.return_value = Door.ANSWERING
        assert watch_once(ADDRESS, state, WEBHOOK)
        assert watch_once(ADDRESS, state, WEBHOOK)
        post.assert_called_once_with(WEBHOOK, "Launchplane public address", Outcome.DOWN, link=ADDRESS + CONTROL_PRODUCT_PAGE)


@pytest.mark.parametrize(
    ("outcome", "label"), [(Outcome.DOWN, "Down"), (Outcome.HEALTHY, "Recovered"), (Outcome.STUCK, "Cannot tell")]
)
def test_discord_posts_the_product_link_with_the_notice(outcome: Outcome, label: str) -> None:
    link = "https://control.example.com/odoo/launchplane-products/23"
    detail = "Production observation at 12:00 UTC."
    with patch("launchplane.down_alert.HTTPSConnection") as connection:
        connection.return_value.getresponse.return_value.status = 204
        assert post_notice(WEBHOOK, "Site", outcome, link=link, detail=detail)
        payload = json.loads(connection.return_value.request.call_args.args[2])
        assert payload["content"] == f"Site · {label}\n{detail}\n{link}"


def test_discord_posts_without_a_link_when_no_origin_is_configured() -> None:
    with patch("launchplane.down_alert.HTTPSConnection") as connection:
        connection.return_value.getresponse.return_value.status = 204
        assert post_notice(WEBHOOK, "Site", Outcome.DOWN, link="")
        payload = json.loads(connection.return_value.request.call_args.args[2])
        assert payload["content"] == "Site · Down"


def test_sender_returns_failure_for_rate_limits_and_errors_that_contain_the_secret() -> None:
    with patch("launchplane.down_alert.HTTPSConnection") as connection:
        connection.return_value.getresponse.return_value.status = 429
        assert not post_notice(WEBHOOK, "Site", Outcome.DOWN, link=ADDRESS)
        connection.return_value.getresponse.side_effect = HTTPException(WEBHOOK)
        assert not post_notice(WEBHOOK, "Site", Outcome.DOWN, link=ADDRESS)


def test_compose_mounts_the_webhook_only_in_the_worker_without_rendering_its_url(tmp_path: Path) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("requires Docker Compose to render the worker deployment")
    compose = Path(__file__).resolve().parents[1] / "deploy/odoo/compose.yaml"
    secrets = tmp_path / "private/alerts"
    secrets.mkdir(parents=True)
    (secrets / "discord-webhook").write_text(WEBHOOK)
    (secrets.parent / "alerts.env").write_text(f"DISCORD_LAUNCHPLANE_WEBHOOK={WEBHOOK}\n")
    rendered = subprocess.run(  # noqa: S603
        [docker, "compose", "-f", str(compose), "--project-directory", str(tmp_path), "config", "--format", "json"],
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    assert WEBHOOK not in rendered
    services = json.loads(rendered)["services"]
    mounts = [
        (name, volume["read_only"])
        for name, service in services.items()
        for volume in service.get("volumes", [])
        if volume.get("source") == str(secrets)
    ]
    assert mounts == [("worker", True)]
