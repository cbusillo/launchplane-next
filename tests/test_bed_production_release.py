import json
import os
import shlex
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import requests

from launchplane.odoo import CURRENT_SCHEMA
from tests.bed import odoo_shell, on_control, optional_bed_fixture, wait_for

URL = os.getenv("LAUNCHPLANE_RELEASE_WATCH", "")
pytestmark = optional_bed_fixture(not URL, reason="needs a production install with an isolated publisher and registry")
UNIT = "launchplane-production-release.service"
DEPLOY = "/opt/launchplane-odoo/deploy/odoo"
FIXTURE = "/opt/step43"
FAILED_RELEASES = ("failed-check", "failed-reader", "failed-worker")
INTERRUPTED_RELEASES = ("pending", "backup", "migration", "private")
PUBLIC_FAILURES = ("public-000", "public-502", "public-403")


def answer(change: str) -> dict[str, int | str]:
    return json.loads(on_control(f"cat {FIXTURE}/{change}.json"))


def publish(change: str, *, event: str = "push", stale: bool = False, qualified: bool = True, repair: bool = False) -> None:
    candidate = answer(change)
    revision = str(candidate["revision"])
    main = str(candidate.get("main", revision))
    candidate["event"] = event
    if stale:
        candidate["revision"] = serving()[0]
        candidate["attempt"] = 2
    response = shlex.quote(json.dumps(candidate))
    ref = f"git -C {FIXTURE}/source.git"
    marker = revision
    if qualified:
        collection = json.loads(Path(os.environ["LAUNCHPLANE_RELEASE_WATCH_COLLECTION"]).read_text())
        receipt = json.dumps(
            {
                "revision": revision,
                "run": "nightly-run-bedproof",
                "collection": collection,
                "passed": list(collection),
                "skipped": {},
            }
        )
        if repair:
            on_control(
                f"set -eu; cd {FIXTURE}; printf '%s' {response} > current.json; "
                f"git -C source.git update-ref refs/heads/main {main}; "
                f"bash source.git/tests/production_release_launcher {revision}",
                given=receipt,
                timeout=420,
            )
            return
        marker = on_control(
            f"blob=$({ref} hash-object -w --stdin) && "
            f"tree=$(printf '100644 blob %s\tbed-suite-pass\n' \"$blob\" | {ref} mktree) && "
            f"{ref} -c user.name=Proof -c user.email=proof@example.invalid commit-tree \"$tree\" -p {revision} -m 'Bed receipt'",
            given=receipt,
        ).strip()
    on_control(
        f"printf '%s' {response} > {FIXTURE}/answer.new && mv {FIXTURE}/answer.new {FIXTURE}/current.json && "
        f"printf 'update refs/heads/main %s\nupdate refs/heads/bed-suite-passed %s\n' {main} {marker} "
        f"| git -C {FIXTURE}/source.git update-ref --stdin"
    )
    age_fixture_lookup()


def age_fixture_lookup() -> None:
    on_control(f"touch -d '5 minutes ago' {DEPLOY}/offline-backups/public-lookup")


def retry_after_cut(change: str) -> None:
    if change not in ("pulled", *INTERRUPTED_RELEASES):
        return

    def cut_observed() -> bool:
        return on_control(f"cat {FIXTURE}/cut-hit 2>/dev/null || true").strip() == change

    wait_for(cut_observed, 350)
    age_fixture_lookup()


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
    assert front.status_code == 303 and front.headers["Location"] == "/authentik/login?redirect=/odoo/launchplane-home"
    if change:
        assert front.headers["X-Release-Proof"] == change
    write = session.post(URL + "/web/dataset/call_kw", json={}, timeout=10)
    assert write.status_code in (401, 403)


def release_status_refuses_marker(door: requests.Session, healthy: requests.Response) -> bool:
    url = URL + "/launchplane/release-status"
    browser_status = door.get(url, headers={"Accept": "text/html"}, timeout=10)
    if browser_status.text == healthy.text:
        return False
    status = door.get(url, timeout=10)
    assert status.status_code == browser_status.status_code == healthy.status_code == 200
    assert status.text == healthy.text
    return True


def seed_release_data() -> list[str]:
    original = serving()
    assert len(original) == 2 and original[0] == original[1]
    odoo_shell(
        """
if not env['ir.attachment'].search_count([('name', '=', 'step43-paired.bin')]):
    env['ir.attachment'].create({'name': 'step43-paired.bin', 'raw': b'paired control data', 'mimetype': 'application/octet-stream'})
env['ir.config_parameter'].set_str('step43.release-proof', 'original')
# An addon from the base image gained this column after the site was installed.
env.cr.execute('ALTER TABLE helpdesk_ticket_category DROP COLUMN IF EXISTS default_team_id')
env.cr.commit()
"""
    )
    return original


def assert_refuses_unqualified_release(door: requests.Session, original: list[str]) -> None:
    healthy = door.get(URL + "/launchplane/release-status", timeout=10)
    publish("good", qualified=False)
    wait_for(lambda: release_status_refuses_marker(door, healthy), 45)
    assert serving() == original and not release_result("good")
    for refusal in ("pull_request", "stale"):
        check = f"journalctl -u {UNIT} --grep='is not a push build of the selected main commit' -o cat | wc -l"
        previous_refusals = int(on_control(check))
        publish("good", event="pull_request" if refusal == "pull_request" else "push", stale=refusal == "stale")

        def refused(command: str = check, before: int = previous_refusals) -> bool:
            return int(on_control(command)) > before

        wait_for(refused, 45)
        assert serving() == original
        assert not release_result("good")


def run_candidate(door: requests.Session, change: str) -> str:
    try:
        if change not in (*FAILED_RELEASES, "good", "final"):
            on_control(f"rm -f {FIXTURE}/cut-hit && printf '%s' {change} > {FIXTURE}/cut")
        publish(change)
        retry_after_cut(change)
        if change in PUBLIC_FAILURES:
            wait_for(
                lambda: bool(on_control(f"test -e {DEPLOY}/private/release-status/needs-person && echo needs-person || true")), 175
            )
            seen = door.get(URL + "/launchplane/release-status", timeout=10)
            assert seen.status_code == 503 and "Release needs a person" in seen.text
            assert serving() == [str(answer(change)["revision"])] * 2
            assert not release_result(change)
            on_control(f"rm -f {FIXTURE}/cut")
        result_word = "rolled-back" if change in FAILED_RELEASES else "released"
        wait_for(lambda: f"production {result_word}" in release_result(change), 350)
        return release_result(change)
    finally:
        on_control(f"rm -f {FIXTURE}/cut")


def check_candidates(door: requests.Session, original: list[str], cases: tuple[str, ...]) -> None:
    expected = original
    previous_door = ""
    for change in cases:
        result = run_candidate(door, change)
        if change in INTERRUPTED_RELEASES:
            assert "production interrupted" in result
        if change not in FAILED_RELEASES:
            expected = [str(answer(change)["revision"])] * 2
            previous_door = change
        assert serving() == expected
        check_door(door, previous_door)
        current = on_control(f"cat {FIXTURE}/cut-hit 2>/dev/null || true").strip()
        if change not in (*FAILED_RELEASES, *PUBLIC_FAILURES, "good", "final"):
            assert current == change
        if change in ("migration", "reopened"):
            value = odoo_shell("print(env['ir.config_parameter'].get_str('step43.release-proof'))").strip()
            assert value == ("written-after-opening" if change == "reopened" else "original")
        assert "restore" not in on_control(f"test -e {DEPLOY}/offline-backups/pending && echo restore || true")


def check_release_data_and_backups() -> None:
    attachment = odoo_shell("print(env['ir.attachment'].search([('name','=','step43-paired.bin')], limit=1).raw.content.decode())")
    assert attachment.strip() == "paired control data"
    assert odoo_shell(f"{CURRENT_SCHEMA}print('current')").strip() == "current"
    archive_count = on_control(f"find {DEPLOY}/offline-backups -name control.zip").splitlines()
    assert len(archive_count) == 3
    assert not on_control(f"find {DEPLOY}/offline-backups -name control.zip.partial").strip()
    assert release_result("good")


def test_tip_release_keeps_data_and_recovers_before_activation(door: requests.Session) -> None:
    original = seed_release_data()
    assert_refuses_unqualified_release(door, original)
    check_candidates(door, original, ("failed-check", "good", "failed-reader", "failed-worker", "pulled", *INTERRUPTED_RELEASES))
    check_release_data_and_backups()


def repair_stopped_site(door: requests.Session) -> None:
    on_control(f"test -f {FIXTURE}/source.git/tests/production_release_launcher && cd {DEPLOY} && docker compose stop door odoo")
    assert door.get(URL + "/launchplane/release-status?revision=1", timeout=10).status_code >= 500
    subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_nightly_results.py", "-k", "launcher"], check=True)
    publish("good", repair=True)
    wait_for(lambda: "production released" in release_result("good"), 60)
    assert serving() == [str(answer("good")["revision"])] * 2
    check_door(door, "good")
    assert odoo_shell("print(env['ir.config_parameter'].get_str('step43.release-proof'))").strip() == "original"


def check_repair_refusals() -> None:
    stack = f"cd {DEPLOY} && docker compose"
    before = on_control(f"{stack} ps -aq | sort")
    timer = UNIT.removesuffix(".service") + ".timer"
    on_control(f"systemctl stop {timer}")
    try:
        publish("failed-check")
        on_control(f"systemctl start {UNIT}", timeout=60)
        assert not release_result("failed-check")
        assert on_control(f"{stack} ps -aq | sort") == before
        on_control(f"{stack} pause db")
        try:
            publish("activating")
            on_control(f"systemctl start {UNIT}", timeout=90)
            assert not release_result("activating")
            on_control(f"cd {DEPLOY} && test ! -e offline-backups/pending && test ! -e offline-backups/activating")
            assert on_control(f"{stack} ps -aq | sort") == before
        finally:
            on_control(f"{stack} unpause db")
    finally:
        publish("good")
        on_control(f"systemctl start {timer}")


def test_tip_release_keeps_data_and_recovers_during_activation(door: requests.Session) -> None:
    seed_release_data()
    repair_stopped_site(door)
    check_repair_refusals()
    check_candidates(door, serving(), ("activating", *PUBLIC_FAILURES, "reopened", "final"))


def test_final_release_keeps_the_attachment_and_recent_backups() -> None:
    check_release_data_and_backups()


def test_release_retries_the_same_revision_after_the_backup_releases_its_lock() -> None:
    candidate = "lock-held"
    before = serving()
    start = on_control("date +%s").strip()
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
