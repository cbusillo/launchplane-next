import json
import os
import shlex
import subprocess
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from socket import socket
from typing import Any
from uuid import uuid4

import pytest
import requests
from docker import DockerClient
from docker.models.containers import Container
from docker.tls import TLSConfig

from launchplane.backup import BackupFacts
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, ReplicaDamaged
from launchplane.host_backup import BackupStatus
from launchplane.instance import new_generation
from launchplane.judge import Kind
from launchplane.odoo import MODEL_CREDENTIALS
from launchplane.proxy import INSTANCE_HEADER
from launchplane.replication import BackupHost, Frames, ReplicaBase, replicate, run_in_helper
from launchplane.storage import Storage
from launchplane.test_settings import CREDENTIAL
from launchplane.zfs_clone import BACKUP
from tests.backup_fixture import MISSING_PAIR, PORT
from tests.bed import (
    LAUNCHPLANE_URL,
    SCRATCH_ADDRESS,
    SCRATCH_SHELL,
    UnexpectedAnswer,
    ask,
    ask_and_wait,
    cancel_fixture_request,
    hold,
    holds,
    kill_launchplane,
    let_go,
    odoo_directory,
    odoo_shell,
    on_control,
    on_scratch,
    read_product_running,
    request_ended,
    request_loop,
    retire,
    unfinished_requests,
    visitor_address,
    wait_for,
)
from tests.test_bed_odoo_executor import armed_for_address, point_reached

REPLICA_ADDRESS = os.getenv("LAUNCHPLANE_REPLICA_ADDRESS")
pytestmark = pytest.mark.skipif(not LAUNCHPLANE_URL, reason="requires a test bed")


@pytest.fixture(autouse=True, scope="module")
def require_backup_fixture() -> None:
    if not all(
        os.getenv(name)
        for name in (
            "LAUNCHPLANE_REPLICA_ADDRESS",
            "LAUNCHPLANE_REPLICA_STORAGE_DATASET",
            "LAUNCHPLANE_REPLICA_SCRATCH_SHELL",
            "LAUNCHPLANE_BACKUP_FIXTURE_DIR",
            "LAUNCHPLANE_BACKUP_PRIMARY_CA",
            "LAUNCHPLANE_BACKUP_PEER_CA",
        )
    ):
        pytest.fail(MISSING_PAIR)
    credentials = Path(os.environ["LAUNCHPLANE_BACKUP_FIXTURE_DIR"])
    if not all(
        path.is_file()
        for path in (
            credentials / "cert.pem",
            credentials / "key.pem",
            Path(os.environ["LAUNCHPLANE_BACKUP_PRIMARY_CA"]),
            Path(os.environ["LAUNCHPLANE_BACKUP_PEER_CA"]),
        )
    ):
        pytest.fail(MISSING_PAIR)
    if not os.getenv("LAUNCHPLANE_BACKUP_ODOO_IMAGE"):
        pytest.fail("Set up the pinned Odoo image on the assigned backup beds.")


REFRESH_SECONDS = 300

REFRESH_FIXTURE = """
from base64 import b64encode
from contextlib import closing
from hashlib import sha256

from odoo.addons.launchplane.backup_work import ProductionStorage
from launchplane.container_host import ContainerHost
from odoo.addons.launchplane.description import product_description

from launchplane.act import Lanes
from launchplane.instance import LaneBuild, new_generation
from launchplane.proxy import TraefikProxy
from launchplane.telling import Witness

name, image = {name!r}, {image!r}
description = {{
    "health_path": "/web/login",
    "database": {{"image": "postgres:18-alpine"}},
    "odoo": {{
        "repository": "fixtures/backup",
        "workflow": "build.yml",
        "image": image.split("@")[0],
        "addons_path": ["/odoo/odoo/addons", "/odoo/addons"],
        "modules": ["website", "auth_oauth", "auth_totp", "iap"],
        "attachment": "backup-attachment",
        "sha256": sha256(b"invented backup attachment").hexdigest(),
        "first_start": {{"attachment": b64encode(b"invented backup attachment").decode()}},
        "testing": {{
            "parameters": {{"fixture.endpoint": ["https://fixture.test/"]}},
            "credentials": {{"fixture.api_token": ["invented"]}},
            "jobs": ["base.autovacuum_job"],
            "safe_fields": {{"x_fixture.integration": ["x_public_key_label"]}},
            "anonymize": {{"res.partner": {{"email": "fixture-{{id}}@example.invalid"}}}},
        }},
    }},
}}
admin = env.ref("base.user_admin")
product = env["launchplane.product"].search([("name", "=", name)])
target = ContainerHost.from_environment()
source = ProductionStorage.configured()
assert source is not None
with closing(target.client), source.open(target) as sender:
    places = (("production", sender), ("testing", target)) if {start!r} else (
        ("preview-38", target), ("testing", target), ("production", sender),
    )
    for lane, host in places:
        proxy = source.proxy(host) if lane == "production" else TraefikProxy(host)
        if {start!r}:
            if not product:
                product = env["launchplane.product"].create({{
                    "name": name, "description": description, "client_id": admin.partner_id.id, "responsible_id": admin.id,
                    "backup_binding": name,
                }})
                env.cr.commit()
            generation = new_generation()
            moves = Lanes(host, proxy, lambda _: product_description(description))
            result = moves.move(LaneBuild(product=name, lane=lane, build=image, published=True), generation, 1,
                                Witness(generation=generation, attempt=1))
            assert result.outcome == "switched", result
            env["launchplane.request"].create({{
                "product_id": product.id, "product": name, "lane": lane, "work": "moving",
                "generation": generation, "stands": "done",
                "accepted_description": description if lane == "production" else False,
            }})
            env.cr.commit()
            print(lane, result.data_set)
            if lane == "production":
                print("backup_subject", host.lane_storage().name(result.data_set))
                code = '''
record = env["res.partner"].create({{"name": "Step 38 invented customer", "email": "copied@example.invalid"}})
from datetime import datetime, timedelta
admin = env.ref("base.user_admin")
admin.password = "invented bed-only password"
provider = env["auth.oauth.provider"].create({{
    "name": "Invented sign-in", "body": "Sign in", "enabled": True,
    "auth_endpoint": "https://auth.example.invalid/authorize",
    "validation_endpoint": "https://auth.example.invalid/validate",
}})
admin.sudo().write({{"oauth_provider_id": provider.id, "oauth_uid": "fixture", "oauth_access_token": "invented live OAuth token"}})
env["ir.config_parameter"].set_str("auth_signup.invitation_scope", "b2c")
expiry = datetime.now() + timedelta(days=1)
env["res.users.apikeys"].with_user(admin)._generate("rpc", "invented API key", expiry)
env["auth_totp.device"].with_user(admin)._generate("totp", "invented device", expiry)
totp = env["res.users"].create({{"name": "Invented TOTP user", "login": "step38-otp"}})
env.cr.execute("UPDATE res_users SET totp_secret = %s WHERE id = %s", ("JBSWY3DPEHPK3PXP", totp.id))
service = env["iap.service"].create({{
    "technical_name": "step38_invented", "name": "Invented", "description": "Fixture service", "unit_name": "credit",
    "integer_balance": True,
}})
env["iap.account"].create({{"service_id": service.id}})
attachment = env["ir.attachment"].search([("name", "=", "backup-attachment")])
attachment.write({{"res_model": record._name, "res_id": record.id, "public": True}})
integration = env["ir.model"].create({{"name": "Invented integration", "model": "x_fixture.integration"}})
env["ir.model.fields"].create({{
    "model_id": integration.id, "name": "x_api_token", "field_description": "API token", "ttype": "char",
}})
env["ir.model.fields"].create({{
    "model_id": integration.id, "name": "x_public_key_label", "field_description": "Public key label", "ttype": "char",
}})
env[integration.model].create({{"x_api_token": "invented copied token", "x_public_key_label": "Public identifier"}})
env["mail.guest"].create([
    {{"name": "Copied chat guest 1", "access_token": "invented guest token 1"}},
    {{"name": "Copied chat guest 2", "access_token": "invented guest token 2"}},
])
env.ref("base.autovacuum_job").nextcall = "2001-01-01 00:00:00"
env.cr.commit()
print(f"attachment {{attachment.id}}")
'''
                command = ["sh", "-ec", "exec /odoo/odoo-bin shell --no-http --log-level=error <<'ODOO'\\n" + code + "\\nODOO"]
                seeded = host.run_in(result.container_receiving_visitors, command)
                assert seeded.succeeded, seeded.output
                print(seeded.output.strip())
        elif product:
            moves = Lanes(host, proxy, lambda _: product_description(description))
            generation = new_generation()
            witness = Witness(generation=generation, attempt=1)
            moves.retire(name, lane, witness=witness)
            storage = host.lane_storage()
            captures = [
                entry for entry in storage.backups(name)
                if entry.facts.registration == product.id and lane != "preview-38"
            ]
            for entry in captures:
                storage.run("zfs", "destroy", "-d", entry.name)
            pairs = host.read((name, lane)).data_sets
            for pair in sorted(pairs, key=lambda item: item.copy_of is None):
                moves.retire(name, lane, pair.data_set, witness)
            for pair in storage.inventory().values():
                if pair.owner == f"{{name}}/{{lane}}" and "@" not in pair.name and pair.origin != "-":
                    storage.run("zfs", "destroy", "-r", pair.name)
            for replica in {{entry.name.split("@")[0] for entry in captures if entry.received}}:
                storage.run("zfs", "destroy", replica)
if product and not {start!r}:
    domain = [("product_id", "=", product.id)]
    requests = env["launchplane.request"].search(domain)
    requests.filtered("release_review_id").write({{"release_review_id": False}})
    env["launchplane.release.review"].search(domain).unlink()
    requests.unlink()
    env["launchplane.backup"].search(domain).unlink()
    env["launchplane.lane.registration"].search(domain).unlink()
    team = product.team_id
    product.unlink()
    team.unlink()
env.cr.commit()
"""

INVITATION_REFRESH = """
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

from launchplane.container_host import ContainerHost
from odoo.addons.launchplane.self_move import BedLanes

from launchplane.act import RefreshWaiting
from launchplane.proxy import TraefikProxy

product = env["launchplane.product"].search([("name", "=", {product!r})])
build = {image!r}
host = ContainerHost.from_environment()
with closing(host.client):
    store = paired_store(host)
    lanes = BedLanes(host, TraefikProxy(host), store)
    now = datetime.now(UTC)
    before = lanes.invitation_backup(product.name, build, now)
    try:
        lanes.invitation_backup(product.name, build, now + timedelta(hours=25))
    except RefreshWaiting:
        env.cr.rollback()
        refresh = env["launchplane.request"].search(
            [("product_id", "=", product.id), ("lane", "=", "testing"), ("work", "=", "refreshing")],
            order="id desc", limit=1,
        )
        assert refresh.build == build
        print(json.dumps([refresh.id, before.snapshot.guid]))
    else:
        raise AssertionError("An old snapshot allowed an invitation.")
"""

ACCEPTED_RELEASE_FIXTURE = """
def queue_accepted_fixture(env, product, proof, description, store):
    requests = env["launchplane.request"]
    def completed(lane):
        return requests.search(
            [("product_id", "=", product.id), ("lane", "=", lane), ("stands", "=", "done"),
             ("work", "in", ["moving", "refreshing"])], order="id desc", limit=1,
        ).ensure_one()
    accepted = store.accepted_values(env, proof, description)
    review = env["launchplane.release.review"].create(dict(
        product_id=product.id, client_id=product.client_id.id, testing_id=completed("testing").id,
        baseline_id=completed("production").id, backup_id=accepted["accepted_backup_id"],
        build=proof.build, baseline=proof.build, changes="Invented same-build release fault fixture",
        invited_at=accepted["invited_at"],
    ))
    actor = env["res.users"].search([("partner_id", "=", product.client_id.id)], limit=1).ensure_one()
    review._save_decision(actor.id, "accept", "")
    return requests.create(accepted | dict(
        product=product.name, product_id=product.id, lane="production", work="moving", build=proof.build,
        release_review_id=review.id, asked_by_id=actor.id,
    ))
"""

QUEUE_RELEASE = """
import json
from contextlib import closing
from datetime import UTC, datetime

from launchplane.container_host import ContainerHost
from odoo.addons.launchplane.self_move import BedLanes
from launchplane.proxy import TraefikProxy

product = env["launchplane.product"].search([("name", "=", {product!r})])
build = {image!r}
host = ContainerHost.from_environment()
with closing(host.client):
    store = paired_store(host)
    lanes = BedLanes(host, TraefikProxy(host), store)
    proof = lanes.invitation_backup(product.name, build, datetime.now(UTC))
    assert proof.snapshot.guid != {old_guid!r}
    description = store.product(product.name)
    moved_database = description.database.model_copy(update={{"address": "replacement-database"}})
    description = description.model_copy(update={{"database": moved_database}})
    if {fail!r}:
        odoo = description.odoo.model_copy(update={{"first_start": None, "sha256": "0" * 64}})
        description = description.model_copy(update={{"odoo": odoo}})
    values = {{"product": product.name, "product_id": product.id, "build": build, "work": "moving"}}
    release = queue_accepted_fixture(env, product, proof, description, store)
    preview = None
    if not {fail!r}:
        previous = env["launchplane.request"].search([("product_id", "=", product.id), ("lane", "=", "preview-38")], limit=1)
        if not previous:
            lane = env["launchplane.lane.registration"].create({{"product_id": product.id, "name": "preview-38"}})
            previous = env["launchplane.request"].create(values | {{"lane": lane.name, "lane_id": lane.id, "run": "1"}})
        preview = previous.id
    env.cr.commit()
    print(json.dumps([preview, release.id, proof.snapshot.facts.generation]))
"""

CHECK_DESTINATION = """
from contextlib import closing

from odoo.addons.launchplane.backup_work import ProductionStorage
from launchplane.container_host import ContainerHost

root = ContainerHost.from_environment()
source = ProductionStorage.configured()
assert source is not None
with closing(root.client), source.open(root) as host:
    snapshot = next(
        entry for entry in host.lane_storage().backups({product!r})
        if entry.facts.generation == {generation!r}
    )
    assert snapshot.facts.data_set == {original!r} and snapshot.facts.release_build == {image!r}
    assert not any(snapshot.matches(replica) for replica in root.lane_storage().backups({product!r}))
    if {switched!r}:
        answer = host.run_in({container!r}, ["printenv", "PGHOST"])
        assert answer.succeeded and answer.output.strip() == "replacement-database"
"""

DAMAGE_REPLICAS = """
import json
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import patch

from launchplane.container_host import ContainerHost
from odoo.addons.launchplane.self_move import BedLanes
from launchplane.proxy import TraefikProxy

row = env['launchplane.product'].search([('name', '=', {product!r})])
host = ContainerHost.from_environment()
with closing(host.client):
    store = paired_store(host)
    proof = BedLanes(host, TraefikProxy(host), store).invitation_backup(row.name, {image!r}, datetime.now(UTC))
    storage = host.lane_storage()
    renamed = []
    try:
        assert any(replica.name != proof.snapshot.name for replica in storage.replicas(row.name, row.id))
        damaged = proof.snapshot.name + '-watch-damaged'
        storage.run('zfs', 'rename', proof.snapshot.name, damaged)
        renamed.append((damaged, proof.snapshot.name))
        with patch("odoo.addons.launchplane.inventory.visible_products", return_value={{row.id}}):
            lane = env['launchplane.lane'].search([('product_id', '=', row.id), ('lane', '=', 'testing')]).ensure_one()
            assert lane.backup_status == 'Backup overdue' and lane.last_backup
        request = queue_accepted_fixture(env, row, proof, store.product(row.name), store)
        env.cr.commit()
        print(json.dumps([request.id, renamed]))
    except BaseException:
        for damaged, original in renamed:
            storage.run('zfs', 'rename', damaged, original)
        raise
"""

REPAIR_REPLICAS = """
from contextlib import closing
from launchplane.container_host import ContainerHost

host = ContainerHost.from_environment()
with closing(host.client):
    storage = host.lane_storage()
    for damaged, original in {renamed!r}:
        storage.run('zfs', 'rename', damaged, original)
"""


def on_bed(shell: list[str], *command: str) -> bytes:
    return subprocess.check_output([*shell, shlex.join(command)])  # noqa: S603


@contextmanager
def connect(address: str, root: str, ca: str) -> Generator[BackupHost]:
    path = Path(os.environ["LAUNCHPLANE_BACKUP_FIXTURE_DIR"])
    endpoint = f"tcp://{address}:{PORT}"
    tls = TLSConfig(client_cert=(str(path / "cert.pem"), str(path / "key.pem")), ca_cert=ca, verify=True)
    with closing(DockerClient(base_url=endpoint, tls=tls, version="1.47", timeout=5)) as client:
        yield BackupHost(client, endpoint, Storage.on(client, endpoint, root))


def cleanup(host: BackupHost, *data_sets: str) -> None:
    for name in data_sets:
        if (dataset := host.storage.name(name)) in host.storage.inventory():
            host.storage.run("zfs", "destroy", "-r", dataset)


def test_incremental_backup_replays_an_interruption_and_refuses_a_damaged_base(monkeypatch: pytest.MonkeyPatch) -> None:
    with (
        connect(SCRATCH_ADDRESS, os.environ["LAUNCHPLANE_STORAGE_DATASET"], os.environ["LAUNCHPLANE_BACKUP_PRIMARY_CA"]) as source,
        connect(
            os.environ["LAUNCHPLANE_REPLICA_ADDRESS"],
            os.environ["LAUNCHPLANE_REPLICA_STORAGE_DATASET"],
            os.environ["LAUNCHPLANE_BACKUP_PEER_CA"],
        ) as target,
    ):
        pair = f"backup-proof-{uuid4().hex[:12]}"
        replica, restored = f"{pair}-replica", f"{pair}-restored"
        remake = f"{pair}-full"
        abandoned = f"{pair}-abandoned"
        try:
            for part in ("database", "files"):
                source.storage.volume_options(pair, "production", pair, part, fresh=True)
            path = source.storage.directory(pair)
            on_bed(
                SCRATCH_SHELL, "dd", "if=/dev/urandom", f"of={path / 'files' / 'padding'}", "bs=1024", "count=1024", "status=none"
            )
            seed_facts = BackupFacts(
                product=pair,
                lane="production",
                data_set=pair,
                generation=new_generation(),
                build="invented-first-build",
                settings_revision="first",
                files=True,
            )
            base = source.storage.capture(seed_facts)
            assert source.storage.capture(seed_facts) == base
            with monkeypatch.context() as patched:
                patched.setattr("launchplane.replication.copy_stream", interrupt_stream)
                with pytest.raises(ContainerHostError, match="did not complete"):
                    replicate(source, target, base, replica)
            destination = target.storage.name(replica)
            assert f"{destination}@{seed_facts.generation}" not in target.storage.inventory()
            assert target.storage.run("zfs", "get", "-H", "-o", "value", "receive_resume_token", destination).strip() != "-"
            full_size = replicate(source, target, base, replica).bytes_sent
            base_replica = target.storage.read_backup(f"{target.storage.name(replica)}@{seed_facts.generation}")
            on_bed(SCRATCH_SHELL, "touch", str(path / "database" / "record"), str(path / "files" / "attachment"))

            next_facts = seed_facts.model_copy(
                update={"generation": new_generation(), "build": "invented-second-build", "settings_revision": "second"}
            )
            newest = source.storage.capture(next_facts)
            older = ReplicaBase(base, base_replica)

            def reported_error(helper: Container, address: str, *args: str) -> str:
                result = run_in_helper(helper, address, *args)
                if address == target.address and args[:2] == ("zpool", "status"):
                    status = json.loads(result)
                    pool = status["pools"][args[-1]]
                    pool.update(error_count=1, errlist=[f"{base_replica.name}:<0x42>"])
                    return json.dumps(status)
                return result

            with monkeypatch.context() as patched:
                patched.setattr("launchplane.replication.run_in_helper", reported_error)
                with pytest.raises(ReplicaDamaged, match="ZFS reports data errors"):
                    replicate(source, target, newest, replica, base=older)
            assert target.storage.read_backup(base_replica.name) == base_replica
            assert all(copy.guid != newest.guid for copy in target.storage.backups(pair))
            assert 0 < replicate(source, target, newest, replica, base=older).bytes_sent < full_size
            assert replicate(source, target, newest, replica, base=older).bytes_sent == 0
            recovered = target.storage.read_backup(f"{target.storage.name(replica)}@{next_facts.generation}")
            assert newest.matches(recovered)

            generation = new_generation()
            interrupted = replace(target.storage, run=drop_clone_reply(target.storage))
            with pytest.raises(ContainerHostError, match="restore reply"):
                interrupted.restore(recovered, "testing", restored, generation)
            target.storage.restore(recovered, "testing", restored, generation)
            target_shell = shlex.split(os.environ["LAUNCHPLANE_REPLICA_SCRATCH_SHELL"])
            for witness in ("database/record", "files/attachment"):
                on_bed(target_shell, "test", "-f", str(target.storage.directory(restored) / witness))
            damaged = recovered.facts.model_copy(update={"settings_revision": "damaged metadata"})
            target.storage.run("zfs", "set", f"{BACKUP}={damaged.model_dump_json()}", recovered.name)
            after = source.storage.capture(next_facts.model_copy(update={"generation": new_generation()}))
            with pytest.raises(ContainerHostRefused, match="base could not be verified"):
                replicate(source, target, after, replica, base=ReplicaBase(newest, recovered))
            assert replicate(source, target, after, remake).bytes_sent > 0
            assert after.matches(target.storage.read_backup(f"{target.storage.name(remake)}@{after.facts.generation}"))
            gone = source.storage.capture(next_facts.model_copy(update={"generation": new_generation()}))
            with monkeypatch.context() as patched:
                patched.setattr("launchplane.replication.copy_stream", interrupt_stream)
                with pytest.raises(ContainerHostError, match="did not complete"):
                    replicate(source, target, gone, abandoned)
            assert target.storage.name(abandoned) in target.storage.inventory()
            source.storage.run("zfs", "destroy", gone.name)
            with pytest.raises(ContainerHostRefused):
                replicate(source, target, gone, abandoned)
            assert target.storage.name(abandoned) not in target.storage.inventory()
        finally:
            cleanup(target, restored, replica, remake, abandoned)
            cleanup(source, pair)


def interrupt_stream(source: Frames, destination: socket) -> tuple[int, str]:
    received = 0
    for stream, data in source:
        assert stream == 1
        destination.sendall(data)
        received += len(data)
        if received >= 512 * 1024:
            raise TimeoutError("The stream connection was interrupted.")
    raise AssertionError("The send ended before it could be interrupted.")


def drop_clone_reply(storage: Storage) -> Callable[..., str]:
    def run(*args: str) -> str:
        result = storage.run(*args)
        if args[:2] == ("zfs", "clone"):
            raise ContainerHostError("The restore reply was lost.")
        return result

    return run


def test_replacing_the_client_registration_cannot_restore_the_former_clients_data() -> None:
    product = f"refresh-proof-{uuid4().hex[:10]}"
    image = os.environ["LAUNCHPLANE_BACKUP_ODOO_IMAGE"]
    try:
        refresh_fixture(product, image, start=True)
        fixture_shell(f"""
products = env["launchplane.product"]
before = products.search([("name", "=", {product!r})]).ensure_one()
former = before.client_id
replacement = env["res.partner"].create({{"name": "Replacement Client for {product}"}})
values = {{"name": before.name, "description": before.description, "responsible_id": before.responsible_id.id,
           "client_id": replacement.id}}
identity = before.id
team = before.team_id
before.unlink()
team.unlink()
after = products.create(values)
assert after.id != identity and after.client_id != former
env.cr.commit()
""")
        status, requested = ask(f"/lanes/{product}/testing/refresh", {})
        assert status == 202, requested
        request = f"/requests/{requested['id']}"

        def ownership_checked() -> bool:
            _, row = ask(request)
            assert row.get("stands") not in ("done", "failed"), row.get("error")
            return row.get("next_actor") == "Control administrator" and "does not belong to this registration" in row["error"]

        wait_for(ownership_checked, 75)
        fixture_shell(f"""
from contextlib import closing
from odoo.addons.launchplane.backup_work import ProductionStorage
from launchplane.container_host import ContainerHost
host = ContainerHost.from_environment()
with closing(host.client), ProductionStorage.configured().open(host) as source:
    for place in (source, host):
        storage = place.lane_storage()
        assert not storage.backups({product!r})
        assert not storage.restore_attempts({product!r}, "testing", {requested["generation"]!r})
""")
        assert not read_product_running(product)["instances"]
    finally:
        clean_refresh_fixture(product, image)
        fixture_shell(f"""
env["launchplane.request"].search([("product", "=", {product!r})]).unlink()
env["res.partner"].search([("name", "=", "Replacement Client for {product}")]).unlink()
env.cr.commit()
""")


def test_verified_backup_and_preview_source_survive_testing_maintenance_and_rebuild() -> None:
    product = f"refresh-proof-{uuid4().hex[:10]}"
    image = os.environ["LAUNCHPLANE_BACKUP_ODOO_IMAGE"]
    rebuilt = f"{product}:rebuilt"
    base = f"/lanes/{product}/testing"
    try:
        seeded = refresh_fixture(product, image, start=True)
        allow_fixture_scrub(product)
        status, refresh = ask_and_wait(f"{base}/refresh", {}, timeout=REFRESH_SECONDS)
        assert status == 200 and refresh["outcome"] == "switched", refresh
        assert ask_and_wait(f"{base}/maintenance/begin", {})[0] == 200
        assert_backup_visible(product)
        assert ask_and_wait(f"{base}/maintenance/end", {})[0] == 200
        assert_reported_damage_blocks_backup(product, image)
        on_scratch(shlex.join(["docker", "tag", image, rebuilt]))
        preview_request = rebuild_testing_and_queue_preview(product, image, rebuilt, refresh["data_set"])
        preview = request_ended(preview_request, seconds=REFRESH_SECONDS)
        assert preview["stands"] == "done", preview.get("error")
        inventory = read_product_running(product)
        [copy] = [row for row in inventory["data_sets"] if row["data_set"] == preview["answer"]["data_set"]]
        assert copy["copy_of"] == refresh["data_set"]
        assert_backup_visible(product)
        assert_preview_attachment(product, seeded)
    finally:
        clean_refresh_fixture(product, image)
        on_scratch(f"if docker image inspect {rebuilt} >/dev/null 2>&1; then docker image rm {rebuilt}; fi")


def test_a_stopped_proxy_leaves_backup_unread_and_the_preview_waits_for_refreshed_testing() -> None:
    product = f"refresh-proof-{uuid4().hex[:10]}"
    image = os.environ["LAUNCHPLANE_BACKUP_ODOO_IMAGE"]
    try:
        seeded = refresh_fixture(product, image, start=True)
        allow_fixture_scrub(product)
        status, refresh = ask_and_wait(f"/lanes/{product}/testing/refresh", {}, timeout=REFRESH_SECONDS)
        assert status == 200 and refresh["outcome"] == "switched", refresh
        assert_backup_visible(product)
        on_scratch("docker stop launchplane-proxy")
        try:
            preview_id = queue_preview_with_proxy_stopped(product, image)

            def waiting_for_testing() -> bool:
                _, pending = ask(f"/requests/{preview_id}")
                assert pending["stands"] in ("waiting", "working"), pending
                return "the scratch proxy is stopped" in (pending["error"] or "")

            wait_for(waiting_for_testing, seconds=60)
            assert on_scratch("docker inspect -f '{{.State.Running}}' launchplane-proxy").strip() == "false"
            inventory = read_product_running(product)
            assert all(pair["lane"] != "preview-38" for pair in inventory["data_sets"])
        finally:
            on_scratch("docker start launchplane-proxy")
        preview = request_ended(preview_id, seconds=REFRESH_SECONDS)
        assert preview["stands"] == "done", preview
        inventory = read_product_running(product)
        [copy] = [row for row in inventory["data_sets"] if row["data_set"] == preview["answer"]["data_set"]]
        assert copy["copy_of"] == refresh["data_set"]
        assert_preview_attachment(product, seeded)
        assert_backup_visible(product)
    finally:
        clean_refresh_fixture(product, image)


def queue_preview_with_proxy_stopped(product: str, image: str) -> int:
    stopped = f"""
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import patch

from launchplane.container_host import ContainerHost
from odoo.addons.launchplane.self_move import BedLanes
from launchplane.act import RefreshWaiting
from launchplane.proxy import TraefikProxy

product = env["launchplane.product"].search([("name", "=", {product!r})]).ensure_one()
with patch("odoo.addons.launchplane.inventory.visible_products", return_value={{product.id}}):
    lane = env["launchplane.lane"].search([("product_id", "=", product.id), ("lane", "=", "testing")]).ensure_one()
    assert (lane.backup_status, bool(lane.last_backup)) == ("Backup unread", False)
host = ContainerHost.from_environment()
with closing(host.client):
    lanes = BedLanes(host, TraefikProxy(host), paired_store(host))
    try:
        lanes.invitation_backup(product.name, {image!r}, datetime.now(UTC))
    except RefreshWaiting as error:
        assert "the scratch proxy is stopped" in str(error), error
    else:
        raise AssertionError("The invitation passed with unread testing data.")
"""
    return int(fixture_shell(stopped + preview_request_code(image)).strip())


def test_preview_inherits_serving_refresh_before_the_first_inventory_retry() -> None:
    product = f"refresh-proof-{uuid4().hex[:10]}"
    image = os.environ["LAUNCHPLANE_BACKUP_ODOO_IMAGE"]
    request = None
    address = f"testing.{product}.test"
    point = f"lose.host.read?only={product}"
    try:
        seeded = refresh_fixture(product, image, start=True)
        allow_fixture_scrub(product)
        with armed_for_address("after-switch-reply", address):
            status, admitted = ask(f"/lanes/{product}/testing/refresh", {})
            assert status == 202, admitted
            request = admitted["id"]
            wait_for(lambda: point_reached("after-switch-reply"), seconds=REFRESH_SECONDS)
            hold(point)
            preview_id = queue_preview_during_inventory_retry(product, image, request)
        preview = request_ended(preview_id, seconds=240)
        assert preview["stands"] == "done", preview.get("error")
        _, refresh = ask(f"/requests/{request}")
        assert refresh["stands"] == "working" and "lost the reply to host.read." in refresh["error"], refresh
        inventory = read_product_running(product)
        [testing] = [row for row in inventory["instances"] if row["receives_visitors_for"] == f"testing.{product}.test"]
        [copy] = [row for row in inventory["data_sets"] if row["data_set"] == preview["answer"]["data_set"]]
        assert copy["copy_of"] == testing["data_set"]
        assert_preview_attachment(product, seeded)
    finally:
        let_go(point)
        if request is not None:
            odoo_shell(f"""
row = env["launchplane.request"].browse({request:d})
if row.stands == "working" and "lost the reply to host.read." in (row.error or ""):
    row.retry_at = False
env.cr.commit()
""")
        clean_refresh_fixture(product, image)


def assert_preview_attachment(product: str, seeded: str) -> None:
    attachment = next(line.split()[1] for line in seeded.splitlines() if line.startswith("attachment "))
    address, port = visitor_address()
    # noinspection HttpUrlsUsage
    url = f"http://{address}:{port}/web/content/{attachment}"
    answer = requests.get(url, headers={"Host": f"preview-38.{product}.test"}, timeout=10)
    assert answer.status_code == 200 and answer.content == b"invented backup attachment"


def queue_preview_during_inventory_retry(product: str, image: str, request: int) -> int:
    ready = f"""
import time
from datetime import UTC, datetime, timedelta
from odoo.addons.launchplane_probe.holds import HOLDS

product = env["launchplane.product"].search([("name", "=", {product!r})]).ensure_one()
refresh = env["launchplane.request"].browse({request:d})
(HOLDS / "after-switch-reply.reached").unlink()
deadline = time.monotonic() + {REFRESH_SECONDS}
while "lost the reply to host.read." not in (refresh.error or ""):
    assert refresh.stands in ("working", "waiting") and time.monotonic() < deadline, refresh.error
    env.cr.rollback()
    time.sleep(0.1)
assert refresh.stands == "working"
assert not env["launchplane.backup"].search_count([("product_id", "=", product.id), ("testing_data_set", "!=", False)])
refresh.retry_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=5)
"""
    return int(fixture_shell(ready + preview_request_code(image)).strip())


def preview_request_code(image: str) -> str:
    return f"""
lane = env["launchplane.lane.registration"].create({{"product_id": product.id, "name": "preview-38"}})
preview = env["launchplane.request"].create({{
    "product": product.name, "product_id": product.id, "lane": lane.name, "lane_id": lane.id,
    "work": "moving", "run": "1", "build": {image!r},
}})
env.cr.commit()
print(preview.id)
"""


def clean_refresh_fixture(product: str, image: str) -> None:
    for pending in unfinished_requests():
        if pending["product"] == product:
            cancel_fixture_request(pending["id"])
    refresh_fixture(product, image, start=False)


def allow_fixture_scrub(product: str) -> None:
    odoo_shell(f"""
row = env["launchplane.product"].search([("name", "=", {product!r})]).ensure_one()
description = row.description
description["odoo"]["testing"]["anonymize"]["x_fixture.integration"] = {{"x_api_token": ""}}
row.description = description
env.cr.commit()
""")


def assert_backup_visible(product: str) -> None:
    fixture_shell(f"""
from unittest.mock import patch
product = env["launchplane.product"].search([("name", "=", {product!r})]).ensure_one()
with patch("odoo.addons.launchplane.inventory.visible_products", return_value={{product.id}}):
    lane = env["launchplane.lane"].search([("product", "=", product.name), ("lane", "=", "testing")]).ensure_one()
    assert lane.last_backup and not lane.backup_status, (lane.last_backup, lane.backup_status)
""")


def assert_reported_damage_blocks_backup(product: str, image: str) -> None:
    fixture_shell(f"""
import json
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import patch
from launchplane.container_host import ContainerHost
from odoo.addons.launchplane.self_move import BedLanes
from launchplane import container_host, storage
from launchplane.act import RefreshWaiting
from launchplane.proxy import TraefikProxy

product = env["launchplane.product"].search([("name", "=", {product!r})]).ensure_one()
host = ContainerHost.from_environment()
with closing(host.client):
    lanes = BedLanes(host, TraefikProxy(host), paired_store(host))
    proof = lanes.invitation_backup(product.name, {image!r}, datetime.now(UTC))
def report_damage(read):
    def reported(*args):
        output = read(*args)
        if "zpool" not in args or args[args.index("zpool") + 1] != "status":
            return output
        report = json.loads(output)
        report["pools"][args[-1]].update(error_count=1, errlist=[f"{{proof.snapshot.name}}:<0x42>"])
        return json.dumps(report)
    return reported
with (
    patch.object(storage, "run_on", report_damage(storage.run_on)),
    patch.object(container_host, "read_storage_on", report_damage(container_host.read_storage_on)),
    patch("odoo.addons.launchplane.inventory.visible_products", return_value={{product.id}}),
):
    host = ContainerHost.from_environment()
    with closing(host.client):
        assert host.lane_storage().read_backup(proof.snapshot.name) == proof.snapshot
        lanes = BedLanes(host, TraefikProxy(host), paired_store(host))
        try:
            lanes.require_invitation_backup(proof)
        except RefreshWaiting as error:
            assert "no longer verified" in str(error)
        else:
            raise AssertionError("The release gate accepted the replica with reported data errors.")
    lane = env["launchplane.lane"].search([("product", "=", product.name), ("lane", "=", "testing")]).ensure_one()
    assert lane.backup_status == "Backup overdue" and not lane.last_backup
""")


def rebuild_testing_and_queue_preview(product: str, image: str, rebuilt: str, refreshed: str) -> int:
    rebuild = f"""
from contextlib import closing
from launchplane.container_host import ContainerHost
from odoo.addons.launchplane.description import product_description
from launchplane.act import Lanes
from launchplane.instance import LaneBuild, new_generation
from launchplane.proxy import TraefikProxy
from launchplane.telling import Witness

product = env["launchplane.product"].search([("name", "=", {product!r})]).ensure_one()
description = product_description(product.description)
description = description.model_copy(update={{"odoo": description.odoo.model_copy(update={{"update": ["website"]}})}})
host = ContainerHost.from_environment()
generation = new_generation()
with closing(host.client):
    moves = Lanes(host, TraefikProxy(host), lambda _: description)
    target = LaneBuild(product=product.name, lane="testing", build={rebuilt!r}, published=True)
    result = moves.move(target, generation, 1, Witness(generation=generation, attempt=1))
    assert result.outcome == "switched" and result.data_set != {refreshed!r}, result
requests = env["launchplane.request"]
requests.create({{"product": product.name, "product_id": product.id, "lane": "testing", "work": "moving",
                  "generation": generation, "stands": "done", "build": {rebuilt!r}}})
"""
    return int(fixture_shell(rebuild + preview_request_code(image)).strip())


def test_held_refresh_leaves_maintenance_runnable_and_uses_a_verified_replica_on_override() -> None:
    product = f"refresh-proof-{uuid4().hex[:10]}"
    image = os.environ["LAUNCHPLANE_BACKUP_ODOO_IMAGE"]
    base = f"/lanes/{product}/testing"
    private = f"{odoo_directory()}/tls/testing-settings/{product}/testing"
    publication = f"{odoo_directory()}/private/host-backups/{product}.json"
    on_control(f"install -d -m 0700 -o 1000 -g 1000 {shlex.quote(private)}")
    on_control(
        f"umask 077; cat >{shlex.quote(private + '/invented')}; chown 1000:1000 {shlex.quote(private + '/invented')}",
        given="invented integration credential",
    )
    try:
        seeded = refresh_fixture(product, image, start=True)
        old = next(line.split()[1] for line in seeded.splitlines() if line.startswith("testing "))
        original = next(line.split()[1] for line in seeded.splitlines() if line.startswith("production "))
        cookie = production_session(product, original)
        old_files = bed_files(old)
        on_scratch(f"install -d -- {shlex.quote(old_files + '/sessions')}; touch -- {shlex.quote(old_files + '/sessions/copied')}")
        assert (
            ask(
                f"{base}/settings",
                {"fixture.endpoint": "https://fixture.test/", "fixture.api_token": "invented", "scheduled_jobs": True},
            )[0]
            == 200
        )
        assert ask(f"{base}/hold", {"keep": True})[0] == 200
        status, held = ask(f"{base}/refresh", {})
        assert status == 202, held

        def waiting_for_tester() -> bool:
            return ask(f"/requests/{held['id']}")[1].get("next_actor") == "Tester"

        wait_for(waiting_for_tester, 20)
        assert ask_and_wait(f"{base}/maintenance/begin", {})[0] == 200
        assert ask_and_wait(f"{base}/maintenance/end", {})[0] == 200
        assert waiting_for_tester()
        old_instance = serving_instance(product, old)
        watch_testing(product, old, old_instance, f"Staff testing and waiting request {held['id']}")
        status, unsafe = ask(f"{base}/refresh", {"override_reason": "The tester finished checking the invented data."})
        assert status == 202, unsafe
        refused = request_ended(unsafe["id"], seconds=REFRESH_SECONDS)
        assert refused["stands"] == "failed" and "x_fixture.integration" in refused["error"], refused
        before = read_product_running(product)
        [unchanged] = [part for part in before["instances"] if part["receives_visitors_for"] == f"testing.{product}.test"]
        assert unchanged["data_set"] == old
        print("The copied integration token kept the candidate closed.")  # noqa: T201
        odoo_shell(f"""
row = env["launchplane.product"].search([("name", "=", {product!r})])
description = row.description
description["odoo"]["testing"]["anonymize"]["x_fixture.integration"] = {{"x_api_token": ""}}
row.description = description
env.cr.commit()
""")
        refreshed = refresh_under_visits(product, base, old, old_instance)
        assert refreshed["stands"] == "done", refreshed.get("error")
        assert refreshed["answer"]["data_set"] != old
        assert_no_copied_session(SCRATCH_ADDRESS, product, "testing", refreshed["answer"]["data_set"], cookie)
        on_scratch(f"test ! -e {shlex.quote(old_files + '/sessions')}")
        check_odoo_credentials(refreshed["answer"]["container_receiving_visitors"])
        attachment = next(line.split()[1] for line in seeded.splitlines() if line.startswith("attachment "))
        watch_testing(
            product,
            refreshed["answer"]["data_set"],
            refreshed["answer"]["container_receiving_visitors"],
            f"Last verified backup and override request {refreshed['id']}",
            attachment=attachment,
        )
        inventory = read_product_running(product)
        assert "invented integration credential" not in str(inventory)
        assert any(each["data_set"] == old for each in inventory["data_sets"])
        check_approved_background(product)
        [database] = [
            db["container"]
            for pair in inventory["data_sets"]
            if pair["data_set"] == refreshed["answer"]["data_set"]
            for db in pair["databases"]
        ]
        wait_for(lambda: job_has_run(database), 75)
        assert ask_and_wait(f"{base}/maintenance/begin", {})[0] == 200
        assert ask_and_wait(f"{base}/maintenance/end", {})[0] == 200
        assert ask(f"{base}/hold", {"keep": False})[0] == 200
        fresh_id, old_guid = json.loads(fixture_shell(INVITATION_REFRESH.format(product=product, image=image)))
        fresh = request_ended(fresh_id, seconds=REFRESH_SECONDS)
        assert fresh["stands"] == "done" and fresh["answer"]["data_set"] != refreshed["answer"]["data_set"], fresh
        now = datetime.now(UTC)
        report = BackupStatus(
            subject=next(line.split()[1] for line in seeded.splitlines() if line.startswith("backup_subject ")),
            checked_at=now,
            valid_until=now + timedelta(minutes=10),
            newest_at=now,
            max_age_seconds=600,
        )
        temporary = publication + ".tmp"
        on_control(
            f"cat >{shlex.quote(temporary)} && mv {shlex.quote(temporary)} {shlex.quote(publication)}",
            given=report.model_dump_json(),
        )
        _, failed_id, captured = queue_release(product, image, old_guid, fail=True)
        failed = request_ended(failed_id, seconds=120)
        assert captured == fresh["generation"]
        print(f"The stale invitation queued request {fresh_id}, which sent the new snapshot used for acceptance.")  # noqa: T201
        assert failed["answer"]["outcome"] == "check failed" and "backup-attachment" in failed["error"], failed
        assert failed["answer"]["data_set"] == original
        print(f"Release {failed['id']} changed the attachment check and brought the original back.")  # noqa: T201
        watch_testing(
            product,
            fresh["answer"]["data_set"],
            fresh["answer"]["container_receiving_visitors"],
            f"Invitation refresh request {fresh_id}; release {failed_id} rolled back",
            attachment=attachment,
        )
        check_damaged_replica(product, image, fresh["answer"]["data_set"], fresh["answer"]["container_receiving_visitors"])
        print("The unavailable testing replica held the release while health still showed the newer verified backup.")  # noqa: T201
        preview_id, released_id, _ = queue_release(product, image, old_guid)
        released = request_ended(released_id, seconds=120)
        assert preview_id is not None
        preview = request_ended(preview_id, seconds=120)
        assert preview["stands"] == "done", preview.get("error")
        inventory = read_product_running(product)
        [inherited] = [pair for pair in inventory["data_sets"] if pair["data_set"] == preview["answer"]["data_set"]]
        assert inherited["copy_of"] == fresh["answer"]["data_set"]
        assert_no_copied_session(SCRATCH_ADDRESS, product, "preview-38", inherited["data_set"], cookie)
        check_displaced_preview(product, base, fresh["answer"]["data_set"], inherited["data_set"], attachment)
        assert released["stands"] == "done", released
        fixture_shell(
            CHECK_DESTINATION.format(
                product=product,
                original=original,
                generation=released["generation"],
                image=image,
                container=released["answer"]["container_receiving_visitors"],
                switched=True,
            )
        )
        assert released["answer"]["outcome"] == "switched" and released["answer"]["data_set"] != original
    finally:
        try:
            for pending in unfinished_requests():
                if pending["product"] == product:
                    cancel_fixture_request(pending["id"])
            refresh_fixture(product, image, start=False)
        finally:
            on_control(shlex.join(["rm", "-f", publication, publication + ".tmp"]))
            remove_file = shlex.join(["unlink", private + "/invented"])
            remove_folders = shlex.join(["rmdir", private, private.rsplit("/", 1)[0]])
            on_control(f"{remove_file} && {remove_folders}")


def bed_files(data_set: str) -> str:
    return f"/srv/launchplane/data/{data_set}/files"


def session_rpc(address: str, product: str, lane: str, operation: str, **parameters: str) -> requests.Response:
    cookie = parameters.pop("session_id", "")
    headers = {"Host": f"{lane}.{product}.test"}
    if cookie:
        headers["Cookie"] = f"session_id={cookie}"
    # noinspection HttpUrlsUsage
    url = f"http://{address}/web/session/{operation}"
    return requests.post(
        url,
        headers=headers,
        json={"jsonrpc": "2.0", "method": "call", "params": parameters, "id": 1},
        timeout=10,
    )


def production_session(product: str, data_set: str) -> str:
    assert REPLICA_ADDRESS is not None
    login = session_rpc(
        REPLICA_ADDRESS,
        product,
        "production",
        "authenticate",
        db="app",
        login="admin",
        password="invented bed-only password",  # noqa: S106
    )
    user = login.json().get("result", {}).get("uid")
    cookie = login.cookies.get("session_id", "")
    if not user or not cookie:
        raise AssertionError("The fixture could not authenticate on production.")
    authenticated = session_rpc(REPLICA_ADDRESS, product, "production", "get_session_info", session_id=cookie)
    assert authenticated.json().get("result", {}).get("uid") == user
    peer = shlex.split(os.environ["LAUNCHPLANE_REPLICA_SCRATCH_SHELL"])
    subprocess.run(  # noqa: S603
        [*peer, f'read -r sid; test -f {shlex.quote(bed_files(data_set))}/sessions/"${{sid%"${{sid#??}}"}}"/"$sid"'],
        input=cookie + "\n",
        text=True,
        check=True,
    )
    return cookie


def assert_no_copied_session(address: str, product: str, lane: str, data_set: str, cookie: str) -> None:
    rejected = session_rpc(address, product, lane, "get_session_info", session_id=cookie)
    assert not rejected.json().get("result", {}).get("uid")
    on_scratch(
        f'read -r sid; test ! -e {shlex.quote(bed_files(data_set))}/sessions/"${{sid%"${{sid#??}}"}}"/"$sid"',
        given=cookie + "\n",
    )


def check_odoo_credentials(web: str) -> None:
    probe = """
assert not env["res.users.apikeys"].search_count([])
assert not env["auth_totp.device"].search_count([])
assert not env["iap.account"].search_count([])
assert not env["auth.oauth.provider"].search_count([("enabled", "=", True)])
assert env["ir.config_parameter"].get_str("auth_signup.invitation_scope") == "b2c"
env.cr.execute("SELECT count(*) FROM res_users "
               "WHERE password IS NOT NULL OR totp_secret IS NOT NULL OR oauth_access_token IS NOT NULL")
assert env.cr.fetchone() == (0,)

approved = {"x_fixture.integration": ["x_public_key_label"]}
guests = env["mail.guest"].search([("name", "=like", "Copied chat guest %")])
tokens = set(guests.mapped("access_token"))
assert len(tokens) == 2 and all(tokens) and not tokens & {"invented guest token 1", "invented guest token 2"}
testing_guest = env["mail.guest"].create({"name": "Testing guest"})
testing_guest.flush_recordset(["access_token"])
check_model_credentials(credential, approved, restored=False)
env.cr.execute("ALTER TABLE x_fixture_integration ADD COLUMN opaque_payload text")
env.cr.execute("UPDATE x_fixture_integration SET opaque_payload = %s", ("invented raw value",))
env["res.partner"].create({"name": "Invented credential URL", "website": "https://example:fixture@example.invalid/"})
env.flush_all()
try:
    check_model_credentials(credential, approved)
except SystemExit as error:
    assert all(model in str(error) for model in ("x_fixture.integration", "res.partner", "mail.guest"))
else:
    raise AssertionError("The independent check let invented credentials through.")
remove_retired_columns({"x_fixture_integration": ("opaque_payload",)}, stored_columns())
assert not any(table == "x_fixture_integration" and field == "opaque_payload" for table, field, _ in stored_columns())
try:
    remove_retired_columns({"res_partner": ("name",)}, stored_columns())
except SystemExit:
    assert any(table == "res_partner" and field == "name" for table, field, _ in stored_columns())
else:
    raise AssertionError("A retired column declaration removed an active field.")
env.cr.rollback()
"""
    code = "\n".join(("import re", MODEL_CREDENTIALS, f"credential = re.compile({CREDENTIAL!r}, re.I)", probe))
    command = shlex.join(["docker", "exec", "-i", web, "/odoo/odoo-bin", "shell", "--no-http", "--log-level=error"])
    on_scratch(command, given=code)
    print("The restored Odoo copy cleared native login credentials and refused raw and embedded URL credentials.")  # noqa: T201


def check_displaced_preview(product: str, base: str, displaced: str, preview: str, attachment: str) -> None:
    root = os.environ["LAUNCHPLANE_STORAGE_DATASET"]
    name = f"{root}/{displaced}"
    on_scratch(f"dd if=/dev/urandom of={shlex.quote(bed_files(displaced) + '/displaced-only')} bs=1024 count=1024 status=none")
    status, refreshed = ask_and_wait(f"{base}/refresh", {}, timeout=REFRESH_SECONDS)
    assert status == 200 and refreshed["data_set"] != displaced, refreshed
    inventory = read_product_running(product)
    assert all(pair["data_set"] != displaced for pair in inventory["data_sets"])
    origin = on_scratch(f"zfs get -H -o value origin {shlex.quote(f'{root}/{preview}')}").strip()
    assert origin.startswith(name + "@")
    assert on_scratch(f"zfs get -H -o value mounted {shlex.quote(name)}").strip() == "no"
    assert on_scratch(f"zfs list -H -r -t snapshot -o name {shlex.quote(name)}").splitlines() == [origin]
    check_displaced_head(root, name)
    address, port = visitor_address()
    # noinspection HttpUrlsUsage
    url = f"http://{address}:{port}/web/content/{attachment}"
    reply = requests.get(url, headers={"Host": f"preview-38.{product}.test"}, timeout=10)
    assert reply.status_code == 200 and reply.content == b"invented backup attachment"
    assert retire(product, "preview-38", preview)[0] == 200
    on_scratch(f"if zfs list -H -o name {shlex.quote(name)} >/dev/null 2>&1; then exit 1; fi")
    print("The preview served on the detached snapshot. Retiring the preview freed its displaced testing storage.")  # noqa: T201


def check_displaced_head(root: str, name: str) -> None:
    snapshot = shlex.quote(f"{name}@{new_generation()}")
    probe = f"inspect-displaced-{uuid4().hex[:10]}"
    data_set, folder = shlex.quote(f"{root}/{probe}"), shlex.quote(f"/srv/launchplane/data/{probe}")
    on_exit = shlex.quote(f"if zfs list -H {data_set} >/dev/null 2>&1; then zfs destroy {data_set}; fi; zfs destroy {snapshot}")
    on_scratch(
        f"set -eu\nzfs snapshot {snapshot}\n"
        f"trap {on_exit} EXIT\n"
        f"zfs clone -o readonly=on -o mountpoint={folder} {snapshot} {data_set}\n"
        f'test "$(zfs get -H -o value mounted {data_set})" = yes\n'
        f"test -d {folder}/files\n"
        f"test ! -e {folder}/files/displaced-only"
    )


def serving_instance(product: str, data_set: str) -> str:
    [instance] = [
        part
        for part in read_product_running(product)["instances"]
        if part["receives_visitors_for"] == f"testing.{product}.test" and part["data_set"] == data_set
    ]
    return instance["container"]


def watch_testing(product: str, data_set: str, instance: str, what: str, *, attachment: str | None = None) -> None:
    path = f"/web/content/{attachment}" if attachment else "/web/login"

    def check() -> None:
        assert serving_instance(product, data_set) == instance
        with requests.Session() as session:
            reply = visit_testing(session, product, path)
            assert reply.status_code == 200 and reply.headers.get(INSTANCE_HEADER) == instance, reply.headers
            if attachment:
                assert reply.content == b"invented backup attachment"

    check()
    if os.getenv("LAUNCHPLANE_BACKUP_BROWSER_WATCH") == "1":
        input(
            f"Open {os.environ['LAUNCHPLANE_URL']}/odoo/launchplane-lanes and find {product}. {what}. "
            f"Expected testing data set {data_set} serves through {instance}. "
            f"Reload http://testing.{product}.test{path} with the browser's Network tab open and cache disabled; "
            f"confirm {INSTANCE_HEADER}: {instance}. Press Enter after it matches. "
        )
        check()
    print(f"{what}: {data_set} answered {path} through {instance}.")  # noqa: T201


def job_has_run(database: str) -> bool:
    sql = """
SELECT count(*)
FROM ir_cron job JOIN ir_model_data xml ON xml.res_id = job.id
WHERE xml.module = 'base' AND xml.name = 'autovacuum_job' AND xml.model = 'ir.cron'
  AND job.active AND job.lastcall IS NOT NULL;
"""
    command = shlex.join(["docker", "exec", "-i", database, "psql", "-U", "postgres", "-d", "app", "-Atq"])
    return on_scratch(command, given=sql).strip() == "1"


# noinspection HttpUrlsUsage
def visit_testing(session: requests.Session, product: str, path: str) -> requests.Response:
    host, port = visitor_address()
    return session.get(
        f"http://{host}:{port}{path}", headers={"Host": f"testing.{product}.test", "Cache-Control": "no-cache"}, timeout=10
    )


def refresh_under_visits(product: str, base: str, old: str, old_instance: str) -> dict[str, Any]:
    with requests.Session() as session:

        def visit() -> str:
            response = visit_testing(session, product, "/web/login")
            if response.status_code != 200:
                raise UnexpectedAnswer(f"Testing answered {response.status_code} during the refresh.")
            identity = response.headers.get(INSTANCE_HEADER)
            if not identity:
                raise UnexpectedAnswer("Testing answered without an instance identity during the refresh.")
            return identity

        with request_loop(visit) as visits:
            stage = "before.record.checked_replica"
            point = f"{stage}?only={product}"
            scrub = "before.host.scrub_odoo_files"
            before_scrub = f"{scrub}?only={product}"
            hold(point)
            hold(before_scrub)
            try:
                status, override = ask(f"{base}/refresh", {"override_reason": "The tester finished checking the invented data."})
                assert status == 202, override

                def at_stage(name: str) -> bool:
                    if name in holds()["stopped_at"]:
                        return True
                    _, request = ask(f"/requests/{override['id']}")
                    if request.get("stands") in ("done", "failed", "cancelled", "replaced"):
                        raise AssertionError(request["error"] or f"Testing never reached {name}.")
                    return False

                wait_for(lambda: at_stage(scrub), seconds=REFRESH_SECONDS)
                watch_testing(product, old, old_instance, "Refresh held before scrubbing the private copy")
                assert visits.answers_in_order() == [old_instance], visits.answers_in_order()
                generation = str(override["generation"])
                [orphan] = [
                    name
                    for name in on_scratch("zfs list -H -t filesystem -o name").splitlines()
                    if f"/refresh-{generation}-" in name
                ]
                kill_launchplane()
                let_go(before_scrub)
                wait_for(lambda: at_stage(stage), seconds=REFRESH_SECONDS)
                [restored] = [
                    pair["data_set"]
                    for pair in read_product_running(product)["data_sets"]
                    if pair["lane"] == "testing" and pair["generation"] == generation
                ]
                restored_instance = serving_instance(product, restored)
                on_scratch(f"if zfs list -H -o name {shlex.quote(orphan)} >/dev/null 2>&1; then exit 1; fi")
                kill_launchplane()
                wait_for(lambda: at_stage(stage), seconds=180)
                check_approved_background(product)
                watch_testing(product, restored, restored_instance, "Refresh held before recording the checked replica")
                print("After the worker kill and before the restore receipt, Lanes showed the approved background service running.")  # noqa: T201
            finally:
                let_go(before_scrub)
                let_go(point)
            result = request_ended(override["id"], seconds=REFRESH_SECONDS)
    assert not visits.failures and len(visits.answers) > 1, visits.failures
    assert result["stands"] == "done", result
    assert result["answer"]["data_set"] == restored and result["answer"]["container_receiving_visitors"] == restored_instance, result
    assert visits.answers_in_order() == [old_instance, restored_instance], visits.answers_in_order()
    print(f"Testing served {len(visits.answers)} HTTP requests through the old instance, then the checked instance.")  # noqa: T201
    return result


def check_approved_background(product: str) -> None:
    inventory = read_product_running(product)
    assert any(
        service["product"] == product and service["lane"] == "testing" and service["state"] == "running"
        for service in inventory["background_services"]
    )
    [testing] = [lane for lane in inventory["lanes"] if lane["product"] == product and lane["lane"] == "testing"]
    assert all(finding["kind"] != Kind.UNWANTED for finding in testing["findings"]), testing


def queue_release(product: str, image: str, old_guid: str, *, fail: bool = False) -> tuple[int | None, int, str]:
    preview, release, captured = json.loads(
        fixture_shell(ACCEPTED_RELEASE_FIXTURE + QUEUE_RELEASE.format(product=product, image=image, old_guid=old_guid, fail=fail))
    )
    return preview, release, captured


def check_damaged_replica(product: str, image: str, data_set: str, instance: str) -> None:
    request, renamed = json.loads(fixture_shell(ACCEPTED_RELEASE_FIXTURE + DAMAGE_REPLICAS.format(product=product, image=image)))
    try:

        def waiting_for_replica() -> bool:
            return ask(f"/requests/{request}")[1].get("wait_reason") == "The invitation's tested backup is no longer verified."

        wait_for(waiting_for_replica, 25)
        watch_testing(product, data_set, instance, f"Backup overdue and the release waiting in request {request}")
    finally:
        try:
            cancel_fixture_request(request)
        finally:
            fixture_shell(REPAIR_REPLICAS.format(renamed=renamed))


def refresh_fixture(product: str, image: str, *, start: bool) -> str:
    return fixture_shell(REFRESH_FIXTURE.format(name=product, image=image, start=start))


def fixture_shell(code: str) -> str:
    paired = """
import os
from odoo.addons.launchplane.hosts import default_host
from odoo.addons.launchplane.store import RequestStore
from launchplane.record import Gate

os.environ["LAUNCHPLANE_HOST_OPERATIONS"] = "1"

def paired_store(host):
    target = default_host(env)
    assert target is not None and host.address == target.address
    return RequestStore(env.registry, Gate(host), host_id=target.id, default=target.is_default)

"""
    try:
        return odoo_shell(paired + code, executor=True)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"The invented backup fixture could not finish its operation. {error.stderr}") from error


EGRESS_PROOF = """
from contextlib import closing, suppress
from ipaddress import IPv4Address
from time import sleep
from urllib.parse import urlsplit
from uuid import uuid4

from docker.errors import NotFound
from launchplane.container_host import ContainerHost

from launchplane.job_egress import EGRESS_OUTSIDE, egress_name
from launchplane.test_settings import TestEndpoint

name = "step38-" + uuid4().hex[:10] + "-background-service"
image = {image!r}
serve = (
    "openssl req -nodes -x509 -newkey rsa:2048 -subj /CN=allowed.fixture "
    "-addext subjectAltName=DNS:allowed.fixture -keyout /tmp/key -out /tmp/cert >/dev/null 2>&1; "
    "printf allowed >/tmp/proof; "
    "exec python3 -m http.server --directory /tmp --tls-cert /tmp/cert --tls-key /tmp/key 9443"
)
host = ContainerHost.from_environment()
with closing(host.client):
    host.ensure_network(EGRESS_OUTSIDE, quiet=False)
    fixture = host.client.containers.run(
        image, [serve], entrypoint=["sh", "-ec"], name=name + "-target", network=EGRESS_OUTSIDE, detach=True,
    )
    try:
        for attempt in range(20):
            cert = fixture.exec_run(["cat", "/tmp/cert"])
            if cert.exit_code == 0:
                break
            sleep(0.3)
        assert cert.exit_code == 0, fixture.logs().decode()
        fixture.reload()
        address = fixture.attrs["NetworkSettings"]["Networks"][EGRESS_OUTSIDE]["IPAddress"]
        endpoint = TestEndpoint(hostname="allowed.fixture", address=IPv4Address(address), port=9443)
        network = host.ensure_testing_egress(name, (endpoint,))
        probe = '''
import socket
import ssl
import sys
import time
from urllib.request import urlopen

context = ssl.create_default_context(cadata=sys.argv[1])
for attempt in range(20):
    try:
        with urlopen("https://allowed.fixture:9443/proof", context=context, timeout=1) as response:
            assert response.read() == b"allowed"
        break
    except OSError:
        time.sleep(0.25)
else:
    raise RuntimeError("The declared endpoint never answered.")
try:
    with socket.create_connection((sys.argv[2], 9443), timeout=1):
        raise RuntimeError("A direct connection bypassed the approved endpoint.")
except OSError:
    print("The declared endpoint answered. Its direct address was unreachable.")
'''
        result = host.client.containers.run(
            image, ["-c", probe, cert.output.decode(), address], entrypoint=["python3"], network=network, remove=True,
        )
        print(result.decode())
    finally:
        with suppress(NotFound):
            host.client.containers.get(egress_name(name)).remove(force=True)
        with suppress(NotFound):
            host.client.networks.get(egress_name(name)).remove()
        fixture.remove(force=True)
"""


def test_testing_jobs_can_reach_a_declared_endpoint_but_cannot_connect_to_its_direct_address() -> None:
    try:
        output = fixture_shell(EGRESS_PROOF.format(image=os.environ["LAUNCHPLANE_BACKUP_ODOO_IMAGE"]))
    except subprocess.CalledProcessError as error:
        raise RuntimeError(error.stderr) from error
    assert "The declared endpoint answered. Its direct address was unreachable." in output
