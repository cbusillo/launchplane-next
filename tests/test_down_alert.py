import json
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.client import HTTPException, HTTPResponse
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call, patch

import pytest

from launchplane.down_alert import (
    BACK_SOON_TITLE,
    CHECKS_GRACE,
    CHECKS_HEADER,
    CHECKS_STOPPED,
    CONTROL_PRODUCT_PAGE,
    HISTORY_KEPT,
    MOST_CHANGES,
    RELEASE_GRACE,
    STOPPED_NOTICE,
    Door,
    Outcome,
    Watch,
    keep_history,
    post_notice,
    production_notice,
    read_door,
    watch_once,
)
from launchplane.outside_watch import LARGEST, OutsideWatch, utc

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


@pytest.mark.parametrize(
    ("status", "page", "door"),
    [
        (503, BACK_SOON_TITLE, Door.RELEASE),
        (503, "<title>503 Service Temporarily Unavailable</title>", Door.FAILED),
        (502, BACK_SOON_TITLE, Door.FAILED),
        (500, "<title>500 Internal Server Error</title>", Door.FAILED),
    ],
)
def test_back_soon_is_a_release_before_its_status_says_so_and_no_other_error_is(status: int, page: str, door: Door) -> None:
    with patch("launchplane.down_alert.HTTPSConnection") as connection:
        said = Mock(spec=HTTPResponse, status=200)
        said.read.return_value = b"No release needs attention."
        root = Mock(spec=HTTPResponse, status=status)
        root.read.return_value = f"<!doctype html>{page}".encode()
        connection.return_value.getresponse.side_effect = [said, root]
        assert read_door(ADDRESS) is door


def looks(state: Path, doors: list[Door]) -> list[Outcome]:
    """Look every 30 seconds, as the timer does, and return what Discord hears."""
    with (
        patch("launchplane.down_alert.read_door", side_effect=doors),
        patch("launchplane.down_alert.post_notice", return_value=True) as post,
        patch("launchplane.down_alert.time", side_effect=[1000 + 30 * number for number in range(len(doors))]),
    ):
        for _ in doors:
            assert watch_once(ADDRESS, state, WEBHOOK)
    return [notice.args[-1] for notice in post.call_args_list]


def test_an_update_says_nothing_and_an_outage_after_it_is_told_at_the_second_look(tmp_path: Path) -> None:
    update = [Door.ANSWERING, *[Door.RELEASE] * 6, Door.ANSWERING, Door.FAILED, Door.CHECKS_STOPPED, Door.ANSWERING]
    assert looks(tmp_path / "state.json", update) == []
    assert looks(tmp_path / "state.json", [Door.FAILED]) == []
    assert looks(tmp_path / "state.json", [Door.FAILED, Door.ANSWERING]) == [Outcome.DOWN, Outcome.HEALTHY]


def test_a_stuck_update_is_told_after_ten_minutes_even_if_looks_were_missed(tmp_path: Path) -> None:
    ten_minutes = RELEASE_GRACE // 30
    stuck = [Door.FAILED if number in (3, 9) else Door.RELEASE for number in range(ten_minutes)]
    assert looks(tmp_path / "state.json", stuck) == []
    assert looks(tmp_path / "other.json", [*stuck, Door.RELEASE]) == [Outcome.DOWN]


def test_the_history_says_what_visitors_got_and_launchplane_reads_it(tmp_path: Path) -> None:
    file = tmp_path / "history.json"
    looks(tmp_path / "state.json", [Door.ANSWERING, Door.CHECKS_STOPPED, Door.RELEASE, Door.FAILED, Door.NEEDS_PERSON, Door.FAILED])
    words = [(0, "up"), (60, "updating"), (90, "down"), (120, "unknown"), (150, "down")]
    assert json.loads(file.read_text()) == {"looked": 1150, "seen": [[1000 + after, word] for after, word in words]}
    # The watcher stopped right after that change, and came back much later.
    keep_history(file, "down", 9000)
    watch = OutsideWatch.model_validate_json(file.read_bytes())
    assert watch.seen[-3:] == ((1150, "down"), (1150, "unknown"), (9000, "down"))
    spans = [(up, (end - start).seconds) for up, start, end in watch.spans(utc(1010)) if end > start]
    assert spans == [(True, 50), (False, 30)]


def test_an_update_that_takes_too_long_alerts_and_is_still_no_outage_in_the_history(tmp_path: Path) -> None:
    assert looks(tmp_path / "state.json", [Door.RELEASE] * (RELEASE_GRACE // 30 + 5)) == [Outcome.DOWN]
    assert [word for _, word in json.loads((tmp_path / "history.json").read_text())["seen"]] == ["updating"]


@pytest.mark.parametrize("delivered", [True, False])
def test_a_history_that_fails_in_any_way_comes_after_the_notice(tmp_path: Path, delivered: bool) -> None:
    state = tmp_path / "state.json"
    with (
        patch("launchplane.down_alert.read_door", return_value=Door.NEEDS_PERSON),
        patch("launchplane.down_alert.post_notice", return_value=delivered) as post,
        patch("launchplane.down_alert.keep_history", side_effect=MemoryError) as keep,
    ):
        for _ in range(2):
            with pytest.raises(MemoryError):
                watch_once(ADDRESS, state, WEBHOOK)
    assert post.call_count == (1 if delivered else 2), "A delivered notice is remembered, and another one is sent again."
    assert keep.call_count == 2


def test_the_history_keeps_eight_days_and_stays_small_when_everything_flaps(tmp_path: Path) -> None:
    file = tmp_path / "history.json"
    start, looked = 1_800_000_000, 1_800_000_000 + HISTORY_KEPT + 60
    file.write_text(json.dumps({"looked": looked, "seen": [[start, "down"], [start + 30, "up"], [start + 120, "updating"]]}))
    keep_history(file, "up", looked + 30)
    assert [word for _, word in json.loads(file.read_text())["seen"]] == ["up", "updating", "up"]
    flapping = [(looked + number, ("updating", "unknown")[number % 2]) for number in range(3 * MOST_CHANGES)]
    file.write_text(json.dumps({"looked": flapping[-1][0], "seen": flapping}))
    keep_history(file, "down", flapping[-1][0] + 30)
    assert file.stat().st_size <= LARGEST
    assert len(OutsideWatch.model_validate_json(file.read_bytes()).seen) == MOST_CHANGES


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{",
        "[]",
        "null",
        "{}",
        '{"looked": "x", "seen": []}',
        '{"looked": 1, "seen": {"a": 1}}',
        '{"looked": 1, "seen": [1]}',
        '{"looked": 1, "seen": [[1e999, "up"]]}',
        "[" * 100_000,
        None,
    ],
)
def test_a_broken_history_never_stops_the_alert(tmp_path: Path, content: str | None) -> None:
    file = tmp_path / "history.json"
    # A folder in its place can be neither read nor replaced, as on a disk that refuses.
    file.mkdir() if content is None else file.write_text(content)
    assert looks(tmp_path / "state.json", [Door.FAILED, Door.FAILED, Door.ANSWERING]) == [Outcome.DOWN, Outcome.HEALTHY]
    assert content is None or [word for _, word in json.loads(file.read_text())["seen"]] == ["down", "up"]


def test_a_full_disk_for_the_history_never_stops_the_alert(tmp_path: Path) -> None:
    (tmp_path / "history.tmp").symlink_to("/dev/full" if Path("/dev/full").exists() else tmp_path / "gone" / "history.tmp")
    assert looks(tmp_path / "state.json", [Door.FAILED, Door.FAILED]) == [Outcome.DOWN]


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
        post.assert_called_once_with(WEBHOOK, "Launchplane", Outcome.DOWN, link=ADDRESS + CONTROL_PRODUCT_PAGE, message="")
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
        post.assert_called_once_with(WEBHOOK, "Launchplane", Outcome.DOWN, link=ADDRESS + CONTROL_PRODUCT_PAGE, message="")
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
        post.assert_called_once_with(WEBHOOK, "Launchplane", Outcome.DOWN, link=ADDRESS + CONTROL_PRODUCT_PAGE, message="")


def test_stopped_checks_alert_once_while_the_address_answers_and_once_when_they_return(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text('{"confirmed": "Healthy", "notified": "Healthy", "failed": false, "release_since": null}')
    headers = {"Location": "/authentik/login?redirect=/odoo", CHECKS_HEADER: CHECKS_STOPPED}
    answer = Mock(spec=HTTPResponse)
    answer.read.return_value = b"No release needs attention."
    answer.getheader.side_effect = headers.get

    def visit(_method: str, path: str, **_headers: object) -> None:
        answer.status = 303 if path == "/" else 200

    with (
        patch("launchplane.down_alert.HTTPSConnection") as connection,
        patch("launchplane.down_alert.post_notice", return_value=True) as post,
        patch("launchplane.down_alert.time") as clock,
    ):
        connection.return_value.getresponse.return_value = answer
        connection.return_value.request.side_effect = visit
        for elapsed in range(0, 2 * CHECKS_GRACE, 30):
            clock.return_value = 1000 + elapsed
            assert watch_once(ADDRESS, state, WEBHOOK)
            assert post.call_count == (elapsed >= CHECKS_GRACE)
        assert post.call_args.args[-1] is Outcome.DOWN
        assert post.call_args.kwargs["message"] == STOPPED_NOTICE
        del headers[CHECKS_HEADER]
        for _ in range(2):
            assert watch_once(ADDRESS, state, WEBHOOK)
        assert [notice.args[-1] for notice in post.call_args_list] == [Outcome.DOWN, Outcome.HEALTHY]


@pytest.mark.parametrize("before", [[Door.RELEASE], [Door.ANSWERING], [Door.FAILED, Door.FAILED]])
def test_a_worker_still_starting_after_an_update_or_outage_stays_quiet(before: list[Door]) -> None:
    watch, _ = Watch().observe(Door.CHECKS_STOPPED, 1)
    for door in before:
        watch, _ = watch.observe(door, CHECKS_GRACE - 30)
    watch = replace(watch, confirmed=Outcome.HEALTHY)
    for now in (CHECKS_GRACE, 2 * CHECKS_GRACE - 31):
        watch, _ = watch.observe(Door.CHECKS_STOPPED, now)
        assert watch.confirmed is Outcome.HEALTHY


def test_one_missed_look_does_not_delay_the_stopped_checks_notice() -> None:
    watch, _ = Watch().observe(Door.CHECKS_STOPPED, 1)
    watch, _ = watch.observe(Door.FAILED, CHECKS_GRACE - 30)
    watch, _ = watch.observe(Door.CHECKS_STOPPED, 1 + CHECKS_GRACE)
    assert watch.confirmed is Outcome.DOWN


@pytest.mark.parametrize(
    ("outcome", "details", "facts"),
    [
        (
            Outcome.DOWN,
            {"reason": "Fixture reason.", "title": "Add pickup dates"},
            ["2:00 AM ET", "Fixture reason.", "Add pickup dates."],
        ),
        (Outcome.HEALTHY, {"down_for": timedelta(minutes=31)}, ["31 minutes"]),
        (Outcome.STUCK, {"reason": "Fixture reason."}, ["2:00 AM ET", "Fixture reason."]),
        (Outcome.HEALTHY, {}, []),
    ],
)
def test_discord_posts_the_notice_facts_and_the_product_link(outcome: Outcome, details: dict[str, Any], facts: list[str]) -> None:
    at = datetime(2026, 7, 9, 6, tzinfo=UTC)
    link = "https://control.example.com/odoo/launchplane-home?product=23"
    with patch("launchplane.down_alert.HTTPSConnection") as connection:
        connection.return_value.getresponse.return_value.status = 204
        assert post_notice(WEBHOOK, "OPW", outcome, link=link, message=production_notice("OPW", outcome, at, at, **details))
        message, posted_link = json.loads(connection.return_value.request.call_args.args[2])["content"].split("\n")
    assert posted_link == link
    assert all(fact in message for fact in ["OPW", *facts])


def test_down_and_recovered_notices_differ() -> None:
    at = datetime(2026, 7, 9, 6, tzinfo=UTC)
    assert len({production_notice("OPW", outcome, at, at) for outcome in Outcome}) == len(Outcome)


def test_a_long_title_keeps_the_outage_reason_readable() -> None:
    at = datetime(2026, 7, 9, 6, tzinfo=UTC)
    title = "Add pickup dates " * 250
    notice = production_notice("OPW", Outcome.DOWN, at, at, reason="Fixture reason.", title=title)
    assert "Fixture reason." in notice
    assert notice.endswith("…")
    assert len(notice) < 500


def test_notice_uses_the_date_in_eastern_time() -> None:
    at = datetime(2026, 1, 1, 2, tzinfo=UTC)
    assert production_notice("Site", Outcome.DOWN, at, at + timedelta(hours=1)) == "Site is down since 9:00 PM ET."
    unread = production_notice("Site", Outcome.STUCK, at, at + timedelta(hours=1), reason="Needs you.")
    closed = production_notice("Site", Outcome.STUCK, at, at + timedelta(hours=1), reason="Needs you.", back_soon_since=at)
    assert "9:00 PM ET" in closed and closed.endswith("Needs you.") and closed != unread
    # The public page of a closed site can go down as well, and that is the news then.
    for outcome in (Outcome.DOWN, Outcome.HEALTHY):
        assert production_notice("Site", outcome, at, at, back_soon_since=at) == production_notice("Site", outcome, at, at)
    assert production_notice("Site", Outcome.DOWN, at, at + timedelta(hours=7)) == "Site is down since Dec 31, 2025 at 9:00 PM ET."


def test_discord_posts_without_a_link_when_no_origin_is_configured() -> None:
    with patch("launchplane.down_alert.HTTPSConnection") as connection:
        connection.return_value.getresponse.return_value.status = 204
        assert post_notice(WEBHOOK, "Site", Outcome.DOWN, link="")
        payload = json.loads(connection.return_value.request.call_args.args[2])
        assert "Site" in payload["content"]
        assert "http" not in payload["content"]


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
