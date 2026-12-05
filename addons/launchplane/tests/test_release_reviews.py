from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo import api, fields, models
from odoo.orm.utils import SUPERUSER_ID
from odoo.tests import HttpCase
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]
from requests import Response

import launchplane.host_backup as host_backup
from launchplane.act import HostBackupWaiting, Stopped
from launchplane.backup import FRESHNESS, BackupFacts, Snapshot
from launchplane.docker_answers import ContainerHostRefused
from launchplane.host_backup import BackupRefusal, BackupStatus
from launchplane.instance import LaneBuild
from launchplane.record import Gate, Interrupted, Stands
from launchplane.storage import Storage

from .. import release_reviews, requests
from ..backup_work import matching_source_base
from ..backups import InvitationBackup, receipt
from ..boundary import process_secrets
from ..controllers import current
from ..moves import cancellation_permission
from ..operations import Call, Reply, perform_for_actor
from ..release_reviews import ReleaseReading
from ..reports import Product
from ..requests import MoveRequest, records
from ..self_move import BedLanes
from ..store import RequestStore

BUILD = f"fixture@sha256:{'a' * 64}"
BASELINE = f"fixture@sha256:{'b' * 64}"


@contextmanager
def transaction(store: RequestStore) -> Generator[api.Environment]:
    with store.registry.cursor() as cr:
        yield api.Environment(cr, SUPERUSER_ID, {})


class TestReleaseReviews(HttpCase):
    @classmethod
    def _user(cls, login: str) -> models.BaseModel:
        return new_test_user(cls.env, login=login, groups="launchplane.group_client")  # pyright: ignore[reportUnknownVariableType]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        transaction_patch = patch.object(RequestStore, "transaction", transaction)
        transaction_patch.start()
        cast(type[TestCase], cls).addClassCleanup(transaction_patch.stop)
        cls.client = cls._user("release-client")
        cls.other = cls._user("release-other")
        cls.product = records(cls.env, Product).create(
            {"name": "release-fixture", "client_id": cls.client["partner_id"].id, "responsible_id": cls.env.uid}
        )
        cls.store = RequestStore(cls.env.registry, Gate(process_secrets))
        rejection = patch.object(release_reviews, "rejection_store", return_value=cls.store)
        rejection.start()
        cast(type[TestCase], cls).addClassCleanup(rejection.stop)
        when = datetime.now(UTC).replace(microsecond=0)
        name, product = str(cls.product.name), cls.product.ids[0]
        facts = BackupFacts(
            product=name,
            lane="production",
            data_set="production",
            generation="initial",
            build=BASELINE,
            settings_revision="initial",
            files=True,
            registration=product,
        )
        snapshot = Snapshot("production@initial", "initial", when, facts, received=True)
        cls.proof = InvitationBackup(product, name, BUILD, "testing", snapshot, when)
        cls.backup = cls.env["launchplane.backup"].create(
            receipt(product, snapshot) | {"testing_build": BUILD, "testing_data_set": "testing"}
        )
        testing, baseline = records(cls.env, MoveRequest).create(
            [
                {"product": name, "product_id": product, "lane": lane, "build": build, "work": "moving", "stands": "done"}
                for lane, build in (("testing", BUILD), ("production", BASELINE))
            ]
        )
        cls.reading = ReleaseReading(cls.store, cls.proof, str(testing["generation"]), BASELINE, str(baseline["generation"]), (0, 0))
        with patch.object(release_reviews, "observe", return_value=cls.reading):
            cls.number = release_reviews.prepare_review(cls.env, cls.product, BUILD, "New invoice layout")

    def _sign_in(self, user: models.BaseModel) -> None:
        self.authenticate(user["login"], user["login"])  # pyright: ignore[reportUnknownMemberType]

    def _post(self, decision: str, *, reason: str = "", token: bool = True, number: int | None = None) -> Response:
        data = {"decision": decision, "reason": reason}
        if token:
            data["csrf_token"] = self.csrf_token()
        return self.url_open(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            f"/release-reviews/{number or self.number}/decision", data=data, headers={"Accept": "application/json"}
        )

    @staticmethod
    def _socket(env: api.Environment, _operation: str, values: dict[str, Any], *, seconds: float) -> Reply:
        call = Call(operation="release_decision", user=env.uid, context={}, arguments=values, session_id=current.session.sid)
        return perform_for_actor(env, call)

    def test_client_acceptance_binds_one_request_even_after_a_lost_reply(self) -> None:
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(
                release_reviews, "observe", return_value=replace(self.reading, testing="new move", original="new baseline")
            ) as observe,
        ):
            first = self._post("accept")
            repeated = self._post("accept")
            self.assertEqual(self._post("reject", reason="Different answer").status_code, 409)
        self.assertEqual(first.status_code, 202, first.text)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(first.json()["request"], repeated.json()["request"])
        observe.assert_called_once()
        row = records(self.env, MoveRequest).browse(first.json()["request"])
        self.assertEqual((row.build, row["release_review_id"].id, row["asked_by_id"]), (BUILD, self.number, self.client))
        self.assertEqual(self.store.accepted_release(str(row.generation)).invitation.build, BUILD)  # pyright: ignore[reportOptionalMemberAccess]

    def test_wrong_or_missing_production_subject_leaves_the_accepted_release_waiting(self) -> None:
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            answer = self._post("accept")
        self.assertEqual(answer.status_code, 202, answer.text)
        row = records(self.env, MoveRequest).browse(answer.json()["request"])
        accepted = self.store.accepted_release(str(row.generation))
        if accepted is None:
            self.fail("Acceptance did not produce a release.")
            return
        self.product.backup_binding = "shared"
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        now = datetime.now(UTC)
        status = BackupStatus(
            subject="pool/other-production",
            checked_at=now,
            valid_until=now + timedelta(minutes=1),
            newest_at=now,
            max_age_seconds=600,
        )

        def check() -> None:
            lanes.require_host_backup(self.proof, "pool/this-production")

        with (
            TemporaryDirectory() as folder,
            patch.object(host_backup, "STATUS_DIRECTORY", Path(folder)),
            patch.object(lanes, "require_tested_release", return_value=self.proof) as tested,
        ):
            for publication in (None, status, status.model_copy(update={"valid_until": now})):
                if publication is not None:
                    (Path(folder) / "shared.json").write_text(publication.model_dump_json())
                with cast(TestCase, self).assertRaises(HostBackupWaiting) as wait:
                    lanes.require_release_start(accepted, BASELINE, str(row.generation), check)
                self.assertEqual(wait.exception.actor, "Infrastructure operator")
            tested.assert_not_called()
            (Path(folder) / "shared.json").write_text(
                status.model_copy(update={"subject": "pool/this-production"}).model_dump_json()
            )
            self.assertEqual(lanes.require_release_start(accepted, BASELINE, str(row.generation), check), self.proof)

    def test_a_newer_build_can_replace_a_reopened_release_waiting_for_host_backup(self) -> None:
        self._sign_in(self.client)
        newer = f"fixture@sha256:{'c' * 64}"
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading) as observe,
        ):
            first = self._post("accept")
            self.assertEqual(first.status_code, 202, first.text)
            original = records(self.env, MoveRequest).browse(first.json()["request"])
            taken = self.store.take_up(original.ids[0])
            if taken is None:
                self.fail("The worker did not take the release.")
                return
            self.store.record_release_backup_wait(taken.attempt, BackupRefusal.UNREAD)
            self.assertEqual(self.store.release_backup_wait(str(original.generation)), (BackupRefusal.UNREAD, False))
            self.backup.write({"testing_build": newer})
            observe.return_value = replace(self.reading, proof=replace(self.proof, build=newer))
            review = release_reviews.prepare_review(self.env, self.product, newer, "New tested build")
            self.assertEqual(self._post("accept", number=review).status_code, 409)
            self.store.record_release_backup_wait(taken.attempt, BackupRefusal.UNREAD, reopened=True)
            self.store.leave_open(taken.attempt, BackupRefusal.UNREAD.reason, waiting_for="Infrastructure operator")
            original.retry_at = False
            resumed = self.store.take_up(original.ids[0])
            if resumed is None:
                self.fail("The waiting request did not resume.")
                return
            with patch.object(requests, "executor_running", return_value=True):
                self.assertEqual(original.next_actor, "Infrastructure operator")
                self.store.record_release_backup_wait(resumed.attempt, BackupRefusal.UNREAD, resuming=True)
                original.invalidate_recordset()
                self.assertFalse(original.wait_reason)
                self.assertFalse(original.next_actor)
                self.assertEqual(self._post("accept", number=review).status_code, 409)
            self.store.record_release_backup_wait(resumed.attempt, BackupRefusal.UNREAD, reopened=True)
            accepted = self._post("accept", number=review)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        original.invalidate_recordset()
        self.assertEqual(original.stands, "replaced")
        self.assertEqual(original["replaced_by_id"].id, accepted.json()["request"])
        with cast(TestCase, self).assertRaises(Interrupted):
            self.store.end(resumed.attempt, Stands.FAILED, None, "A stale worker stopped.")
        with self.store.release_permission(str(original.generation)) as refusal:
            self.assertIn("replaced", refusal or "")

    def test_held_release_can_be_rejected_by_its_client_only(self) -> None:
        self.product.write({"releases_held": True})
        self._sign_in(self.other)
        with patch.object(release_reviews, "call_operation", self._socket):
            self.assertEqual(self._post("accept").status_code, 404)
            self._sign_in(self.client)
            self.assertEqual(self._post("accept", token=False).status_code, 400)
            self.assertEqual(self._post("accept").status_code, 409)
            reason = "Please keep the current layout.  "
            answer = self._post("reject", reason=reason)
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual((answer.json()["reason"], answer.json()["request"]), (reason, None))

    def test_standing_product_is_absent_from_review_page_and_refuses_decision(self) -> None:
        self._sign_in(self.client)
        page = self.url_open("/release-reviews")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        self.assertIn("New invoice layout", page.text)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        self.client.write({"group_ids": [fields.Command.link(self.env.ref("launchplane.group_director").ids[0])]})
        self.product.write({"director_standing": True})
        hidden = self.url_open("/release-reviews")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        self.assertNotIn("New invoice layout", hidden.text)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        with patch.object(release_reviews, "call_operation", self._socket):
            self.assertEqual(self._post("accept").status_code, 404)

    def test_an_expired_tested_backup_refuses_acceptance(self) -> None:
        stale = replace(self.proof.snapshot, created=datetime.now(UTC) - FRESHNESS - timedelta(seconds=1))
        reading = replace(self.reading, proof=replace(self.proof, snapshot=stale))
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=reading),
        ):
            answer = self._post("accept")
        self.assertEqual(answer.status_code, 409)
        self.assertIn("tested backup is too old", answer.json()["error"])

    def test_waiting_does_not_age_the_tested_backup_beyond_the_invitation(self) -> None:
        invited = datetime.now(UTC) - FRESHNESS - timedelta(days=1)
        snapshot = replace(self.proof.snapshot, created=invited - timedelta(hours=1))
        proof = replace(self.proof, snapshot=snapshot, invited_at=invited)
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        lanes.scratch = Mock()
        lanes.scratch.lane_storage.return_value.replicas.return_value = [snapshot]  # pyright: ignore[reportFunctionMemberAccess]
        with patch.object(self.store, "can_use_replica", return_value=True):
            lanes.require_invitation_backup(proof)
        self.assertTrue(snapshot.needs_refresh_at(datetime.now(UTC)))

    def test_a_clone_origin_cannot_extend_an_existing_replica(self) -> None:
        origin = replace(self.proof.snapshot, received=False)
        newer = replace(origin, name="new-production-clone@next-release")
        storage = Mock(spec=Storage)
        storage.read_backup.side_effect = ContainerHostRefused("The original snapshot is on a different filesystem.")
        storage.backups.return_value = [origin]
        self.assertIsNone(matching_source_base(storage, newer, self.proof.snapshot))

    def test_decision_socket_requires_credentials(self) -> None:
        actor = self.client.ids[0]
        call = Call(operation="release_decision", user=actor, context={}, arguments={"number": self.number, "decision": "accept"})
        with patch.object(release_reviews, "decide_from_session") as decide:
            self.assertEqual(perform_for_actor(self.env(user=actor), call).status, 401)
        decide.assert_not_called()

    def test_rejecting_a_second_review_blocks_the_queued_build(self) -> None:
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            accepted = self._post("accept")
            self.assertEqual(accepted.status_code, 202, accepted.text)
            another = release_reviews.prepare_review(self.env, self.product, BUILD, "Another invitation")
            refused = self._post("accept", number=another)
            self.assertEqual(self._post("reject", number=another, reason="Keep the current build").status_code, 200)
        self.assertEqual(refused.status_code, 409, refused.text)
        row = records(self.env, MoveRequest).browse(accepted.json()["request"])
        self.assertEqual(row.stands, "waiting")
        self.product.write({"releases_held": True})
        with self.store.release_permission(str(row.generation)) as refusal:
            self.assertIn("rejected", refusal or "")
        self.product.write({"releases_held": False})
        with self.store.release_permission(str(row.generation)) as refusal:
            self.assertIn("rejected", refusal or "")

    def test_rejection_is_refused_after_dispatch_even_without_a_host_reply(self) -> None:
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            accepted = self._post("accept")
            self.assertEqual(accepted.status_code, 202, accepted.text)
            another = release_reviews.prepare_review(self.env, self.product, BUILD, "Another invitation")
            row = records(self.env, MoveRequest).browse(accepted.json()["request"])
            _, writes = self.store.release_recovery(str(row.generation))
            writes.save("0/1000")
            refused = self._post("reject", number=another, reason="Keep the current build")
        self.assertEqual(refused.status_code, 409)
        page = self.url_open("/release-reviews").text  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        self.assertIn(refused.json()["error"], page)  # pyright: ignore[reportUnknownArgumentType]
        self.assertNotIn("Reject release", page)  # pyright: ignore[reportUnknownArgumentType]

    def test_a_new_build_replaces_the_only_open_invitation(self) -> None:
        newer = f"fixture@sha256:{'c' * 64}"
        self.backup.write({"testing_build": newer})
        reading = replace(self.reading, proof=replace(self.proof, build=newer))
        with patch.object(release_reviews, "observe", return_value=reading):
            replacement = release_reviews.prepare_review(self.env, self.product, newer, "Replaces the old invitation")
        self._sign_in(self.client)
        page = self.url_open("/release-reviews").text  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        self.assertIn(f"/release-reviews/{replacement}/decision", page)  # pyright: ignore[reportUnknownArgumentType]
        self.assertNotIn(f"/release-reviews/{self.number}/decision", page)  # pyright: ignore[reportUnknownArgumentType]
        with patch.object(release_reviews, "call_operation", self._socket):
            refused = self._post("accept")
        self.assertEqual(refused.status_code, 409)

    def test_a_production_request_with_backup_but_without_a_decision_never_moves(self) -> None:
        row = records(self.env, MoveRequest).create(
            {"product": self.product.name, "product_id": self.product.id, "lane": "production", "work": "moving", "build": BUILD}
            | self.store.accepted_values(self.env, self.proof, self.store.description(self.product))
        )
        self.assertTrue(cancellation_permission(self.env, row))
        self.assertIsNone(self.store.accepted_release(str(row.generation)))
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        with cast(TestCase, self).assertRaises(Stopped):
            lanes.move(LaneBuild(product=str(self.product.name), lane="production", build=BUILD), str(row.generation), 1)
