import json
import os
import shlex
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
import requests

from launchplane.host_backup import BackupStatus
from tests.bed import odoo_shell, on_control, wait_for

URL = os.getenv("LAUNCHPLANE_RELEASE_WATCH", "")
pytestmark = pytest.mark.skipif(not URL, reason="needs a production install with an isolated publisher and registry")
UNIT = "launchplane-production-release.service"
DEPLOY = "/opt/launchplane-odoo/deploy/odoo"
FIXTURE = "/opt/step43"
PUBLICATION = f"{DEPLOY}/private/host-backups/step64-proof.json"


@pytest.fixture(scope="module", autouse=True)
def control_backup_publication() -> Iterator[None]:
    on_control(f"test -d {FIXTURE}/source.git && test -f {DEPLOY}/.env && test ! -e {PUBLICATION}")
    subject = on_control(f"sed -n 's/^LAUNCHPLANE_CONTROL_DATASET=//p' {DEPLOY}/.env").strip()
    if not subject:
        subject = "fixture/control"
        on_control(
            f"sed -i '/^LAUNCHPLANE_CONTROL_DATASET=/d' {DEPLOY}/.env && "
            f"printf '\\nLAUNCHPLANE_CONTROL_DATASET=%s\\n' {shlex.quote(subject)} >> {DEPLOY}/.env"
        )
    assert subject == "fixture/control", "The production release watch requires an invented control dataset."
    now = datetime.now(UTC)
    report = BackupStatus(
        subject=subject,
        checked_at=now - timedelta(seconds=10),
        valid_until=now + timedelta(hours=2),
        newest_at=now - timedelta(minutes=1),
        max_age_seconds=7200,
    )
    on_control(
        f"install -d -m 0755 {DEPLOY}/private/host-backups && umask 022 && cat > {PUBLICATION}.new && "
        f"mv {PUBLICATION}.new {PUBLICATION}",
        given=report.model_dump_json(),
    )
    try:
        yield
    finally:
        on_control(f"rm -f {PUBLICATION}")


def answer(change: str) -> dict[str, int | str]:
    return json.loads(on_control(f"cat {FIXTURE}/{change}.json"))


def publish(change: str, *, event: str = "push", stale: bool = False) -> None:
    candidate = answer(change)
    revision = str(candidate["revision"])
    main = str(candidate.get("main", revision))
    candidate["event"] = event
    if stale:
        candidate["revision"] = serving()[0]
        candidate["attempt"] = 2
    response = shlex.quote(json.dumps(candidate))
    on_control(
        f"printf '%s' {response} > {FIXTURE}/answer.new && mv {FIXTURE}/answer.new {FIXTURE}/current.json && "
        f"printf 'update refs/heads/main %s\nupdate refs/heads/bed-suite-passed %s\n' {main} {revision} "
        f"| git -C {FIXTURE}/source.git update-ref --stdin && "
        f"touch -d '5 minutes ago' {DEPLOY}/offline-backups/public-lookup"
    )


def serving() -> list[str]:
    return on_control(
        f"cd {DEPLOY} && for role in odoo worker; do "
        'name=$(docker compose ps -q "$role"); test -n "$name" || continue; '
        """docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$name"; done"""
    ).splitlines()


def release_result(change: str) -> str:
    revision = answer(change)["revision"]
    return on_control(
        f"cd {DEPLOY} && test ! -f offline-backups/pending && test ! -f offline-backups/activating && "
        f"grep -hF {revision} offline-backups/upgrade-*/production-result 2>/dev/null || true"
    ).strip()


@pytest.fixture
def door() -> Iterator[requests.Session]:
    with requests.Session() as session:
        session.verify = os.environ["LAUNCHPLANE_RELEASE_WATCH_CA"]
        yield session


def check_door(session: requests.Session, change: str) -> None:
    front = session.get(URL, headers={"Accept": "text/html"}, allow_redirects=False, timeout=10)
    destination = "/authentik/login?redirect=/odoo/launchplane-home" if change else "/authentik/login"
    assert front.status_code == 303 and front.headers["Location"] == destination
    if change:
        assert front.headers["X-Release-Proof"] == change
    write = session.post(URL + "/web/dataset/call_kw", json={}, timeout=10)
    assert write.status_code in (401, 403)


def test_tip_release_keeps_data_and_recovers_after_every_interruption(door: requests.Session) -> None:
    original = serving()
    assert len(original) == 2 and original[0] == original[1]
    odoo_shell(
        """
if not env['ir.attachment'].search_count([('name', '=', 'step43-paired.bin')]):
    env['ir.attachment'].create({'name': 'step43-paired.bin', 'raw': b'paired control data', 'mimetype': 'application/octet-stream'})
env['ir.config_parameter'].set_str('step43.release-proof', 'original')
env.cr.commit()
"""
    )
    for refusal in ("pull_request", "stale"):
        check = f"journalctl -u {UNIT} --grep='is not a push build of the selected main commit' -o cat | wc -l"
        previous_refusals = int(on_control(check))
        publish("good", event="pull_request" if refusal == "pull_request" else "push", stale=refusal == "stale")

        def refused(command: str = check, before: int = previous_refusals) -> bool:
            return int(on_control(command)) > before

        wait_for(refused, 45)
        assert serving() == original
        assert not release_result("good")

    expected = original
    previous_door = ""
    failures = ("failed-check", "failed-reader", "failed-worker")
    interrupted = ("pending", "backup", "migration", "private")
    public_failures = ("public-000", "public-502", "public-403")
    cases = (
        "failed-check",
        "good",
        "failed-reader",
        "failed-worker",
        "pulled",
        *interrupted,
        "activating",
        *public_failures,
        "reopened",
        "final",
    )
    selected_cases = os.getenv("LAUNCHPLANE_RELEASE_WATCH_CASES")
    for change in selected_cases.split(",") if selected_cases else cases:
        if change not in (*failures, "good", "final"):
            on_control(f"rm -f {FIXTURE}/cut-hit && printf '%s' {change} > {FIXTURE}/cut")
        publish(change)
        if change in public_failures:
            wait_for(
                lambda: bool(on_control(f"test -e {DEPLOY}/private/release-status/needs-person && echo needs-person || true")), 175
            )
            seen = door.get(URL + "/launchplane/release-status", timeout=10)
            assert seen.status_code == 503 and "Release needs a person" in seen.text
            assert serving() == [str(answer(change)["revision"])] * 2
            assert not release_result(change)
            on_control(f"rm {FIXTURE}/cut")
        result_word = "rolled-back" if change in failures else "released"
        wait_for(lambda selected=change, word=result_word: f"production {word}" in release_result(selected), 350)
        result = release_result(change)
        if change in interrupted:
            assert "production interrupted" in result
        if change not in failures:
            expected = [str(answer(change)["revision"])] * 2
            previous_door = change
        assert serving() == expected
        check_door(door, previous_door)
        current = on_control(f"cat {FIXTURE}/cut-hit 2>/dev/null || true").strip()
        if change not in (*failures, *public_failures, "good", "final"):
            assert current == change
        if change in ("migration", "reopened"):
            value = odoo_shell("print(env['ir.config_parameter'].get_str('step43.release-proof'))").strip()
            assert value == ("written-after-opening" if change == "reopened" else "original")
        assert "restore" not in on_control(f"test -e {DEPLOY}/offline-backups/pending && echo restore || true")


def test_final_release_keeps_the_attachment_and_recent_backups() -> None:
    attachment = odoo_shell("print(env['ir.attachment'].search([('name','=','step43-paired.bin')], limit=1).raw.content.decode())")
    assert attachment.strip() == "paired control data"
    archive_count = on_control(f"find {DEPLOY}/offline-backups -name control.zip").splitlines()
    assert len(archive_count) == 3
    assert not on_control(f"find {DEPLOY}/offline-backups -name control.zip.partial").strip()
    assert release_result("good")


def test_release_retries_the_same_revision_after_the_backup_releases_its_lock() -> None:
    candidate = "lock-held"
    before = serving()
    start = on_control("date +%s").strip()
    on_control(f"mv {PUBLICATION} {PUBLICATION}.held")
    try:
        publish(candidate)
        wait_for(
            lambda: (
                "Waiting for current host backup status for production."
                in on_control(f"journalctl -u {UNIT} --since=@{start} -o cat")
            ),
            60,
        )
        assert serving() == before
        assert not release_result(candidate)
        on_control(f"test ! -e {DEPLOY}/offline-backups/preflight-refused")
    finally:
        on_control(f"mv {PUBLICATION}.held {PUBLICATION}")
    on_control(
        f"systemd-run --unit=step43-backup-lock --working-directory={DEPLOY} {DEPLOY}/upgrade-offline --guard "
        f"/bin/sh -c 'touch {FIXTURE}/backup-locked; exec sleep 90'"
    )
    try:
        wait_for(lambda: bool(on_control(f"test ! -e {FIXTURE}/backup-locked || echo locked")), 20)
        publish(candidate)
        wait_for(lambda: "Waiting for the control-data lock." in on_control(f"journalctl -u {UNIT} --since=@{start} -o cat"), 60)
        assert serving() == before
        on_control(f"test ! -e {DEPLOY}/offline-backups/preflight-refused")
        assert not release_result(candidate)
    finally:
        on_control(f"systemctl stop step43-backup-lock; rm -f {FIXTURE}/backup-locked")
    wait_for(lambda: "production released" in release_result(candidate), 240)
    assert serving() == [str(answer(candidate)["revision"])] * 2


def test_a_public_digest_with_wrong_attempt_labels_waits_under_the_lookup_limit() -> None:
    candidate = "wrong-attempt"
    before = serving()
    start = on_control("date +%s").strip()
    source = answer(candidate)
    publish(candidate)
    release_log = f"journalctl -u {UNIT} --since=@{start} -o cat"
    wait_for(lambda: "labels do not match" in on_control(release_log), 45)
    queries = shlex.quote(f"head_sha={source['revision']}|/runs/{source['run']}/attempts/")
    request_count = f"journalctl -u step43-publisher --since=@{start} -o cat | grep -E {queries} | wc -l"
    assert int(on_control(request_count)) == 2
    finished = "Finished launchplane-production-release.service"
    prior_ticks = on_control(release_log).count(finished)
    wait_for(lambda: on_control(release_log).count(finished) > prior_ticks, 45)
    assert int(on_control(request_count)) == 2
    assert serving() == before
    assert not release_result(candidate)
