from http.client import HTTPException
from pathlib import Path
from unittest.mock import patch

from launchplane.down_alert import RELEASE_GRACE, Door, Outcome, Watch, post_notice, read_door, watch_once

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


def test_release_status_only_changes_the_result_of_a_503() -> None:
    with patch("launchplane.down_alert.HTTPSConnection") as connection:
        response = connection.return_value.getresponse.return_value
        response.status = 503
        response.read.return_value = b"Release in progress."
        assert read_door(ADDRESS) is Door.RELEASE
        response.read.return_value = b"<!doctype html><h1>Release needs a person</h1>"
        assert read_door(ADDRESS) is Door.NEEDS_PERSON
        response.status = 502
        assert read_door(ADDRESS) is Door.FAILED
        response.status = 303
        response.getheader.return_value = "/authentik/login?redirect=/odoo"
        assert read_door(ADDRESS) is Door.ANSWERING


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
        assert [call.args[-1] for call in post.call_args_list] == [Outcome.DOWN, Outcome.DOWN, Outcome.HEALTHY]


def test_a_confirmed_down_survives_a_recovery_before_discord_accepts_it(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    with (
        patch("launchplane.down_alert.read_door", return_value=Door.FAILED) as door,
        patch("launchplane.down_alert.post_notice", side_effect=[False, True, True]) as post,
    ):
        assert watch_once(ADDRESS, state, WEBHOOK)
        assert not watch_once(ADDRESS, state, WEBHOOK)
        door.return_value = Door.ANSWERING
        assert watch_once(ADDRESS, state, WEBHOOK)
        assert watch_once(ADDRESS, state, WEBHOOK)
        assert [call.args[-1] for call in post.call_args_list] == [Outcome.DOWN, Outcome.DOWN, Outcome.HEALTHY]


def test_sender_returns_failure_for_rate_limits_and_errors_that_contain_the_secret() -> None:
    with patch("launchplane.down_alert.HTTPSConnection") as connection:
        connection.return_value.getresponse.return_value.status = 429
        assert not post_notice(WEBHOOK, "Site", Outcome.DOWN)
        connection.return_value.getresponse.side_effect = HTTPException(WEBHOOK)
        assert not post_notice(WEBHOOK, "Site", Outcome.DOWN)
