from base64 import urlsafe_b64encode
from compression.zstd import compress
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha1
from io import BytesIO
from pathlib import Path
from shlex import join
from tarfile import open as open_tar
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

import requests

from launchplane import odoo
from launchplane.backup import BackupFacts
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostRefused
from launchplane.guest_backup import RELEASE_NOTES, GuestArchiveDamaged, GuestBackup
from launchplane.instance import data_volume_name, new_generation
from launchplane.steps import CloneDataSet, OverlayStep, RestoreDataSet
from launchplane.storage import OVERLAY_IMAGE

ORIGINAL = b"original"
ACCEPTED = b"accepted"
KEPT = b"kept" * 500_000
GONE = b"gone from production"
NEW = b"new since the last refresh"
PARTS = ("database", "files")


def in_pair(host: ContainerHost, name: str, command: str) -> bytes:
    return host.client.containers.run(
        OVERLAY_IMAGE,
        ["sh", "-ec", command],
        network_mode="none",
        remove=True,
        volumes={data_volume_name(name, part == "files"): {"bind": f"/{part}", "mode": "rw"} for part in PARTS},
    )


def create_pair(host: ContainerHost, facts: BackupFacts, name: str, *, source: str | None = None) -> None:
    for part in PARTS:
        host.create_data_set_volume(
            facts.product, facts.lane, name, part == "files", source, facts.generation, release_copy=source is not None
        )
    if source:
        volumes = tuple(data_volume_name(source, part == "files") for part in PARTS)
        host.clone_data_set(CloneDataSet(facts.product, facts.lane, source, name, facts.generation, volumes, release_copy=True))


def assert_pair(host: ContainerHost, name: str, marker: bytes) -> None:
    assert in_pair(host, name, "cat /database/marker /files/filestore/marker") == marker * len(PARTS)


def write_pair(host: ContainerHost, name: str, marker: bytes) -> None:
    in_pair(
        host,
        name,
        f"mkdir -p /files/filestore; printf %s {marker.decode()} > /database/marker; "
        f"printf %s {marker.decode()} > /files/filestore/marker",
    )


def archive_of(guest: GuestBackup, facts: BackupFacts) -> dict[str, object]:
    notes = RELEASE_NOTES + urlsafe_b64encode(facts.model_dump_json().encode()).decode()
    return {
        "vmid": guest.vmid,
        "volid": f"{guest.storage}:backup/ct/{guest.vmid}/fixture",
        "ctime": int(datetime.now(UTC).timestamp()),
        "size": 1024,
        "notes": notes,
        "verification": {"state": "ok"},
    }


def seal(host: ContainerHost, guest: GuestBackup, facts: BackupFacts, candidate: str) -> None:
    device = host.lane_storage().filesystem().partition("[")[0].rsplit("/", 1)[-1]
    config = {"rootfs": f"bed:{device},size=2G"}
    archived = f"rootfs: {config['rootfs']}\n"
    snapshot = f"lp-{facts.generation}"
    task = "UPID:bed-fixture:vzsnapshot"
    archive_path = f"{guest.node}/storage/{guest.storage}/content"
    responses: dict[str, object] = {
        f"{guest.guest}/config": config,
        f"{guest.node}/tasks": [],
        archive_path: [],
        f"{guest.node}/vzdump/extractconfig": archived,
        f"{guest.guest}/snapshot": [],
        f"{guest.node}/tasks/{quote(task, safe='')}/status": {
            "type": "vzsnapshot",
            "id": str(guest.vmid),
            "status": "stopped",
            "exitstatus": "OK",
        },
    }

    def reply(method: str, path: str, **fields: str | int) -> object:
        if (method, path) == ("POST", f"{guest.guest}/snapshot"):
            assert fields["snapname"] == snapshot
            responses[f"{path}/{snapshot}/config"] = config | {"description": fields["description"]}
            return task
        return responses[path]

    with patch.object(guest, "ask", side_effect=reply) as exchange:
        action = OverlayStep("seal", facts.data_set, candidate, facts)
        try:
            host.overlay_step(action)
        except ContainerHostRefused:
            assert host.lane_storage().overlay("state", facts.data_set, candidate).strip() == "mounted"
            assert f"{guest.guest}/snapshot/{snapshot}/config" not in responses
        else:
            raise AssertionError("The overlay was sealed without its release backup.")
        responses[archive_path] = [archive_of(guest, facts)]
        host.overlay_step(action)
    observed = {call.args[1] for call in exchange.call_args_list}
    assert {f"{guest.node}/vzdump/extractconfig", f"{guest.guest}/snapshot/{snapshot}/config"} <= observed


def stored(content: bytes) -> str:
    name = sha1(content, usedforsecurity=False).hexdigest()
    return f"files/filestore/odoo/{name[:2]}/{name}"


def archive_payload(*files: bytes) -> bytes:
    stream = BytesIO()
    with TemporaryDirectory() as staging, open_tar(fileobj=stream, mode="w") as archive:
        plain = Path(staging) / "plain"
        for relative, contents in (
            ("database/marker", ORIGINAL),
            ("files/filestore/marker", ORIGINAL),
            ("files/sessions/fixture", b"invented session"),
            *((stored(content), content) for content in files),
        ):
            path = plain / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
        archive.add(plain, arcname=plain.name)
    return compress(stream.getvalue())


def interrupt_neutralization(host: ContainerHost, name: str) -> None:
    recipe = odoo.Odoo.model_construct(addons_path=["/odoo/addons"])
    with patch.multiple(odoo, SERVER="sh", FILES_PATH="/files"):
        scrub = join(recipe.scrub)
    in_pair(
        host,
        name,
        f"""\
cd /tmp
mkdir /files/sessions
touch /files/sessions/unexpected
printf '%s\\n' 'kill -TERM "$PPID"' > neutralize
status=0
{scrub} || status=$?
test "$status" -eq 143
test -f /files/sessions/unexpected || {{
    echo 'Interrupted database neutralization scrubbed the files again.' >&2
    exit 1
}}
""",
    )


def refresh_of(guest: GuestBackup, facts: BackupFacts) -> RestoreDataSet:
    with patch.object(guest, "ask", return_value=[archive_of(guest, facts)]):
        [checked] = guest.restorable_archives(1)
    generation = new_generation()
    return RestoreDataSet(checked, facts.product, "testing", f"refresh-{generation}-1", generation, scrub_odoo_files=True)


def receive(host: ContainerHost, guest: GuestBackup, action: RestoreDataSet, payload: bytes, sharing: str | None = None) -> None:
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/octet-stream"
    response.raw = BytesIO(payload)
    listed = [archive_of(guest, action.snapshot.facts) | {"ctime": int(action.snapshot.created.timestamp())}]
    with (
        patch.object(guest, "ask", side_effect=[listed, [{"text": "root.mpxar.didx", "leaf": 0}]]),
        patch.object(guest.session, "get", return_value=response),
    ):
        host.restore_data_set(action, guest, sharing=sharing)


def stored_names(host: ContainerHost, name: str) -> list[str]:
    return in_pair(host, name, "cd / && find files/filestore/odoo -type f | sort").decode().split()


def refresh_again(host: ContainerHost, guest: GuestBackup, facts: BackupFacts, serving: str) -> None:
    host.lane_storage().save_preview(facts.model_copy(update={"lane": "testing", "data_set": serving}))
    action = refresh_of(guest, facts)
    payload = archive_payload(KEPT, NEW)
    restored = True
    try:
        try:
            receive(host, guest, action, payload[: len(payload) // 2], serving)
        except GuestArchiveDamaged:
            restored = host.lane_storage().restored_snapshot(action.data_set) is not None
        assert not restored, "A backup that stopped half way was restored."
        receive(host, guest, action, payload, serving)
        assert stored_names(host, action.data_set) == sorted(map(stored, (KEPT, NEW)))
        written = f"stat -c %Y /{stored(KEPT)}"
        assert in_pair(host, action.data_set, written) == in_pair(host, serving, written), "The unchanged file was written again."
    finally:
        host.discard_restores(facts.product, "testing", action.generation)


def restore(host: ContainerHost, guest: GuestBackup, facts: BackupFacts) -> None:
    action = refresh_of(guest, facts)
    generation, name = action.generation, action.data_set
    try:
        receive(host, guest, action, archive_payload(KEPT, GONE))
        [pair] = [pair for pair in host.read_for_move((facts.product, "testing")).data_sets if pair.data_set == name]
        assert pair.storage_ready and pair.testing_copy, pair
        assert len(pair.networks) == 1 and pair.networks[0].is_quiet
        assert host.lane_storage().restored_snapshot(name) == action.snapshot
        assert_pair(host, name, ORIGINAL)
        assert in_pair(host, name, "test ! -e /files/sessions") == b""
        interrupt_neutralization(host, name)
        assert_pair(host, name, ORIGINAL)
        refresh_again(host, guest, facts, name)
    finally:
        host.discard_restores(facts.product, "testing", generation)
    assert all(pair.data_set != name for pair in host.read_for_move((facts.product, "testing")).data_sets)


def exercise_storage(host: ContainerHost, guest: GuestBackup) -> None:
    product = f"bed-backup-{uuid4().hex[:10]}"
    original, refused, candidate = f"{product}-base", f"{product}-refused", f"{product}-copy"
    facts = BackupFacts(
        product=product,
        lane="production",
        data_set=original,
        generation=new_generation(),
        build="earlier",
        settings_revision="original",
        files=True,
        registration=1,
        release_build="candidate",
        release_settings="original",
    )
    host.guest_backup = guest
    try:
        create_pair(host, facts, original)
        write_pair(host, original, ORIGINAL)
        create_pair(host, facts, refused, source=original)
        write_pair(host, refused, ACCEPTED)
        assert_pair(host, refused, ACCEPTED)
        assert_pair(host, original, ORIGINAL)
        host.overlay_step(OverlayStep("discard", original, refused))
        assert host.lane_storage().overlay("state", original, refused).strip() == "absent"
        assert_pair(host, original, ORIGINAL)

        create_pair(host, facts, candidate, source=original)
        write_pair(host, candidate, ACCEPTED)
        seal(host, guest, facts, candidate)
        merge = OverlayStep("merge", original, candidate)
        host.overlay_step(merge)
        host.overlay_step(merge)
        assert_pair(host, original, ACCEPTED)
        restore(host, guest, facts)
    finally:
        pairs = [
            pair
            for pair in host.read_for_move((product, facts.lane)).data_sets
            if pair.product == product and pair.lane == facts.lane and pair.data_set in (original, refused, candidate)
        ]
        for pair in sorted(pairs, key=lambda item: item.copy_of is None):
            host.delete_data_set(pair)


def main() -> None:
    host = ContainerHost.from_environment()
    with closing(host.client), requests.Session() as session:
        exercise_storage(host, GuestBackup(session, "https://pve.example.invalid", "bed", "pbs", 250))


if __name__ == "__main__":
    main()
