import json
import os
import re
import subprocess
import sys
from base64 import b64encode
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from re import escape
from runpy import run_path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Any, Protocol, cast
from unittest import TestCase
from unittest.mock import ANY, Mock, PropertyMock, patch
from uuid import uuid4

from lxml.html import document_fromstring
from odoo import api, fields, http, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.orm.utils import SUPERUSER_ID
from odoo.tests import HttpCase
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]
from odoo.tools import SQL, file_path
from pydantic import ValidationError as PayloadError
from requests import Response
from werkzeug.exceptions import NotFound

import launchplane.act as act
import launchplane.git_host as git_host
import launchplane.instance as instance
from launchplane.act import (
    Cancelled,
    CouldNotPutBack,
    HostBackupWaiting,
    Lanes,
    NeedsOperator,
    RefreshWaiting,
    ReleaseRecoveryWaiting,
    ReturnedToLegacy,
    Stopped,
    Take,
    Waiting,
)
from launchplane.adoption import Adoption, LegacyPart, RestartPolicy
from launchplane.backup import FRESHNESS, BackupFacts, Snapshot
from launchplane.container_host import ContainerHost
from launchplane.control_handoff import ControlHandoff
from launchplane.control_move import ControlBackup, ControlBackupState, ControlRelease, ControlResult, move_control_release
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.control_release import RELEASES_ITSELF, TESTING_COPIES
from launchplane.control_source import ControlSource
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, DockerVolumeSummary, ReplicaDamaged, data_sets_from
from launchplane.guest_backup import (
    OTHER_BACKUP,
    GuestArchiveDamaged,
    GuestBackup,
    GuestBackupError,
    GuestBackupTaskFailed,
    GuestSnapshotPending,
)
from launchplane.host_backup import BackupRefusal
from launchplane.instance import (
    DataSet,
    InstanceState,
    LaneBuild,
    LaneReading,
    LaneRoute,
    LoadedRoute,
    RouteStatus,
    RunningInstance,
    Verdict,
    WrittenRoute,
)
from launchplane.judge import Standing, WebAddressJudged, Work
from launchplane.legacy_import import LEGACY_SOURCE
from launchplane.odoo import (
    ANONYMIZATION,
    CHECK_LEGACY_RECORDS,
    LEGACY_RECORDS,
    MODEL_CREDENTIALS,
    PUBLIC_PICTURES,
    READ_ADDON_SCOPE,
    SCRUB_LEGACY_RECORDS,
)
from launchplane.product import Database, ProductError
from launchplane.product import Product as ProductDescription
from launchplane.proxy import TraefikProxy, route_text
from launchplane.record import (
    RELEASE_HELD,
    RELEASE_HOLD_CHANGED,
    SITE_ARCHIVED,
    Asked,
    Gate,
    Held,
    Interrupted,
    RecordError,
    Refused,
    Stands,
    key_digest,
    put_back_told,
)
from launchplane.running import InstanceAnswer
from launchplane.secret_boundary import JsonValue
from launchplane.sizing import SIZE_SETTING
from launchplane.steps import (
    MoveResult,
    Outcome,
    PrepareBuild,
    PutBack,
    RestoreDataSet,
    RetireOutcome,
    Sent,
    Switch,
    Switched,
)
from launchplane.telling import CHECK_SAVED_FIELDS, NOBODY, PREVIOUS_RESTART_EXHAUSTED, Witness
from launchplane.test_settings import CREDENTIAL
from launchplane.updating import FAILED_TO_REOPEN, NOT_FINISHED
from launchplane.worker import Worker, of_every_attempt

from .. import (
    client_bar,
    client_questions,
    control_request,
    event_intake,
    hotfix,
    image_retention,
    late_releases,
    moves,
    operations,
    preview_idle,
    production_secrets,
    recovery,
    release_reviews,
    release_schedule,
    release_start,
    release_state,
    requests,
    reviews,
    rollback,
    self_move,
    site_history,
    sites,
    snapshot_retention,
)
from .. import inventory as monitor
from .. import models as lane_models
from ..backup_work import ProductionStorage, holds_current_data, never_switched
from ..backups import (
    AcceptedRelease,
    AdoptionInvitation,
    Backup,
    FirstProductionInvitation,
    InvitationBackup,
    ReleaseAddresses,
    ReleaseInvitation,
    RollbackProof,
    TakeoverInvitation,
    WebsiteInvitation,
    receipt,
    recorded_snapshot,
)
from ..boundary import process_secrets
from ..controllers import current
from ..home import HomeProduct, LaneCheck, Observed, request_problem
from ..hosts import Host
from ..moves import can_park_held_release, cancellation_permission
from ..operations import Call, Operation, Reply, perform_for_actor
from ..people import who_acts
from ..recovery import HotfixTarget, LaneRecovery, hotfix_target, maintenance_request, progress
from ..release_reviews import ReleaseReading, ReviewNotReady
from ..reports import FIRST_LIVE_RELEASE, LIVE, PRELAUNCH, Product
from ..requests import BACKING_UP, AttemptRecord, EventRecord, MoveRequest, client_time, records
from ..reviews import RELEASE_REJECTED, RELEASE_STARTED, RELEASE_SWITCHING, ReleaseReview, current_review
from ..self_move import BedLanes, InvitationCheck, release_backup_check
from ..snapshot_retention import prune_snapshots
from ..store import (
    KEEPS_HOTFIX,
    NO_EARLIER_ACCEPTANCE,
    NoEarlierAcceptance,
    RequestStore,
    is_testing_held,
    lock_requests,
    set_testing_hold,
    try_lane_turn,
    was_review_testing_replaced,
)
from .test_boundary import reader_key

BUILD = f"fixture@sha256:{'a' * 64}"
BASELINE = f"fixture@sha256:{'b' * 64}"
COMMIT = "c" * 40
ATTACHMENT = b"First testing attachment"
ODOO_DESCRIPTION = {
    "database": {"image": "postgres:18"},
    "odoo": {
        "repository": "owner/site",
        "workflow": ".github/workflows/build.yml",
        "image": "fixture",
        "addons_path": ["/odoo/addons"],
        "modules": ["website"],
        "attachment": "testing",
        "sha256": sha256(ATTACHMENT).hexdigest(),
        "first_start": {"attachment": b64encode(ATTACHMENT).decode()},
    },
}


@contextmanager
def transaction(store: RequestStore) -> Generator[api.Environment]:
    with store.registry.cursor() as cr:
        yield api.Environment(cr, SUPERUSER_ID, {})


@dataclass(frozen=True)
class RollbackFixture:
    original: MoveRequest
    target: MoveRequest
    reading: ReleaseReading
    active: RunningInstance


class SignsIn(Protocol):
    def _check_credentials(self, credential: dict[str, str], env: dict[str, bool]) -> object: ...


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
        restart_patch = patch.object(BedLanes, "start_old_copy", return_value=[])
        restart_patch.start()
        cast(type[TestCase], cls).addClassCleanup(restart_patch.stop)
        cls.client = cls._user("release-client")
        cls.other = cls._user("release-other")
        cls.product = records(cls.env, Product).create(
            {
                "name": "release-fixture",
                "client_id": cls.client["partner_id"].id,
                "responsible_id": cls.env.uid,
                "description": {"database": {"image": "postgres:18"}},
            }
        )
        cls.store = RequestStore(cls.env.registry, Gate(process_secrets))
        reason_store = patch.object(release_reviews, "decision_reason_store", return_value=cls.store)
        reason_store.start()
        cast(type[TestCase], cls).addClassCleanup(reason_store.stop)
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
        cls.snapshot = snapshot
        cls.proof = InvitationBackup(product, name, BUILD, "testing", snapshot, when)
        cls.production_source = RunningInstance(
            product=name,
            lane="production",
            build=BASELINE,
            container="production",
            state=InstanceState.RUNNING,
            networks=(),
            data_set=facts.data_set,
            settings_revision=facts.settings_revision,
        )
        cls.backup = records(cls.env, Backup).create(receipt(product, snapshot))
        cls._passed(cls.backup)
        testing, baseline = records(cls.env, MoveRequest).create(
            [
                {"product": name, "product_id": product, "lane": lane, "build": build, "work": "moving", "stands": "done"}
                for lane, build in (("testing", BUILD), ("production", BASELINE))
            ]
        )
        cls.reading = ReleaseReading(cls.store, cls.proof, str(testing["generation"]), BASELINE, str(baseline["generation"]), (0, 0))
        cls.production_source = cls.production_source.model_copy(update={"generation": cls.reading.original})
        with (
            patch.object(release_reviews, "observe", return_value=cls.reading),
            patch.object(release_reviews, "try_lane_turn", return_value=True),
        ):
            cls.number = release_reviews.prepare_review(cls.env, cls.product, BUILD, "New invoice layout")

    @classmethod
    def _passed(cls, backup: Backup, build: str = BUILD) -> MoveRequest:
        return records(cls.env, MoveRequest).create(
            {
                "product": cls.product.name,
                "product_id": cls.product.id,
                "lane": "testing",
                "work": Work.CHECK,
                "build": build,
                "stands": Stands.DONE,
                "ended_at": datetime.now(UTC).replace(tzinfo=None),
                "passed_backup_id": backup.id,
                "passed_settings": "testing",
            }
        )

    def _awaited_check(self) -> requests.Request:
        release = self._testing_request(BUILD, lane="production")
        asked = Asked(product=str(self.product.name), lane="testing", work=Work.CHECK, build=BUILD)
        invitation = self.store.invitation_check(self.env, asked, self.product.ids[0])
        release["answer"] = {"release_review": invitation}
        return requests.as_request(records(self.env, MoveRequest).browse(cast(int, invitation["check"])))

    def _running_check(self, build: str) -> MoveRequest:
        row = self._testing_request(build, requested=False)
        row.write({"work": Work.CHECK, "agent_move": True, "stands": Stands.WORKING})
        return row

    def _sign_in(self, user: models.BaseModel) -> None:
        self.authenticate(user["login"], user["login"])  # pyright: ignore[reportUnknownMemberType]

    def _post(
        self, decision: str, *, reason: str = "", token: bool = True, number: int | None = None, release_at: datetime | None = None
    ) -> Response:
        data = {"decision": decision, "reason": reason} | ({"release_at": str(release_at)} if release_at else {})
        if token:
            data["csrf_token"] = self.csrf_token()
        return self.url_open(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            f"/release-reviews/{number or self.number}/decision", data=data, headers={"Accept": "application/json"}
        )

    @staticmethod
    def _socket(env: api.Environment, operation: Operation, values: dict[str, Any], *, seconds: float) -> Reply:
        call = Call(operation=operation, user=env.uid, context={}, arguments=values, session_id=current.session.sid)
        return perform_for_actor(env, call)

    def _testing_request(self, build: str, *, requested: bool = True, refresh: bool = False, lane: str = "testing") -> MoveRequest:
        values = {
            "product": self.product.name,
            "product_id": self.product.id,
            "lane": lane,
            "build": build,
            "work": Work.REFRESH if refresh else Work.MOVE,
            "release_changes": "New invoice layout" if requested and not refresh else False,
            "release_asked_by_id": self.env.uid if requested and not refresh else False,
            "release_client_id": self.product["client_id"].id if requested and not refresh else False,
            "release_production_use": self.product.production_use if requested and not refresh else False,
        }
        return records(self.env, MoveRequest).create(values)

    def _call(self, model: str, method: str, *args: object, **named: object) -> dict[str, Any]:
        call: dict[str, Any] = {"model": model, "method": method, "args": args, "kwargs": named}
        sent: dict[str, Any] = {"jsonrpc": "2.0", "method": "call", "params": call}
        return self.url_open("/web/dataset/call_kw", json=sent).json()  # pyright: ignore[reportUnknownMemberType]

    def _record(self, number: int | None = None) -> dict[str, Any]:
        asked = [2 * (number or self.number) + 1]
        shown = ["headline", "state", "told", "said", "details", "source_link"]
        offered = ["can_agree", "can_refuse", "can_change_time", "can_retry", "can_undo"]
        return self._call("launchplane.client.question", "read", asked, shown + offered)["result"][0]

    def _press(self, button: str, number: int | None = None) -> dict[str, Any]:
        return self._call("launchplane.client.question", button, [2 * (number or self.number) + 1])

    def _window(self, answer: str, number: int | None = None) -> dict[str, Any]:
        button = {"accept": "action_agree", "reject": "action_refuse"}[answer]
        opened = self._press(button, number)["result"]
        shown = ["means", "start", "starts", "hours", "night_at", "pick_at", "replaces"]
        return self._call("launchplane.client.answer", "read", [opened["res_id"]], shown)["result"][0]

    def _send(self, window: dict[str, Any], reason: str = "") -> dict[str, Any]:
        # As Odoo's form does: it saves the window first, then presses the button with what was typed.
        self._call("launchplane.client.answer", "write", [window["id"]], {"reason": reason})
        self.assertFalse(self._call("launchplane.client.answer", "read", [window["id"]], ["reason"])["result"][0]["reason"])
        return self._call("launchplane.client.answer", "action_send", [window["id"]], context={"reason": reason})

    def test_an_answer_on_the_record_is_saved_and_ends_the_question(self) -> None:
        def answer_as_the_worker(env: api.Environment, operation: Operation, values: dict[str, Any], *, seconds: float) -> Reply:
            reply = self._socket(env, operation, values, seconds=seconds)
            env.cr.commit()
            return reply

        self._sign_in(self.client)
        review = records(self.env, ReleaseReview).browse(self.number)
        with (
            patch.object(release_reviews, "call_operation", answer_as_the_worker),
            patch.object(release_reviews, "observe", return_value=self.reading),
            patch.object(release_reviews, "decision_reason_store", return_value=self.store),
        ):
            for answer, reason in (("reject", "The totals are wrong"), ("accept", "")):
                with self.subTest(answer=answer):
                    if answer == "reject":
                        self.assertIn("error", self._send(self._window(answer), " "))
                        self.env.invalidate_all()
                        self.assertFalse(review.decision)
                    self.assertNotIn("error", self._send(self._window(answer), reason))
                    self.env.invalidate_all()
                    self.assertEqual(review.decision, answer)
                    record = self._record()
                    self.assertEqual(record["can_agree"], answer == "reject", "They can still accept a version they rejected.")
                    self.assertEqual(record["said"] or "", reason)
                review.write({"decision": False, "reason": False})

    def _busy_all_day(self) -> None:
        day = {"hour_from": 0, "hour_to": 24}
        calendar = self.env["resource.calendar"].create(
            {"name": "Always open", "attendance_ids": [fields.Command.create({"dayofweek": str(n), **day}) for n in range(7)]}
        )
        self.client["partner_id"].write({"launchplane_release_calendar_id": calendar.id, "tz": "America/New_York"})

    def test_accept_offers_the_night_first_only_while_the_site_is_busy(self) -> None:
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            quiet = self._window("accept")
            self.assertEqual((quiet["start"], quiet["hours"]), ("now", False))
            self.assertIn("right away", quiet["starts"])
            self._busy_all_day()
            busy = self._window("accept")
            self.assertEqual((busy["start"], busy["hours"]), ("night", "during"))
            self.assertIn("2:00 AM", busy["starts"].replace("\u202f", " "))
            self._call("launchplane.client.answer", "write", [busy["id"]], {"start": "now"})
            self.assertNotIn("error", self._send(busy))
        self.env.invalidate_all()
        row = records(self.env, ReleaseReview).browse(self.number)._request()  # pyright: ignore[reportPrivateUsage]
        self.assertFalse(row.release_at)
        self.assertIsNotNone(self.store.take_up(row.ids[0]))

    def test_an_accepted_release_waits_for_the_time_in_the_window(self) -> None:
        self._sign_in(self.client)
        self._busy_all_day()
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            window = self._window("accept")
            self.assertNotIn("error", self._send(window))
        self.env.invalidate_all()
        row = records(self.env, ReleaseReview).browse(self.number)._request()  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(str(row.release_at), window["night_at"])
        self.assertIsNone(self.store.take_up(row.ids[0]))
        self.assertEqual(row.retry_at, row.release_at)

    def test_a_repeated_accept_with_another_time_is_not_answered_as_if_it_counted(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
            at = cast(datetime, row.release_at)
            self.assertEqual(self._post("accept", release_at=at).status_code, 200)
            self.assertEqual(self._post("accept", release_at=at + timedelta(hours=1)).status_code, 409)
            self.assertEqual(self._post("accept").status_code, 409)
        self.assertEqual(row.release_at, at)

    def test_control_cancel_waits_for_the_gate_before_ending_the_request(self) -> None:
        original = self._serving_control()
        request = control_request.begin_control_request(self.store, self.env, original, BUILD, 22)
        row = records(self.env, MoveRequest).browse(request.number)
        self.assertTrue(moves.cancellation_permission(self.env(user=self.client, su=False), row))
        with patch.object(moves, "current", Mock(env=self.env)), patch.object(moves, "forward_operation") as forward:
            response = moves.Moves().cancel(request.number)
        self.assertEqual(response.status_code, HTTPStatus.SERVICE_UNAVAILABLE)
        forward.assert_not_called()
        self.assertTrue(row.cancel_asked_at)

        result = ControlResult(
            MoveResult(
                product=CONTROL_PRODUCT,
                lane="production",
                build=BUILD,
                web_address=instance.web_address_of(CONTROL_PRODUCT, "production"),
                outcome=Outcome.NOT_UPDATED,
                container_receiving_visitors=original.container,
                data_set=original.data_set,
            ),
            None,
        )
        finish = control_request.finish_control_request
        self.assertIsNone(finish(self.store, self.env, request.generation, result, Verdict.NONE))
        self.assertEqual(row.stands, Stands.WORKING)
        self.assertEqual(finish(self.store, self.env, request.generation, result, Verdict.ABANDONED), request.number)
        self.assertEqual(row.stands, Stands.CANCELLED)

    def _as_self_release(self) -> MoveRequest:
        return records(self.env(context={"self_release": requests.SELF_RELEASE}), MoveRequest)

    def test_nothing_but_its_own_release_can_ask_to_change_launchplanes_production(self) -> None:
        self._serving_control()
        self.product.write({"production_use": LIVE, "description": ODOO_DESCRIPTION})
        ask = {"product": CONTROL_PRODUCT, "product_id": self.product.id, "lane": "production", "work": Work.MOVE}
        for claimed in (None, True, "SELF_RELEASE"):
            asking = records(self.env(context={"self_release": claimed}), MoveRequest)
            with self.subTest(claimed=claimed), cast(TestCase, self).assertRaisesRegex(Refused, escape(RELEASES_ITSELF)):
                asking.create(ask)

        self.env["launchplane.lane.registration"].create([{"product_id": self.product.id, "name": "production"}])
        stuck = self._as_self_release().create(ask | {"work": Work.RESTART, "needs_operator": True, "waiting_for": "Director"})
        site = records(self.env, HomeProduct).browse(self.product.ids).with_user(self._director())
        with cast(TestCase, self).assertRaisesRegex(UserError, escape(RELEASES_ITSELF)):
            site.restart_web()
        self.assertTrue(stuck.needs_operator)
        stuck.write({"needs_operator": False, "waiting_for": False})
        self.assertNotIn(stuck.id, [row.id for row in self.store.next_up()])
        self.assertIsNone(self.store.take_up(stuck.ids[0]))

    def _serving_control(self) -> RunningInstance:
        product = self.product
        product.name = CONTROL_PRODUCT
        product.production_use = PRELAUNCH
        previous = self._as_self_release().create(
            {
                "product": CONTROL_PRODUCT,
                "product_id": product.id,
                "lane": "production",
                "work": Work.MOVE,
                "build": BASELINE,
                "stands": Stands.DONE,
            }
        )
        description = self.store.description(product)
        return self.production_source.model_copy(
            update={
                "product": CONTROL_PRODUCT,
                "generation": previous.generation,
                "settings_revision": description.settings_revision,
            },
        )

    def test_control_release_finishes_the_original_request_after_a_lost_reply(self) -> None:
        original = self._serving_control()
        request = control_request.begin_control_request(self.store, self.env, original, BUILD, 22)
        payload: dict[str, JsonValue] = {
            "original": original.model_dump(mode="json") | {"settings_revision": original.settings_revision},
            "run": 22,
            "build": BUILD,
            "working_image": "sha256:" + "c" * 64,
            "hostname": "control.example.invalid",
        }
        response = control_request.host_request(self.env, "begin", payload)
        self.assertIsInstance(response, dict)
        prepared = ControlHandoff.model_validate(cast(dict[str, object], response)["handoff"])
        self.assertEqual(prepared.generation, request.generation)
        self.assertEqual(prepared.original.settings_revision, original.settings_revision)
        self.assertEqual(control_request.begin_control_request(self.store, self.env, original, BUILD, 22), request)
        with cast(TestCase, self).assertRaises(Refused):
            control_request.host_request(self.env, "begin", payload | {"build": BASELINE, "run": 23})
        self.assertIsNone(self.store.take_up(request.number))
        self.assertNotIn(request.number, [entry.id for entry in self.store.next_up()])
        row = records(self.env, MoveRequest).browse(request.number)
        self.assertEqual(row.stands, Stands.WORKING)

        move = MoveResult(
            product=CONTROL_PRODUCT,
            lane="production",
            build=BUILD,
            web_address=instance.web_address_of(CONTROL_PRODUCT, "production"),
            outcome=Outcome.SWITCHED,
            container_receiving_visitors="control-candidate",
            data_set=original.data_set,
        )
        facts = self.snapshot.facts.model_copy(
            update={"product": CONTROL_PRODUCT, "generation": request.generation, "release_build": BUILD},
        )
        archive = replace(self.snapshot, facts=facts)
        self.assertEqual(
            control_request.finish_control_request(
                self.store, self.env, request.generation, ControlResult(move, archive), Verdict.COMMITTED
            ),
            request.number,
        )
        reread = move.model_copy(update={"did": ["Read the committed route."]})
        self.assertEqual(
            control_request.finish_control_request(
                self.store, self.env, request.generation, ControlResult(reread, archive), Verdict.COMMITTED
            ),
            request.number,
        )
        self.assertEqual(row.stands, Stands.DONE)
        different = move.model_copy(update={"container_receiving_visitors": "unrelated-container"})
        with cast(TestCase, self).assertRaises(Refused):
            control_request.finish_control_request(
                self.store, self.env, request.generation, ControlResult(different, archive), Verdict.COMMITTED
            )
        self.assertEqual(row["saved_answer"]["control_backup"], archive.name)
        self.assertEqual(row["saved_answer"]["control_snapshot"], facts.snapshot_name)
        self.assertEqual(records(self.env, MoveRequest).search_count([("product", "=", CONTROL_PRODUCT)]), 2)

    def test_losing_the_host_file_recovers_the_saved_control_request(self) -> None:
        original = self._serving_control()
        payload: dict[str, JsonValue] = {
            "original": original.model_dump(mode="json") | {"settings_revision": original.settings_revision},
            "working_image": "sha256:" + "c" * 64,
            "hostname": "control.example.invalid",
        }
        self.assertEqual(control_request.host_request(self.env, "recover", payload), {})
        saved = control_request.begin_control_request(self.store, self.env, original, BUILD, 22)
        received = control_request.host_request(self.env, "recover", payload)
        self.assertEqual(received, control_request.host_request(self.env, "begin", payload | {"build": BUILD, "run": 22}))
        other = original.model_copy(update={"container": "another-serving-container"})
        changed = payload.copy()
        changed["original"] = cast(JsonValue, other.model_dump(mode="json"))
        blocked = cast(dict[str, JsonValue], control_request.host_request(self.env, "recover", changed))
        row = records(self.env, MoveRequest).browse(saved.number)
        self.assertEqual(row.error, blocked["blocked"])
        self.assertEqual(row.waiting_for, "Control administrator")
        self.assertEqual(row.stands, Stands.WORKING)
        self.assertEqual(records(self.env, MoveRequest).search_count([("product", "=", CONTROL_PRODUCT)]), 2)

    def test_control_host_records_a_wait_on_the_same_request(self) -> None:
        original = self._serving_control()
        request = control_request.begin_control_request(self.store, self.env, original, BUILD, 22)
        row = records(self.env, MoveRequest).browse(request.number)
        reason = "The fixture backup is still running."
        control_request.host_request(
            self.env,
            "wait",
            {"generation": request.generation, "reason": reason, "actor": "Launchplane"},
        )
        self.assertEqual(row.error, reason)
        self.assertEqual(row.waiting_for, "Launchplane")
        self.assertFalse(row.release_switch_sent)
        waits: dict[str, JsonValue] = {"generation": request.generation, "reason": reason, "actor": "Control administrator"}
        for works in (False, True, False):
            control_request.host_request(self.env, "wait", waits | {"works": works})
            self.assertEqual(row.release_switch_sent, works)

    def test_control_move_reads_the_saved_hold_before_contacting_storage(self) -> None:
        original = self._serving_control()
        self.product.releases_held = True
        with cast(TestCase, self).assertRaisesRegex(RefreshWaiting, escape(RELEASE_HELD)):
            control_request.begin_control_request(self.store, self.env, original, BUILD, 22)

        self.product.releases_held = False
        request = control_request.begin_control_request(self.store, self.env, original, BUILD, 22)
        target = LaneBuild(
            product=CONTROL_PRODUCT,
            lane="production",
            build=BUILD,
            published=True,
            settings_revision=request.description.settings_revision,
        )
        release = ControlRelease(target, original, request.earlier, request.registration)
        host, proxy = Mock(), Mock()
        lanes = Lanes(host, proxy, self.store.product)
        route = instance.LaneRoute(
            instance.LoadedRoute(original.container, instance.RouteStatus.ENABLED),
            instance.WrittenRoute(original.container, datetime.now(UTC)),
        )
        proxy.read.return_value.route_of.return_value = route
        reading = Mock()
        reading.lane.return_value.data_set.return_value = SimpleNamespace(data_set=original.data_set, files=())
        gate = Mock()
        gate.verdict.return_value.verdict = Verdict.NONE
        self.product.releases_held = True

        def read_hold(generation: str) -> str | None:
            reply = control_request.host_request(self.env, "permission", {"generation": generation})
            self.assertIsInstance(reply, dict)
            refusal = reply["refusal"] if isinstance(reply, dict) else None
            return str(refusal) if refusal is not None else None

        witness = Witness(generation=request.generation, attempt=1)
        with (
            patch.object(lanes, "read", return_value=reading),
            patch.object(lanes, "gate", return_value=gate),
            cast(TestCase, self).assertRaisesRegex(RefreshWaiting, escape(RELEASE_HELD)),
        ):
            move_control_release(lanes, release, witness, ControlBackup(ControlBackupState(), Mock()), permission=read_hold)
        host.open_guest_backup.assert_not_called()
        proxy.edit.assert_not_called()
        self.assertEqual(records(self.env, MoveRequest).browse(request.number).stands, Stands.WORKING)

    def test_the_card_says_the_old_version_runs_only_when_the_release_recorded_that(self) -> None:
        closed = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        review = records(self.env, ReleaseReview).browse(self.number)
        review.write({"decision": "accept", "decided_by_id": self.client.ids[0], "decided_at": closed})
        move = records(self.env, MoveRequest).create(
            {
                "product": self.product.name,
                "product_id": self.product.id,
                "lane": "production",
                "work": Work.MOVE,
                "build": BUILD,
                "stands": Stands.WORKING,
                "release_review_id": review.id,
                "release_original": "old-web",
            }
        )
        kept, live = "old version is still running", "Released"
        with patch.object(requests, "executor_running", return_value=True):
            outcome = partial(release_reviews.release_outcome, review, move)
            self.assertIn("Going live now", outcome())
            move.release_pause_observed_at = closed
            self.assertIn("offline", outcome())
            for verdict, paused, verified, shown in (
                (Verdict.NONE, False, False, True),
                (Verdict.NONE, closed, False, False),
                (Verdict.COMMITTED, False, False, False),
                (Verdict.COMMITTED, False, True, True),
            ):
                with self.subTest(verdict=verdict, paused=paused, verified=verified):
                    move.write(
                        {
                            "stands": Stands.FAILED,
                            "ended_at": closed,
                            "release_verdict": verdict,
                            "release_pause_observed_at": paused,
                            "release_rollback_verified": verified,
                        }
                    )
                    self.assertEqual(kept in outcome(), shown)
                    self.assertNotIn(live, outcome())
            move.write({"stands": Stands.CANCELLED, "release_verdict": False, "release_rollback_verified": False})
            self.assertIn("Cancelled", outcome())
            self.assertIn(kept, outcome())
            move.write({"stands": Stands.FAILED, "release_verdict": Verdict.COMMITTED})
            move.write({"answer": {"outcome": Outcome.BACKGROUND_SERVICE_FAILED}})
            self.assertIn("Released, but", outcome())
            move.write({"stands": Stands.DONE, "answer": False})
            self.assertIn(live, outcome())
            move.copy({"stands": Stands.WORKING, "generation": "a-later-change", "release_review_id": False})
            self.assertNotIn(live, outcome())

    def test_testing_completion_does_not_show_a_live_release_time(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        testing: MoveRequest = review["testing_id"]
        production: MoveRequest = review["baseline_id"]
        ended = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        (testing | production).write(
            {"release_verdict": "committed", "ended_at": ended, "release_client_id": self.client["partner_id"].id}
        )
        timestamp = client_time(self.client["partner_id"], ended)
        self.assertIn(timestamp, production.client_progress or "")
        self.assertNotIn(timestamp, testing.client_progress or "")

    def test_request_shows_its_scheduled_time_without_a_raw_diagnostic(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        row: MoveRequest = review["baseline_id"]
        release = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=2)
        row.write(
            {
                "stands": Stands.WAITING,
                "retry_at": release,
                "waiting_for": "Release window",
                "release_client_id": self.client["partner_id"].id,
            }
        )
        with patch.object(requests, "executor_running", return_value=True):
            self.assertFalse(row.wait_reason)
            self.assertIn(client_time(self.client["partner_id"], release), row.client_progress or "")

    def test_the_accept_window_says_how_long_the_site_was_offline_last_time(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        previous = review["baseline_id"]
        previous.stands = Stands.WORKING
        old_attempt, resumed = records(self.env, AttemptRecord).create([{"request_id": previous.id}, {"request_id": previous.id}])
        started = datetime.now(UTC).replace(microsecond=0)
        measured = 42
        self.store.observe_pause(old_attempt.ids[0], True, started)
        self.store.leave_open(old_attempt.ids[0], "The worker stopped before reopening.")
        self.store.observe_pause(resumed.ids[0], True, started + timedelta(seconds=5))
        self.store.observe_pause(resumed.ids[0], False, started + timedelta(seconds=measured))
        previous.stands = Stands.DONE
        self.client["partner_id"].write({"launchplane_release_calendar_id": self.env.company["resource_calendar_id"].id})
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            measured_before = self._window("accept")
            previous.release_pause_seconds = 0
            ordinary = self._window("accept")
        self.assertIn(f"{measured} seconds", measured_before["means"])
        self.assertNotIn(f"{measured} seconds", ordinary["means"])

    def _accept_scheduled_release(self) -> MoveRequest:
        picked = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=2)
        with patch.object(release_reviews, "observe", return_value=self.reading):
            accepted = self._post("accept", release_at=picked)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        return records(self.env, MoveRequest).browse(accepted.json()["request"])

    def test_an_archived_sites_waiting_release_cannot_be_accepted_or_go_live(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            self.product.active = False
            self.assertEqual(self._post("accept").status_code, 404)
            asked = Asked(product=str(self.product.name), lane="testing", work=Work.MOVE, build=BUILD)
            with cast(TestCase, self).assertRaisesRegex(Refused, escape(SITE_ARCHIVED)):
                self.store.admit(asked, self.env.uid, "archived")
            self.product.active = True
            row = self._accept_scheduled_release()
        row.retry_at = False
        self.product.active = False
        self.assertIsNone(self.store.take_up(row.ids[0]))
        self.assertEqual(self.store.release_permission(str(row.generation)), RELEASE_HELD)
        self.product.active = True
        self.assertIsNone(self.store.release_permission(str(row.generation)))

    def test_archiving_during_a_release_still_lets_it_end_and_keep_its_retry(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
        row.release_at = row.retry_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The worker did not take the release.")
        row.release_original = self.production_source.container
        self.product.active = False
        answer = {"outcome": Outcome.NOT_UPDATED, "container_receiving_visitors": row.release_original, "error": NOT_FINISHED}
        self.store.end(taken.attempt, Stands.FAILED, answer, NOT_FINISHED, decided=Verdict.NONE)
        self.assertEqual((row.stands, row["replaced_by_id"].stands), (Stands.FAILED, Stands.WAITING))

    def test_a_client_can_still_reject_a_live_hotfix_after_its_site_is_archived(self) -> None:
        fixture, followup, _proof = self._hotfix_with_followup()
        self.env["launchplane.request"].create(
            [
                {
                    "product": self.product.name,
                    "product_id": self.product.id,
                    "lane": "production",
                    "work": Work.MOVE.value,
                    "build": followup.build,
                    "asked_by": "fixture",
                    "stands": Stands.WAITING.value,
                    "release_review_id": followup.id,
                }
            ]
        )
        self.product.active = False
        row = self._reject_hotfix(fixture.original["release_review_id"], fixture.active)
        self.assertEqual(row["rollback_to_id"], fixture.target)
        self.assertIsNotNone(self.store.take_up(row.ids[0]))

    def _change_time(self, **values: object) -> dict[str, Any]:
        opened = self._press("action_change_time")
        if "error" in opened:
            return opened
        window = [opened["result"]["res_id"]]
        self._call("launchplane.release.schedule", "write", window, values)
        return self._call("launchplane.release.schedule", "action_save", window)

    def test_whoever_accepted_can_move_their_release_or_start_it_now(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
            review: ReleaseReview = row["release_review_id"]
            decided = (review["decided_at"], review["decided_by_id"], self.store.accepted_release(str(row.generation)))
            self.assertTrue(self._record()["can_change_time"])
            later = cast(datetime, row.release_at) + timedelta(days=1)
            self.assertNotIn("error", self._change_time(start="pick", pick_at=str(later)))
            self.env.invalidate_all()
            self.assertEqual((row.release_at, row.retry_at, row.waiting_for), (later, later, "Release window"))
            self.assertIsNone(self.store.take_up(row.ids[0]))
            past = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=1)
            self.assertIn("error", self._change_time(start="pick", pick_at=str(past)))
            self.assertNotIn("error", self._change_time(start="now"))
        self.env.invalidate_all()
        self.assertEqual((row.release_at, row.retry_at, row.waiting_for), (False, False, False))
        kept = (review["decided_at"], review["decided_by_id"], self.store.accepted_release(str(row.generation)))
        self.assertEqual(kept, decided)
        self.assertIsNotNone(self.store.take_up(row.ids[0]))
        self.assertFalse(self._record()["can_change_time"])

    def test_the_time_cannot_change_once_the_release_started_even_from_an_open_window(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
        window = [self._press("action_change_time")["result"]["res_id"]]
        started = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(seconds=1)
        row.write({"release_at": started, "retry_at": started})
        self.assertIsNotNone(self.store.take_up(row.ids[0]))
        self._call("launchplane.release.schedule", "write", window, {"start": "now"})
        self.assertIn("error", self._call("launchplane.release.schedule", "action_save", window))
        self.assertIn("error", self._press("action_change_time"))
        self.env.invalidate_all()
        self.assertEqual((row.stands, row.release_at), (Stands.WORKING, started))

    def test_starting_now_still_waits_for_a_hold(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
        self.product.write({"releases_held": True})
        self.assertNotIn("error", self._change_time(start="now"))
        self.assertTrue(self._record()["can_change_time"], "The worker hasn't looked at it yet.")
        self.env.invalidate_all()
        self.assertIsNone(self.store.take_up(row.ids[0]))
        self.assertEqual((row.stands, row.error), (Stands.WAITING, RELEASE_HELD))
        self.assertTrue(self._record()["can_change_time"], "It hasn't started, so its time can still change.")
        later = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=5)
        self.assertNotIn("error", self._change_time(start="pick", pick_at=str(later)))
        self.env.invalidate_all()
        self.assertEqual((row.release_at, row.retry_at), (later, later))

    def test_an_older_window_never_undoes_a_newer_choice_of_time(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
        older = [self._press("action_change_time")["result"]["res_id"]]
        later = cast(datetime, row.release_at) + timedelta(days=1)
        self.assertNotIn("error", self._change_time(start="pick", pick_at=str(later)))
        self._call("launchplane.release.schedule", "write", older, {"start": "now"})
        self.assertIn("error", self._call("launchplane.release.schedule", "action_save", older))
        self.env.invalidate_all()
        self.assertEqual(row.release_at, later)

    def test_a_key_cannot_change_when_a_release_goes_live(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
        window = [self._press("action_change_time")["result"]["res_id"]]
        with patch.object(release_schedule, "has_browser_session", return_value=False):
            self.assertIn("error", self._press("action_change_time"))
            self.assertIn("error", self._call("launchplane.release.schedule", "action_save", window))
        self.assertTrue(row.release_at)

    def test_a_client_cannot_read_another_sites_hours_through_the_window(self) -> None:
        self._sign_in(self.client)
        hidden = self.product.copy({"name": "someone-elses", "client_id": self.other["partner_id"].id})
        created = self._call("launchplane.client.answer", "create", [{"question": 1, "decision": "accept", "product_id": hidden.id}])
        read = self._call("launchplane.client.answer", "read", created["result"], ["starts", "hours"])
        self.assertIn("error", read)

    def test_asking_again_keeps_the_time_the_client_picked_while_it_is_ahead(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
        review: ReleaseReview = row["release_review_id"]
        self.store.cancel(row.ids[0], self.env.uid)
        row.ended_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
        for picked, expected in (
            (row.release_at, row.release_at),
            (datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1), False),
        ):
            row.release_at = picked
            intent = self._testing_request(BUILD)
            intent.record_end(Stands.DONE)
            with self.subTest(expected=expected):
                release_reviews.retry_accepted_release(self.store, review, intent)
                again = review._request()  # pyright: ignore[reportPrivateUsage]
                self.assertNotEqual(again, row)
                self.assertEqual(again.release_at, expected)
            again.write({"stands": Stands.REPLACED, "release_review_id": False})

    def test_asking_twice_for_the_same_time_is_one_release(self) -> None:
        director = self._director()
        self.product.write({"client_id": director["partner_id"].id})
        at = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=3)
        asked = Asked(
            product=str(self.product.name),
            lane="testing",
            work=Work.MOVE,
            build=BUILD,
            release_changes="New invoice layout",
            release_at=at,
        )
        scope = (self.product.ids[0], director["partner_id"].id)
        first = self.store.admit(asked, director.ids[0], "first", release_scope=scope)
        self.assertEqual(first.release_at, at)
        self.assertEqual(self.store.admit(asked, director.ids[0], "second", release_scope=scope).id, first.id)
        self.assertEqual(self.store.admit(asked, director.ids[0], "first", release_scope=scope).id, first.id)
        other = asked.model_copy(update={"release_at": at + timedelta(hours=1)})
        with cast(TestCase, self).assertRaises(Refused):
            self.store.admit(other, director.ids[0], "third", release_scope=scope)

    def test_a_picked_time_never_holds_up_testing(self) -> None:
        intent = self._testing_request(BUILD)
        intent.release_at = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=3)
        self.assertIsNotNone(self.store.take_up(intent.ids[0]))

    def _kept_acceptance(self, review: ReleaseReview) -> ReleaseReview:
        return records(self.env, ReleaseReview).search([("reopened_review_id", "=", review.id)]).ensure_one()

    def test_a_client_can_reject_a_scheduled_release_they_accepted(self) -> None:
        self._sign_in(self.client)
        review = records(self.env, ReleaseReview).browse(self.number)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
            accepted_at, build = review["decided_at"], review.build
            newer = review.copy({"build": f"fixture@sha256:{'d' * 64}", "decision": False, "decided_by_id": False})
            rejected = self._post("reject", reason="The totals are wrong.")
            self.assertEqual(rejected.status_code, 200, rejected.text)
            self.assertEqual(self._post("reject", reason="The totals are wrong.").json(), rejected.json())
        self.assertEqual((rejected.json()["decision"], rejected.json()["request"]), ("reject", row.id))
        self.assertEqual((review.reason, review.build, review["decided_by_id"]), ("The totals are wrong.", build, self.client))
        kept = self._kept_acceptance(review)
        self.assertEqual((kept.decision, kept.build, kept["decided_by_id"]), ("accept", build, self.client))
        self.assertEqual(kept["decided_at"], accepted_at)
        self.assertEqual((row.stands, row["cancel_asked_by_id"]), (Stands.CANCELLED, self.client))
        self.assertIsNone(self.store.take_up(row.ids[0]))
        self.assertTrue(self.store.release_permission(str(row.generation)))
        self.assertEqual(current_review(review, self.product, self.client["partner_id"]), newer)
        opened = newer["testing_id"].with_user(self.client).action_review()
        self.assertEqual(opened["res_id"], 2 * newer.ids[0] + 1)

    def test_accepting_after_that_rejection_is_a_new_answer_and_never_revives_the_first(self) -> None:
        self._sign_in(self.client)
        review = records(self.env, ReleaseReview).browse(self.number)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            first = self._accept_scheduled_release()
            self.assertEqual(self._post("reject", reason="Not this week.").status_code, 200)
            kept = self._kept_acceptance(review)
            self.assertEqual((kept.decision, kept["decided_by_id"]), ("accept", self.client))
            self.assertTrue(self._record()["can_agree"])
            second = self._post(release_reviews.AFTER_ALL)
            self.assertEqual(second.status_code, 202, second.text)
            self.assertEqual(self._post(release_reviews.AFTER_ALL).json(), second.json(), "A press sent twice is one answer.")
        self.assertNotEqual(second.json()["review"], review.id)
        self.assertTrue(self.store.release_permission(str(first.generation)))
        self.assertNotEqual(second.json()["request"], first.id)
        self.assertEqual(first.stands, Stands.CANCELLED)

    def test_changing_an_answer_leaves_a_hotfix_of_the_same_build_alone(self) -> None:
        row = self._accept_release()
        review: ReleaseReview = row["release_review_id"]
        urgent = review.copy({"decision": False, "decided_by_id": False, "decided_at": False, "temporary_hotfix": True})
        shipped = row.copy(
            {
                "release_review_id": urgent.id,
                "release_client_id": row["release_client_id"].id,
                "generation": instance.new_generation(),
                "hotfix_hold_revision": "held",
                "stands": Stands.DONE,
                "release_verdict": Verdict.COMMITTED,
            }
        )
        with patch.object(release_reviews, "call_operation", self._socket):
            self.assertEqual(self._post("reject", reason="Not this week.").json()["error"], RELEASE_SWITCHING)
            self.assertEqual((review.decision, row.stands), ("accept", Stands.WAITING))
            shipped.write({"stands": Stands.WAITING, "release_verdict": False})
            self.assertEqual(self._post("reject", reason="Not this week.").status_code, 200)
            self.assertEqual((row.stands, shipped.stands), (Stands.CANCELLED, Stands.WAITING))
            release_reviews.reopen_rejected(self.store, review, self.client.ids[0], datetime.now(UTC))
        self.assertEqual(shipped.stands, Stands.WAITING)

    def test_a_release_rejected_after_acceptance_needs_a_new_answer(self) -> None:
        row = self._accept_release()
        review: ReleaseReview = row["release_review_id"]
        with patch.object(release_reviews, "call_operation", self._socket):
            taken = self.store.take_up(row.ids[0])
            if taken is None:
                self.fail("The worker could not take the accepted release.")
            self.store.end(taken.attempt, Stands.FAILED, None, "The production backup failed.", decided=Verdict.NONE)
            again = self._request_release_again("second-request")
            self._finish_testing(again, self.reading)
            retry = records(self.env, MoveRequest).browse(again["saved_answer"]["release_review"]["request"])
            self.assertEqual(self._post("reject", number=review.ids[0], reason="Not this week.").status_code, 200)
            self.assertEqual((row.stands, retry.stands), (Stands.FAILED, Stands.CANCELLED))
            status = release_reviews.review_status(self.env, again.ids[0], from_request=True)
            with patch.object(release_reviews, "call_operation", return_value=status):
                answer = release_reviews.project_review_answer(self.env, again.ids[0], again["saved_answer"]) or {}
            self.assertEqual(cast(dict[str, JsonValue], answer["release_review"])["decision"], "reject")
            third = self._request_release_again("third-request")
            self._finish_testing(third, self.reading)
            self.assertEqual(third["saved_answer"]["release_review"]["review"], review.id)
        waiting = fields.Domain([("product_id", "=", self.product.id), ("lane", "=", "production"), ("stands", "=", Stands.WAITING)])
        self.assertFalse(records(self.env, MoveRequest).search(waiting))

    def test_a_started_release_keeps_its_acceptance_and_says_so(self) -> None:
        row = self._accept_release()
        review: ReleaseReview = row["release_review_id"]
        said = release_reviews.client_release_message(RELEASE_STARTED, None)

        def refused() -> None:
            reply = self._post("reject", reason="Too late.")
            self.assertEqual(reply.status_code, 409)
            self.assertEqual(release_reviews.client_release_message(reply.json()["error"], None), said)
            outcome = release_reviews.release_outcome(review, row)
            self.assertTrue(outcome)
            record = self._record(review.ids[0])
            self.assertIn(outcome, record["details"])
            self.assertEqual(said in record["details"], row.stands != Stands.WAITING)
            # A start that is refused with the answer is rolled back, so the release still waits.
            self.assertEqual(record["can_refuse"], row.stands == Stands.WAITING)
            self.assertEqual((review.decision, row["release_review_id"]), ("accept", review))

        def start_before_the_lock(rows: models.BaseModel) -> None:
            self.store.take_up(row.ids[0])
            lock_requests(rows)

        with patch.object(release_reviews, "call_operation", self._socket):
            with patch.object(release_reviews, "lock_requests", side_effect=start_before_the_lock):
                refused()
            taken = self.store.take_up(row.ids[0])
            if taken is None:
                self.fail("The worker could not take the accepted release.")
            refused()
            self.assertIsNone(self.store.release_permission(str(row.generation)))
            self.store.end(taken.attempt, Stands.DONE, {"build": BUILD}, None, decided=Verdict.COMMITTED)
            refused()

    def _newer_review(self) -> tuple[ReleaseReview, ReleaseReading]:
        build = f"fixture@sha256:{'d' * 64}"
        tested = self._testing_request(build, requested=False)
        tested.write({"stands": Stands.DONE, "release_verdict": "committed", "ended_at": datetime.now(UTC).replace(tzinfo=None)})
        self._passed(self.backup, build)
        reading = replace(self.reading, proof=replace(self.proof, build=build), testing=str(tested.generation))
        with patch.object(release_reviews, "observe", return_value=reading):
            number = release_reviews.prepare_review(self.env, self.product, build, "Newer version")
        review = records(self.env, ReleaseReview).browse(number)
        review.emailed_at = datetime.now(UTC).replace(tzinfo=None)
        return review, reading

    def test_a_newer_version_takes_a_planned_releases_time_when_the_client_says_yes(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            planned = self._accept_scheduled_release()
            newer, reading = self._newer_review()
            with patch.object(release_reviews, "observe", return_value=reading):
                self.assertEqual(self._post("accept", number=newer.ids[0]).status_code, 409, "Nobody agreed to replace it.")
                self.assertEqual(planned.stands, Stands.WAITING)
                window = self._window("accept", newer.ids[0])
                self.assertEqual((window["start"], window["pick_at"]), ("pick", str(planned.release_at)))
                self.assertIn(client_time(self.client["partner_id"], cast(datetime, planned.release_at)), window["means"])
                self.assertNotIn("error", self._send(window))
        self.env.invalidate_all()
        row = newer._request()  # pyright: ignore[reportPrivateUsage]
        self.assertEqual((row.stands, row.release_at, row.retry_at), (Stands.WAITING, planned.release_at, planned.release_at))
        self.assertEqual((planned.stands, planned["replaced_by_id"]), (Stands.REPLACED, row))
        self.assertIsNone(self.store.take_up(planned.ids[0]))

    def test_a_window_with_the_old_time_never_replaces_a_release_that_was_moved(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            planned = self._accept_scheduled_release()
            newer, reading = self._newer_review()
            with patch.object(release_reviews, "observe", return_value=reading):
                window = self._window("accept", newer.ids[0])
                planned.release_at = cast(datetime, planned.release_at) + timedelta(days=1)
                self.assertIn("error", self._send(window))
        self.env.invalidate_all()
        self.assertEqual((planned.stands, newer.decision), (Stands.WAITING, False))

    def test_a_planned_release_that_changed_behind_the_window_is_never_replaced(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            planned = self._accept_scheduled_release()
            newer, reading = self._newer_review()
            with patch.object(release_reviews, "observe", return_value=reading):
                window = self._window("accept", newer.ids[0])
                planned.write({"release_at": False, "retry_at": False})
                self.assertIsNotNone(self.store.take_up(planned.ids[0]))
                self.assertIn("error", self._send(window))
        self.env.invalidate_all()
        self.assertEqual((planned.stands, newer.decision), (Stands.WORKING, False))

    def test_nobody_else_can_change_when_a_clients_release_goes_live(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
        at = row.release_at
        self._sign_in(self.other)
        self.assertIn("error", self._press("action_change_time"))
        self.other.write({"partner_id": self.client["partner_id"].id})
        self.assertFalse(self._record()["can_change_time"])
        self.assertIn("error", self._press("action_change_time"))
        forged = {"request_id": row.id, "product_id": self.product.id, "start": "now"}
        window = self._call("launchplane.release.schedule", "create", [forged])["result"]
        self.assertIn("error", self._call("launchplane.release.schedule", "action_save", window))
        self.env.invalidate_all()
        self.assertEqual(row.release_at, at)

    def _finish_testing(self, row: MoveRequest, reading: ReleaseReading | Exception, *, done: bool = True) -> None:
        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The testing request was not taken up.")
        with patch.object(release_reviews, "observe") as observe:
            if isinstance(reading, Exception):
                observe.side_effect = reading
            else:
                testing = reading.testing if row.work == Work.CHECK else str(row.generation)
                observe.return_value = replace(reading, testing=testing)
            self.assertTrue(
                self.store.end(
                    taken.attempt,
                    Stands.DONE if done else Stands.FAILED,
                    {"build": row.build},
                    None if done else "The test failed.",
                    decided=Verdict.COMMITTED if done and row.work != Work.CHECK else Verdict.NONE,
                )
            )
        row.invalidate_recordset()

    def test_prelaunch_releases_use_standing_acceptance_until_the_first_client_accepted_switch(self) -> None:
        director = self._director()
        admin = self.env.ref("base.user_admin")
        with cast(TestCase, self).assertRaises(AccessError):
            self.product.with_user(admin).write({"production_use": PRELAUNCH})
        self.product.with_user(director).write({"production_use": PRELAUNCH})
        with cast(TestCase, self).assertRaises(AccessError):
            self.product.with_user(admin).write({"production_use": FIRST_LIVE_RELEASE})

        release = self._queue_prelaunch_release()
        initial = self.store.accepted_release(str(release.generation))
        self.assertTrue(initial and initial.prelaunch)
        standing: ReleaseReview = release["release_review_id"]
        self.assertEqual(standing["decided_by_id"], director)
        self.assertFalse(standing["notice_id"])
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            self.assertEqual(self._post("accept", number=standing.ids[0]).status_code, 404)
        self.assertIsNone(self.store.release_permission(str(release.generation)))
        attempt = self.store.take_up(release.ids[0])
        if attempt is None:
            raise AssertionError("The worker could not take the prelaunch release.")
        self.store.end(attempt.attempt, Stands.FAILED, None, "The private check failed.", decided=Verdict.NONE)
        retry = self._queue_prelaunch_release()
        self.assertNotEqual(retry, release)
        self._finish_production(retry)
        release = retry
        self.assertEqual(self.product.production_use, PRELAUNCH)

        self.product.with_user(director).write({"production_use": FIRST_LIVE_RELEASE})
        self.assertIsNotNone(self.store.release_permission(str(release.generation)))
        serving = self.production_source.model_copy(
            update={"build": BUILD, "generation": release.generation, "data_set": "before-live"}
        )
        proof = self._rollback_proof(serving, BUILD, "first-live")
        reading = replace(self.reading, proof=proof, baseline=BUILD, original=str(release.generation))
        testing = self._testing_request(BUILD)
        with (
            patch.object(release_reviews, "try_lane_turn", return_value=True),
        ):
            self._finish_testing(testing, reading)
        reading = replace(reading, testing=str(testing.generation))
        review = records(self.env, ReleaseReview).browse(testing["saved_answer"]["release_review"]["review"])
        self.assertTrue(review["notice_id"])
        self.assertFalse(review.decision)
        self.assertFalse(review._request())  # pyright: ignore[reportPrivateUsage]
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=reading),
        ):
            accepted = self._post("accept", number=review.ids[0])
        self.assertEqual(accepted.status_code, 202, accepted.text)
        live_release = records(self.env, MoveRequest).browse(accepted.json()["request"])
        binding = self.store.accepted_release(str(live_release.generation))
        if binding is None:
            raise AssertionError("The Client's first live release lost its authority.")
        self.assertTrue(binding.first_live_release)
        self.assertFalse(binding.prelaunch)
        self.assertEqual(review["decided_by_id"], self.client)
        with cast(TestCase, self).assertRaises(ValidationError):
            self.product.with_user(director).write({"production_use": PRELAUNCH})
        self.assertEqual(self.product.production_use, FIRST_LIVE_RELEASE)
        self._finish_production(live_release, data_set="live")
        self.assertEqual(self.product.production_use, LIVE)
        with cast(TestCase, self).assertRaises(ValidationError):
            self.product.with_user(director).write({"production_use": PRELAUNCH})
        self.assertIsNotNone(self.store.release_permission(str(release.generation)))

    def test_only_the_director_can_put_a_wrong_stage_right(self) -> None:
        director = self._director()
        admin = self.env.ref("base.user_admin")
        self.assertEqual(self.product.production_use, LIVE)
        for stage in (FIRST_LIVE_RELEASE, LIVE, PRELAUNCH, LIVE, FIRST_LIVE_RELEASE, PRELAUNCH, FIRST_LIVE_RELEASE):
            with self.subTest(before=self.product.production_use, picked=stage):
                with cast(TestCase, self).assertRaises(AccessError):
                    self.product.with_user(admin).write({"production_use": stage})
                self.product.with_user(director).write({"production_use": stage})
                self.assertEqual(self.product.production_use, stage)

    def test_a_client_accepted_release_waits_out_a_wrong_stage(self) -> None:
        release = self._accept_release()
        director = self._director()
        generation = str(release.generation)
        self.product.with_user(director).write({"production_use": FIRST_LIVE_RELEASE})
        self.assertTrue(self.store.release_permission(generation))
        with cast(TestCase, self).assertRaises(ValidationError):
            self.product.with_user(director).write({"production_use": PRELAUNCH})
        self.product.with_user(director).write({"production_use": LIVE})
        self.assertIsNone(self.store.release_permission(generation))
        self._finish_production(release)
        self.product.with_user(director).write({"production_use": FIRST_LIVE_RELEASE})
        with cast(TestCase, self).assertRaises(ValidationError):
            self.product.with_user(director).write({"production_use": PRELAUNCH})

    def test_a_review_opened_on_another_stage_cannot_be_accepted(self) -> None:
        director = self._director()
        self._sign_in(self.client)
        review = records(self.env, ReleaseReview).browse(self.number)
        releases = fields.Domain([("product_id", "=", self.product.id), ("lane", "=", "production")])
        before = records(self.env, MoveRequest).search(releases)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            for stage in (FIRST_LIVE_RELEASE, PRELAUNCH):
                self.product.with_user(director).write({"production_use": stage})
                self.assertIn(self._post("accept").status_code, (404, 409))
                self.assertFalse(review.decision)
                self.assertEqual(records(self.env, MoveRequest).search(releases), before)
            self.product.with_user(director).write({"production_use": LIVE})
            self.assertEqual(self._post("accept").status_code, 202)

    def test_a_prelaunch_release_never_starts_on_a_site_set_live(self) -> None:
        director = self._director()
        self.product.with_user(director).write({"production_use": PRELAUNCH})
        release = self._queue_prelaunch_release()
        self.assertIsNone(self.store.release_permission(str(release.generation)))
        self.product.with_user(director).write({"production_use": LIVE})
        self.assertTrue(self.store.release_permission(str(release.generation)))

    def test_director_as_client_completes_the_first_live_release_from_testing(self) -> None:
        director = self._director()
        self.product.sudo().write({"client_id": director["partner_id"].id})
        self.product.with_user(director).write({"production_use": PRELAUNCH})
        prelaunch = self._queue_prelaunch_release()
        self._finish_production(prelaunch)
        asked = Asked(product=str(self.product.name), lane="testing", work=Work.MOVE, build=BUILD, release_changes="First live")
        model = records(self.env, MoveRequest)
        early = model.browse(self.store.admit(asked, self.env.uid, "prelaunch-intent").id)
        self.product.with_user(director).write({"production_use": FIRST_LIVE_RELEASE})
        release_reviews.reconcile_opening(self.store)
        self.assertEqual(early.stands, Stands.FAILED)
        self.assertFalse(early["release_review_id"])
        serving = self.production_source.model_copy(
            update={"build": BUILD, "generation": prelaunch.generation, "data_set": "before-live"}
        )
        proof = self._rollback_proof(serving, BUILD, "first-live")
        reading = replace(self.reading, proof=proof, baseline=BUILD, original=str(prelaunch.generation))

        self._refresh_without_release_intent()

        check_asked = Asked(product=asked.product, lane="testing", work=Work.CHECK, build=BUILD)
        checks = [("product_id", "=", self.product.id), ("work", "=", Work.CHECK)]
        self.product.with_user(director).write({"releases_held": True})
        held = model.browse(self.store.admit(asked, self.env.uid, "first-live-held", agent=True).id)
        self._open_release(held, reading)
        self.assertEqual((held.stands, held["saved_error"]), (Stands.FAILED, RELEASE_HELD))
        self.assertEqual(held["saved_answer"]["release_review"]["next_actor"], "Control administrator")
        self.assertFalse(
            records(self.env, ReleaseReview).search(
                [("product_id", "=", self.product.id), ("production_use", "=", FIRST_LIVE_RELEASE)]
            )
        )
        self.product.with_user(director).write({"releases_held": False})
        live_release = model.browse(self.store.admit(asked, self.env.uid, "first-live-request", agent=True).id)
        self._open_release(live_release, InvitationCheck(check_asked))
        check = model.search(checks, order="id desc", limit=1)
        self.assertEqual(live_release["saved_answer"]["release_review"]["check"], check.id)
        with patch.object(release_reviews, "observe", side_effect=AssertionError("The check had not finished.")):
            release_reviews.retry_due_opening(self.store)
        self._finish_testing(check, AssertionError("The check must not open a release by itself."))
        self._open_release(live_release, reading)
        review: ReleaseReview = live_release["release_review_id"]
        self.assertEqual(review["decided_by_id"], director)
        self.assertEqual(review["client_id"], director["partner_id"])
        self.assertFalse(review["notice_id"])

        binding = self.store.accepted_release(str(live_release.generation))
        if binding is None:
            raise AssertionError("The First live release lost the Director's acceptance.")
        self.assertTrue(binding.first_live_release)
        self.assertEqual(binding.invitation.build, asked.build)

        self.product.with_user(director).write({"releases_held": True})
        self.assertEqual(self.store.release_permission(str(live_release.generation)), RELEASE_HELD)
        self.product.with_user(director).write({"releases_held": False})
        self.assertIsNone(self.store.release_permission(str(live_release.generation)))

        self.assertEqual(self.product.production_use, FIRST_LIVE_RELEASE)
        self._finish_production(live_release, data_set="live")
        self.assertEqual(self.product.production_use, LIVE)

        self._refresh_without_release_intent()

    def test_live_director_client_can_retry_a_failed_release_of_the_exact_tested_build(self) -> None:
        director = self._director()
        self.product.write({"client_id": director["partner_id"].id})
        asked = Asked(product=str(self.product.name), lane="testing", work=Work.MOVE, build=BUILD, release_changes="Next build")

        def request_release(key: str) -> MoveRequest:
            row = records(self.env, MoveRequest).browse(self.store.admit(asked, self.env.uid, key, agent=True).id)
            self._open_release(row, self.reading)
            return row

        queued = request_release("next-live")
        self.assertEqual(queued["release_review_id"]["decided_by_id"], director)
        self.assertEqual(queued.build, asked.build)
        self.assertFalse(queued["release_review_id"]["notice_id"])
        self.product.write({"releases_held": True})
        self.assertEqual(self.store.release_permission(str(queued.generation)), RELEASE_HELD)
        self.product.write({"releases_held": False})
        self.assertIsNone(self.store.release_permission(str(queued.generation)))
        attempt = self.store.take_up(queued.ids[0])
        if attempt is None:
            raise AssertionError("The worker could not take the Live release.")
        self.store.end(attempt.attempt, Stands.FAILED, None, "The private check failed.", decided=Verdict.NONE)
        self._finish_production(request_release("retry-live"))

    def _accept_release(self) -> MoveRequest:
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            accepted = self._post("accept")
        self.assertEqual(accepted.status_code, 202, accepted.text)
        return records(self.env, MoveRequest).browse(accepted.json()["request"])

    def _request_release_again(self, key: str) -> MoveRequest:
        name = str(self.product.name)
        named: dict[str, Any] = {"run": 123} if self.store.description(self.product).publishing_source else {"build": BUILD}
        asked = Asked(product=name, lane="testing", work=Work.MOVE, release_changes="Next build", **named)
        with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(BUILD, COMMIT)):
            return records(self.env, MoveRequest).browse(self.store.admit(asked, self.env.uid, key, agent=True).id)

    def test_client_acceptance_survives_repeated_failures_before_switching(self) -> None:
        queued = self._accept_release()
        review: ReleaseReview = queued["release_review_id"]
        accepted_at = review["decided_at"]
        for attempt_number in range(2):
            failed = queued
            taken = self.store.take_up(failed.ids[0])
            if taken is None:
                raise AssertionError("The worker could not take the accepted production request.")
            self.store.end(taken.attempt, Stands.FAILED, None, "The production backup failed.", decided=Verdict.NONE)

            testing = self._request_release_again(f"client-retry-{attempt_number}")
            self._finish_testing(testing, self.reading)
            result = testing["saved_answer"]["release_review"]
            self.assertIn("request", result, result)
            queued = records(self.env, MoveRequest).browse(result["request"])
            self.assertNotEqual(queued, failed)
            self.assertEqual(queued["release_review_id"], review)
            self.assertEqual(queued["asked_by_id"], self.client)
            self.assertEqual(queued.build, BUILD)
            self.assertEqual(review["decided_at"], accepted_at)
            self.assertIsNone(self.store.release_permission(str(queued.generation)))
        self._finish_production(queued)

    def test_a_failed_release_gets_a_new_review_after_production_changes(self) -> None:
        failed = self._accept_release()
        attempt = self.store.take_up(failed.ids[0])
        if attempt is None:
            raise AssertionError("The worker could not take the accepted production request.")
        self.store.end(attempt.attempt, Stands.FAILED, None, "The production backup failed.", decided=Verdict.NONE)
        baseline = records(self.env, MoveRequest).create(
            {
                "product": self.product.name,
                "product_id": self.product.id,
                "lane": "production",
                "build": BASELINE,
                "work": Work.MOVE,
                "stands": Stands.DONE,
                "release_verdict": Verdict.COMMITTED,
            }
        )
        intent = self._request_release_again("changed-production")
        self._finish_testing(intent, replace(self.reading, original=str(baseline.generation)))
        result = intent["saved_answer"]["release_review"]
        self.assertIn("review", result, result)
        review = records(self.env, ReleaseReview).browse(result["review"])
        self.assertNotEqual(review, failed["release_review_id"])
        self.assertFalse(review.decision)
        self.assertEqual(review["baseline_id"], baseline)
        self.assertFalse(failed["replaced_by_id"])

    def test_routine_refresh_does_not_requeue_a_cancelled_production_release(self) -> None:
        earlier_intent = self._testing_request(BUILD)
        earlier_intent.record_end(Stands.DONE)
        cancelled = self._accept_release()
        self.assertIsNotNone(self.store.cancel(cancelled.ids[0], self.env.uid))
        refresh = self._testing_request(BUILD, refresh=True)
        self._finish_testing(refresh, self.reading)
        self.assertFalse(cancelled["replaced_by_id"])
        production = records(self.env, MoveRequest).search([("release_review_id", "=", cancelled["release_review_id"].id)])
        self.assertEqual(production, cancelled)

    def test_testing_move_requested_before_cancellation_does_not_revive_the_release(self) -> None:
        cancelled = self._accept_release()
        earlier_intent = self._testing_request(BUILD)
        self.assertIsNotNone(self.store.cancel(cancelled.ids[0], self.env.uid))
        self._finish_testing(earlier_intent, self.reading)
        self.assertFalse(cancelled["replaced_by_id"])

    def test_a_new_request_reuses_acceptance_after_cancellation_before_switching(self) -> None:
        cancelled = self._accept_release()
        self.assertIsNotNone(self.store.cancel(cancelled.ids[0], self.env.uid))
        self.assertEqual(cancelled.stands, Stands.CANCELLED)
        intent = self._request_release_again("after-cancel")
        refresh = self._testing_request(BASELINE, refresh=True)
        refresh.write({"agent_move": True, "build": False})
        self._finish_testing(intent, self.reading)
        result = intent["saved_answer"]["release_review"]
        self.assertNotEqual(result.get("request"), cancelled.id, result)
        self.assertIn("request", result, result)
        retried = records(self.env, MoveRequest).browse(result["request"])
        self.assertEqual(retried.stands, Stands.WAITING)
        self.assertEqual(retried["release_review_id"], cancelled["release_review_id"])
        self.assertEqual(cancelled["replaced_by_id"], retried)
        self.assertEqual(refresh.stands, Stands.WAITING)

    def test_an_unknown_switch_needs_a_new_client_review(self) -> None:
        failed = self._accept_release()
        attempt = self.store.take_up(failed.ids[0])
        if attempt is None:
            raise AssertionError("The worker could not take the accepted production request.")
        self.assertIsNotNone(self.store.give_up(failed.ids[0], attempt.attempt))
        intent = self._request_release_again("unknown-switch")
        self._finish_testing(intent, self.reading)
        result = intent["saved_answer"]["release_review"]
        self.assertIn("review", result, result)
        review = records(self.env, ReleaseReview).browse(result["review"])
        self.assertNotEqual(review, failed["release_review_id"])
        self.assertFalse(review.decision)
        self.assertNotIn("request", result)
        self.assertFalse(failed["replaced_by_id"])

    def _refresh_without_release_intent(self) -> None:
        refresh = self._testing_request(BUILD, refresh=True)
        self._finish_testing(refresh, AssertionError("A routine testing refresh must not request production."))
        self.assertFalse(refresh["saved_answer"].get("release_review"))

    def _release_the_requested_build(self, *, client_decides: bool = False) -> MoveRequest:
        release = self._request_release_again("requested-release")
        if client_decides:
            self._finish_testing(release, self.reading)
            self._sign_in(self.client)
            reading = replace(self.reading, testing=str(release.generation))
            with (
                patch.object(release_reviews, "call_operation", self._socket),
                patch.object(release_reviews, "observe", return_value=reading),
            ):
                accepted = self._post("accept", number=release["saved_answer"]["release_review"]["review"])
            self.assertEqual(accepted.status_code, 202, accepted.text)
            release = records(self.env, MoveRequest).browse(accepted.json()["request"])
        else:
            self._open_release(release, self.reading)
        self._finish_production(release)
        return release

    def _put_a_newer_build_in_production(self) -> ReleaseReading:
        newer = records(self.env, MoveRequest).create(
            {
                "product": self.product.name,
                "product_id": self.product.id,
                "lane": "production",
                "build": BASELINE,
                "work": Work.MOVE,
                "stands": Stands.DONE,
                "release_verdict": Verdict.COMMITTED,
            }
        )
        return replace(self.reading, original=str(newer.generation))

    def _check_a_refresh_requests_no_release(self, reading: ReleaseReading) -> None:
        self._finish_testing(self._testing_request(BUILD, requested=False), reading)
        reviews = records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)])
        production = fields.Domain([("product_id", "=", self.product.id), ("lane", "=", "production")])
        releases = records(self.env, MoveRequest).search(production)
        refresh = self._testing_request(BUILD, refresh=True)
        self._finish_testing(refresh, reading)
        self.assertEqual(records(self.env, MoveRequest).search(production), releases, refresh["saved_answer"])
        self.assertEqual(records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)]), reviews)
        self.assertFalse(refresh["saved_answer"].get("release_review"))

    def _start_going_live(self) -> models.BaseModel:
        director = self._director()
        for stage in (PRELAUNCH, FIRST_LIVE_RELEASE):
            self.product.with_user(director).write({"production_use": stage})
        return director

    def _expire(self, review: int) -> None:
        expired = datetime.now(UTC).replace(tzinfo=None) - release_reviews.REVIEW_WINDOW
        records(self.env, ReleaseReview).browse(review)["invited_at"] = expired

    def test_refreshing_a_released_build_put_back_on_testing_asks_the_client_nothing(self) -> None:
        self._start_going_live()
        self._release_the_requested_build(client_decides=True)
        self.assertEqual(self.product.production_use, LIVE)
        self._check_a_refresh_requests_no_release(self._put_a_newer_build_in_production())

    def test_refreshing_a_released_build_put_back_on_testing_releases_nothing_for_a_director_client(self) -> None:
        director = self._start_going_live()
        self.product.write({"client_id": director["partner_id"].id})
        self._release_the_requested_build()
        self.assertEqual(self.product.production_use, LIVE)
        self._check_a_refresh_requests_no_release(self._put_a_newer_build_in_production())

    def test_refreshing_a_released_build_put_back_on_testing_releases_nothing_in_prelaunch(self) -> None:
        self.product.with_user(self._director()).write({"production_use": PRELAUNCH})
        self._release_the_requested_build()
        self._check_a_refresh_requests_no_release(self._put_a_newer_build_in_production())

    def test_a_refresh_does_not_restart_a_cancelled_prelaunch_release(self) -> None:
        director = self._director()
        self.product.with_user(director).write({"production_use": PRELAUNCH})
        cancelled = self._queue_prelaunch_release()
        self.assertIsNotNone(self.store.cancel(cancelled.ids[0], self.env.uid))
        self._check_a_refresh_requests_no_release(self.reading)
        self.product.with_user(director).write({"production_use": FIRST_LIVE_RELEASE})
        self._check_a_refresh_requests_no_release(self.reading)

    def test_going_live_needs_its_own_request_after_a_held_prelaunch_one(self) -> None:
        director = self._director()
        self.product.with_user(director).write({"production_use": PRELAUNCH, "releases_held": True})
        self._open_release(self._request_release_again("held-prelaunch"), self.reading)
        self.product.with_user(director).write({"production_use": FIRST_LIVE_RELEASE, "releases_held": False})
        reviews = records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)])
        self._finish_testing(self._testing_request(BUILD, refresh=True), self.reading)
        self.assertEqual(records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)]), reviews)

    def test_a_refresh_renews_an_open_review_and_leaves_an_expired_one(self) -> None:
        intent = self._testing_request(BUILD)
        self._finish_testing(intent, self.reading)
        opened = intent["saved_answer"]["release_review"]["review"]
        refresh = self._testing_request(BUILD, refresh=True)
        self._finish_testing(refresh, self.reading)
        renewed = refresh["saved_answer"]["release_review"]["review"]
        self.assertNotEqual(renewed, opened)
        self._finish_testing(self._testing_request(BUILD, refresh=True), Stopped("The serving release could not be read."))
        self._expire(renewed)
        self._check_a_refresh_requests_no_release(self.reading)

    def test_a_refresh_does_not_replace_the_review_of_a_newer_requested_build(self) -> None:
        self._finish_testing(self._testing_request(BUILD), self.reading)
        newer = self._testing_request(BASELINE)
        self._finish_testing(newer, replace(self.reading, proof=self._rollback_proof(self.production_source, BASELINE, "newer")))
        self.assertIn("review", newer["saved_answer"]["release_review"])
        self._check_a_refresh_requests_no_release(self.reading)

    def test_a_refresh_does_not_renew_a_review_that_expired_while_it_read_the_hosts(self) -> None:
        intent = self._testing_request(BUILD)
        self._finish_testing(intent, self.reading)
        refresh = self._testing_request(BUILD, refresh=True)
        taken = self.store.take_up(refresh.ids[0])
        if taken is None:
            raise AssertionError("The refresh was not taken up.")
        reviews = records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)])

        def read_slowly(*_args: object, **_kwargs: object) -> ReleaseReading:
            self._expire(intent["saved_answer"]["release_review"]["review"])
            return replace(self.reading, testing=str(refresh.generation))

        with patch.object(release_reviews, "observe", side_effect=read_slowly):
            self.assertTrue(self.store.end(taken.attempt, Stands.DONE, {"build": BUILD}, None, decided=Verdict.COMMITTED))
        self.assertEqual(records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)]), reviews)

    def _needs_check(self) -> InvitationCheck:
        return InvitationCheck(Asked(product=str(self.product.name), lane="testing", work=Work.CHECK, build=BUILD))

    def _wait_to_open(self) -> MoveRequest:
        self.product.write({"client_id": self._director()["partner_id"].id})
        waiting = self._request_release_again("waiting-for-the-host")
        self._open_release(waiting, RefreshWaiting("The host did not answer.", "Testing operator"))
        self.assertEqual(waiting.stands, Stands.WAITING)
        return waiting

    def _unopened_release(self) -> MoveRequest:
        row = self._testing_request(BUILD, lane="production")
        self.assertTrue(requests.is_unopened_release(row))
        return row

    def test_one_yes_never_leads_to_two_releases(self) -> None:
        admin = self._director()
        self.product.write({"client_id": admin["partner_id"].id})
        first = self._request_release_again("planned")
        first.release_at = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=3)
        self._open_release(first, self.reading)
        asked = Asked(
            product=str(self.product.name),
            lane="testing",
            work=Work.MOVE,
            build=f"fixture@sha256:{'d' * 64}",
            release_changes="Newer",
            release_at=cast(datetime, first.release_at).replace(tzinfo=UTC),
        )
        agreed = asked.model_copy(update={"release_replaces": first.id})
        director, scope = admin.ids[0], (self.product.ids[0], admin["partner_id"].id)
        with cast(TestCase, self).assertRaises(Refused):
            self.store.admit(asked, director, "unasked", release_scope=scope)
        first.write({"attempt_ids": [fields.Command.create({})]})
        with cast(TestCase, self).assertRaises(Refused):
            self.store.admit(agreed, director, "too-late", release_scope=scope)
        first["attempt_ids"].unlink()
        self.assertEqual(first.stands, Stands.WAITING)
        newer = records(self.env, MoveRequest).browse(self.store.admit(agreed, director, "agreed", release_scope=scope).id)
        self.assertEqual((first.stands, first["replaced_by_id"], newer.stands), (Stands.REPLACED, newer, Stands.WAITING))
        self.assertIsNone(self.store.take_up(first.ids[0]))
        self.assertEqual(
            self.store.admit(agreed, director, "agreed", release_scope=scope).id, newer.id, "A repeated yes is one release."
        )
        newer.record_end(Stands.CANCELLED)
        with cast(TestCase, self).assertRaises(Refused):
            self.store.admit(agreed, director, "gone", release_scope=scope)

    def test_a_hotfix_goes_ahead_of_a_release_that_has_not_opened(self) -> None:
        _, reading = self._tested_hotfix(records(self.env, ReleaseReview).browse(self.number))
        actor = self.env(user=self._director().ids[0], su=False)
        self._unopened_release()
        values: dict[str, JsonValue] = {"product": str(self.product.name), "build": BASELINE, "reason": "Outage", "key": "repair"}
        with patch.object(hotfix, "observe", return_value=reading):
            reply = hotfix.hotfix_from_session(actor, values)
        self.assertEqual(reply.status, 202, reply.body)

    def test_going_back_goes_ahead_of_a_release_that_has_not_opened(self) -> None:
        fixture = self._rollback_fixture()
        actor = self.env(user=self._director().ids[0], su=False)
        self._unopened_release()
        with patch.object(rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)):
            reply = rollback.rollback_from_session(actor, self._rollback_args(fixture.original))
        self.assertEqual(reply.status, 202, reply.body)

    def test_a_release_that_has_not_opened_holds_up_no_other_work(self) -> None:
        self._wait_to_open()
        other = self._testing_request(BASELINE, requested=False, lane="production")
        self.assertTrue(self.store.take_up(other.ids[0]))
        moved = Asked(product=str(self.product.name), lane="testing", work=Work.MOVE, build=BUILD)
        self.assertTrue(self.store.take_up(self.store.admit(moved, self.env.uid, "fix", agent=True).id))

    def _check_it_ends_unread(self, waiting: MoveRequest) -> None:
        waiting["retry_at"] = False
        with patch.object(release_reviews, "observe", side_effect=AssertionError("Production had already changed.")):
            release_reviews.retry_due_opening(self.store)
        self.assertEqual(waiting.stands, Stands.FAILED)
        self.assertFalse(waiting["release_review_id"])
        self.assertTrue(waiting["saved_error"])
        self.assertEqual(waiting["saved_answer"]["release_review"]["next_actor"], "Release requester")

    def test_a_release_ends_when_production_changed_before_it_opened(self) -> None:
        waiting = self._wait_to_open()
        self._put_a_newer_build_in_production()
        with cast(TestCase, self).assertRaisesRegex(Refused, str(waiting.id)):
            self._request_release_again("after-the-change")
        self._check_it_ends_unread(waiting)
        self.assertNotEqual(self._request_release_again("once-it-ended"), waiting)

    def test_a_release_never_opens_over_a_later_retirement(self) -> None:
        self.product.with_user(self._director()).write({"production_use": PRELAUNCH})
        release = self._served_rehearsal()
        waiting = self._request_release_again("before-retirement")
        store, retirement = self._retirement(release, "retire")
        taken = store.take_up(retirement.ids[0])
        if taken is None:
            raise AssertionError("The retirement was held up.")
        self.assertTrue(store.end(taken.attempt, Stands.DONE, {}, None))
        with patch.object(release_reviews, "observe", side_effect=AssertionError("Production had already changed.")):
            release_reviews.retry_due_opening(store)
        self.assertEqual(waiting.stands, Stands.FAILED)

    def test_a_late_reading_leaves_a_scheduled_release_alone(self) -> None:
        waiting = self._wait_to_open()
        waiting["retry_at"] = False
        planned = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=3)

        def read_slowly(*_args: object, **_kwargs: object) -> ReleaseReading:
            waiting["retry_at"] = False
            self._open_release(waiting, self.reading)
            waiting["retry_at"] = planned
            return self.reading

        with patch.object(release_reviews, "observe", side_effect=read_slowly):
            release_reviews.retry_due_opening(self.store)
        self.assertEqual(waiting.retry_at, planned)

    def test_a_release_waiting_on_a_stuck_refresh_says_who_acts(self) -> None:
        waiting = self._wait_to_open()
        waiting["retry_at"] = False
        self._open_release(waiting, self._needs_check())
        refresh = records(self.env, MoveRequest).browse(waiting["saved_answer"]["release_review"]["check"])
        with patch.object(requests, "executor_running", return_value=True):
            self.assertNotEqual(waiting.next_actor, "Storage operator")
            refresh.write({"error": "The backup store is offline.", "waiting_for": "Storage operator"})
            waiting.invalidate_recordset()
            self.assertEqual(waiting.next_actor, "Storage operator")
            self.assertNotIn(refresh["saved_error"], waiting.wait_reason or "")

    def test_a_release_asked_for_before_the_update_says_to_ask_again(self) -> None:
        self.product.write({"client_id": self._director()["partner_id"].id})
        earlier = self._testing_request(BUILD)
        production = fields.Domain([("product_id", "=", self.product.id), ("lane", "=", "production")])
        releases = records(self.env, MoveRequest).search(production)
        self._finish_testing(earlier, self.reading)
        answer = earlier["saved_answer"]["release_review"]
        self.assertTrue(answer["waiting"])
        self.assertEqual(answer["next_actor"], "Release requester")
        self.assertEqual(records(self.env, MoveRequest).search(production), releases)

    def test_a_request_for_a_changed_stage_is_never_answered_by_the_old_one(self) -> None:
        director = self._director()
        self.product.write({"client_id": director["partner_id"].id})
        self.product.with_user(director).write({"production_use": PRELAUNCH})
        self._request_release_again("prelaunch")
        self.product.with_user(director).write({"production_use": FIRST_LIVE_RELEASE})
        with cast(TestCase, self).assertRaises(Refused):
            self._request_release_again("going-live")

    def test_a_release_moves_only_once_its_acceptance_is_recorded(self) -> None:
        testing = fields.Domain([("product_id", "=", self.product.id), ("lane", "=", "testing")])
        earlier = records(self.env, MoveRequest).search(testing)
        waiting = self._wait_to_open()
        self.assertEqual(waiting.lane, "production")
        waiting["retry_at"] = False
        self.assertIsNone(self.store.take_up(waiting.ids[0]))
        self.assertIsNone(self.store.accepted_release(str(waiting.generation)))
        self.assertTrue(self.store.release_permission(str(waiting.generation)))
        self.assertFalse(cancellation_permission(self.env(user=self.product["client_id"]["user_ids"].ids[0], su=False), waiting))
        self._open_release(waiting, self.reading)
        self.assertEqual(waiting["release_review_id"]["testing_id"].generation, self.reading.testing)
        self.assertFalse(waiting["saved_error"] or waiting.waiting_for or waiting["saved_answer"])
        self._finish_production(waiting)
        self.assertEqual(records(self.env, MoveRequest).search(testing), earlier)

    def test_a_release_ends_when_its_version_did_not_pass_on_fresh_data(self) -> None:
        waiting = self._wait_to_open()
        waiting["retry_at"] = False
        self._open_release(waiting, self._needs_check())
        refresh = records(self.env, MoveRequest).browse(waiting["saved_answer"]["release_review"]["check"])
        with patch.object(requests, "executor_running", return_value=True):
            self.assertTrue(waiting.wait_reason)
            self.assertFalse(waiting.expected_by)
        self._finish_testing(refresh, self.reading, done=False)
        release_reviews.reconcile_opening(self.store)
        self.assertEqual(waiting.stands, Stands.FAILED)
        self.assertIn(refresh["saved_error"], waiting["saved_error"])

    def test_a_refresh_opens_the_review_for_a_new_request_of_a_build_released_before(self) -> None:
        director = self._director()
        self.product.with_user(director).write({"production_use": PRELAUNCH})
        released = self._queue_prelaunch_release()
        self._finish_production(released)
        self.product.with_user(director).write({"production_use": FIRST_LIVE_RELEASE})
        reading = replace(self.reading, baseline=BUILD, original=str(released.generation))
        intent = self._request_release_again("going-live")
        taken = self.store.take_up(intent.ids[0])
        if taken is None:
            raise AssertionError("The testing request was not taken up.")
        set_testing_hold(self.env, self.product, True)
        needed = InvitationCheck(Asked(product=str(self.product.name), lane="testing", work=Work.CHECK, build=BUILD))
        with patch.object(release_reviews, "observe", side_effect=needed):
            self.assertTrue(self.store.end(taken.attempt, Stands.DONE, {"build": BUILD}, None, decided=Verdict.COMMITTED))
        intent.invalidate_recordset()
        self.assertNotIn("review", intent["saved_answer"]["release_review"])
        set_testing_hold(self.env, self.product, False)
        refresh = self._testing_request(BUILD, refresh=True)
        self._finish_testing(refresh, reading)
        review = records(self.env, ReleaseReview).browse(refresh["saved_answer"]["release_review"]["review"])
        self.assertFalse(review.decision)
        self.assertEqual(review["client_id"], self.client["partner_id"])

    def test_an_invalid_rehearsal_profile_refuses_the_review_without_stopping_the_worker(self) -> None:
        store = Mock()
        store.turn.return_value = nullcontext(lambda: True)
        prepare = Mock(side_effect=ValueError("invalid profile"))
        with cast(TestCase, self).assertRaisesRegex(release_reviews.ReviewNotReady, "rehearsal profile"):
            release_reviews.rehearse_on_host(store, prepare)

    def test_adoption_recovers_from_a_final_snapshot_refusal(self) -> None:
        production = Mock()
        check = Mock(side_effect=RefreshWaiting("The LXC snapshot was refused.", "Storage operator"))
        with cast(TestCase, self).assertRaisesRegex(Stopped, "snapshot was refused"):
            BedLanes.check_adoption_snapshot(check, production, Mock())

    def test_pending_adoption_snapshot_retries_then_recovers_on_the_same_stopped_source(self) -> None:
        source = Mock()
        production = Mock()
        production.gate.return_value.verdict.return_value.verdict = Verdict.NONE
        lanes = BedLanes(source, Mock(), self.store)
        witness = Witness(generation=instance.new_generation(), attempt=1)
        route = LaneRoute(
            LoadedRoute(instance.BACK_SOON, RouteStatus.ENABLED),
            WrittenRoute(instance.BACK_SOON, datetime.now(UTC), by=f"{witness.generation} 1"),
            back_soon_runs=True,
        )
        production.read.return_value.proxy.route_of.return_value = route
        production.read.return_value.lane.return_value = LaneReading("live-adoption-fixture", "production", route)
        accepted = Mock(switch_recorded=False)
        proof = Mock(product="live-adoption-fixture", address="https://adoption.example.invalid", settings="accepted")
        target = LaneBuild(product="live-adoption-fixture", lane="production", build=BUILD)

        def backup(*_args: object, paused: bool) -> None:
            if paused:
                raise RefreshWaiting("The final snapshot is pending.", "Storage operator") from GuestSnapshotPending("Pending")

        writes = act.ReleaseWriteCheck(lambda _position: None, lambda _position: None)
        with (
            patch.object(self.store, "release_recovery", return_value=(None, writes)),
            patch.object(lanes, "private_destination_proof", return_value=({}, None)),
            patch.object(lanes, "check_adoption"),
            patch.object(lanes, "require_release_start"),
            patch.object(lanes, "pause_legacy"),
            patch.object(lanes, "check_legacy_backup", side_effect=backup),
            patch.object(lanes, "reopen_legacy") as reopen,
            patch.object(self_move, "stopped_pair"),
            patch.object(self_move, "source_parts") as read_source,
        ):
            read_source.return_value = {"db": {"State": {"FinishedAt": datetime.now(UTC).isoformat()}}}
            with cast(TestCase, self).assertRaisesRegex(Waiting, "snapshot is pending"):
                lanes.adopt_on_host(production, source, target, accepted, proof, witness)
            read_source.assert_called_with(source, proof, paused=True)
            reopen.assert_not_called()

            read_source.return_value = {"db": {"State": {"FinishedAt": (datetime.now(UTC) - timedelta(minutes=2)).isoformat()}}}
            with cast(TestCase, self).assertRaisesRegex(ReturnedToLegacy, "legacy site is back"):
                lanes.adopt_on_host(production, source, target, accepted, proof, witness)
            reopen.assert_called_once_with(production, proof, witness)

    def test_committed_release_keeps_recovery_available_after_a_storage_refusal(self) -> None:
        product = "live-adoption-fixture"
        witness = Witness(generation=instance.new_generation(), attempt=2)
        route = LaneRoute(
            LoadedRoute(instance.BACK_SOON, RouteStatus.ENABLED),
            WrittenRoute(instance.BACK_SOON, datetime.now(UTC), by=f"{witness.generation} 1"),
            back_soon_runs=True,
        )
        production = Mock()
        production.read.return_value.proxy.route_of.return_value = route
        production.read.return_value.lane.return_value = LaneReading(product, "production", route)
        production.gate.return_value.verdict.return_value.verdict = Verdict.COMMITTED
        lanes = BedLanes(Mock(), Mock(), self.store)
        proof = Mock(product=product, address="https://adoption.example.invalid")
        target = LaneBuild(product=product, lane="production", build=BUILD)
        accepted = Mock(switch_recorded=True)
        production.gate.side_effect = ContainerHostRefused("The proxy could not start.")
        with cast(TestCase, self).assertRaisesRegex(Waiting, "release gate could not be read"):
            lanes.adopt_on_host(production, lanes.scratch, target, accepted, proof, witness)
        production.gate.side_effect = None
        with (
            patch.object(self.store, "release_recovery", return_value=(None, Mock())),
            patch.object(lanes, "private_destination_proof", return_value=({}, None)),
            patch.object(lanes, "check_adoption", side_effect=ContainerHostRefused("The source volume could not be read.")),
            patch.object(lanes, "stop_adoption_candidate") as stop,
            patch.object(lanes, "reopen_legacy") as reopen,
        ):
            with cast(TestCase, self).assertRaisesRegex(ReleaseRecoveryWaiting, "source volume.*Try again"):
                lanes.adopt_on_host(production, lanes.scratch, target, accepted, proof, witness)
            stop.assert_called_once()
            reopen.assert_not_called()

    def test_cancelled_adoption_reopens_legacy_when_candidate_removal_is_refused(self) -> None:
        product = "live-adoption-fixture"
        production = Mock()
        production.gate.return_value.verdict.return_value.verdict = Verdict.NONE
        production.read.return_value.lane.return_value = LaneReading(product, "production", LaneRoute(None, None))
        lanes = BedLanes(Mock(), Mock(), self.store)
        proof = Mock(product=product, address="https://adoption.example.invalid")
        target = LaneBuild(product=product, lane="production", build=BUILD)
        witness = Witness(generation=instance.new_generation(), attempt=1, cancel_asked=Mock(side_effect=(False, True)))
        with (
            patch.object(self.store, "release_recovery", return_value=(None, Mock())),
            patch.object(lanes, "private_destination_proof", return_value=({}, None)),
            patch.object(lanes, "check_adoption"),
            patch.object(lanes, "require_release_start"),
            patch.object(lanes, "pause_legacy"),
            patch.object(lanes, "check_adoption_snapshot"),
            patch.object(lanes, "place_live_pair"),
            patch.object(lanes, "reopen_legacy") as reopen,
        ):
            production.move_with_backup.side_effect = act.CouldNotPutBack("Docker refused to remove the stopped candidate.")
            with cast(TestCase, self).assertRaises(act.Cancelled):
                lanes.adopt_on_host(production, lanes.scratch, target, Mock(switch_recorded=False), proof, witness)
            reopen.assert_called_once_with(production, proof, witness)

    def test_adoption_keeps_legacy_stopped_when_the_gate_cannot_abandon(self) -> None:
        lanes = BedLanes(Mock(), Mock(), self.store)
        production = Mock(host=Mock(spec=ContainerHost), proxy=Mock(spec=TraefikProxy))
        production.gate.return_value.abandon.side_effect = ContainerHostRefused("The proxy refused the gate command.")
        witness = Witness(generation=instance.new_generation(), attempt=2)
        with cast(TestCase, self).assertRaisesRegex(Waiting, "gate could not confirm legacy recovery"):
            lanes.reopen_legacy(production, Mock(product="live-adoption-fixture"), witness)
        production.host.start_part.assert_not_called()
        production.proxy.edit.assert_not_called()

    def test_live_adoption_needs_the_current_clients_decision_and_the_same_rehearsal(self) -> None:
        self._adopt_live_site(ODOO_DESCRIPTION)

    def test_a_website_with_its_own_database_is_adopted_by_the_same_review_and_release(self) -> None:
        self._adopt_live_site({"database": {"image": "postgres:18"}})

    def test_a_live_website_is_rehearsed_for_its_database_until_its_first_release(self) -> None:
        self.product["production_use"] = LIVE
        self.product.public_address = "https://site.example.invalid"
        lane = LaneReading("site", "production", LaneRoute(None, WrittenRoute("old-web", datetime.now(UTC))))

        def rehearsed(description: Mapping[str, object]) -> list[bool]:
            self.product["description"] = description
            with (
                patch.object(release_reviews.ProductionStorage, "for_registration"),
                patch.object(release_reviews, "Lanes") as lanes,
                patch.object(release_reviews, "rehearse_on_host") as rehearse,
                patch.object(self.env.cr, "rollback"),
            ):
                lanes.return_value.read.return_value.lane.return_value = lane
                release_reviews.rehearse_if_needed(self.env, self.product, BUILD)
            return [call.args[1].keywords["keeps_files"] for call in rehearse.call_args_list]

        shop = {"database": {"image": "postgres:18"}}
        self.assertEqual([rehearsed(each) for each in ({}, shop, ODOO_DESCRIPTION)], [[], [False], [True]])
        released = self._testing_request(BUILD, requested=False)
        released.write({"lane": "production", "release_verdict": Verdict.COMMITTED})
        self.assertEqual(rehearsed(shop), [])

    def _adopt_live_site(self, description: Mapping[str, object]) -> None:
        product = records(self.env, Product).create(
            {
                "name": "live-adoption-fixture",
                "client_id": self.client["partner_id"].id,
                "responsible_id": self.env.uid,
                "description": description,
                "production_use": LIVE,
            }
        )
        testing = records(self.env, MoveRequest).create(
            {
                "product": product.name,
                "product_id": product.ids[0],
                "lane": "testing",
                "build": BUILD,
                "work": "moving",
                "stands": "done",
            }
        )
        at = datetime.now(UTC).replace(microsecond=0)
        old = LegacyPart(
            container="1" * 64,
            fingerprint="2" * 64,
            started=at - timedelta(days=1),
            restart=RestartPolicy(name="on-failure", retries=2),
        )
        address = "https://adoption.example.invalid"
        product.public_address = address
        proof = Adoption(
            product=str(product.name),
            registration=product.ids[0],
            build=BUILD,
            settings=self.store.description(product).settings_revision,
            address=address,
            docker_host="host",
            destination="d" * 64,
            project="old-site",
            database=old,
            web=old.model_copy(update={"container": "3" * 64}),
            web_name="legacy-web",
            port=8069,
            keeps_files="odoo" in description,
            route="4" * 64,
            rehearsed_at=at,
            pause_seconds=10,
        )
        invitation = AdoptionInvitation(product.ids[0], str(product.name), BUILD, at, proof)
        addresses = ReleaseAddresses(url=address, previous_host="adoption.example.invalid")
        reading = ReleaseReading(
            self.store,
            invitation,
            str(testing.generation),
            "",
            "",
            (0, 0),
            addresses=addresses,
        )
        with patch.object(release_reviews, "try_lane_turn", return_value=True):
            review = release_reviews.publish_review(self.env, product, reading, "Take over the live site")
        current_client = self.client.ids[0]
        self.assertFalse(review["baseline_id"])
        self.assertFalse(review.decision)
        changed = proof.model_copy(update={"pause_seconds": 20})
        with cast(TestCase, self).assertRaisesRegex(Refused, "adoption changed"):
            release_reviews.match_review(review, replace(reading, proof=replace(invitation, adoption=changed)))
        with cast(TestCase, self).assertRaises(NotFound):
            release_reviews.review_for(self.env(user=self.other.ids[0], su=False), review.ids[0])
        self._sign_in(self.client)
        self.assertIn(f"took {proof.pause_seconds:.1f} seconds", self._record(review.ids[0])["details"])
        means = self._window("accept", review.ids[0])["means"]
        self.assertIn(f"longer than {proof.pause_seconds:.1f} seconds", means)
        self.assertIn("can't come back", means)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=reading),
        ):
            rejected = self._post("reject", reason="Leave the old site serving.", number=review.ids[0])
            self.assertEqual(rejected.status_code, 200, rejected.text)
            self.assertNotIn("Going back works", self._record(review.ids[0])["details"])
            reply = self._post(release_reviews.AFTER_ALL, number=review.ids[0])
            self.assertEqual(reply.status_code, 202, reply.text)
        review = records(self.env, ReleaseReview).browse(reply.json()["review"])
        self.assertEqual(review["addresses"], addresses.model_dump(mode="json"))
        request = records(self.env, MoveRequest).search([("release_review_id", "=", review.ids[0])]).ensure_one()
        accepted = self.store.resolve_release(request)
        if accepted is None:
            self.fail("The worker could not resolve the accepted adoption.")
        self.assertEqual(accepted.invitation, invitation)
        self.assertFalse(accepted.first_production)
        taken = self.store.take_up(request.ids[0])
        if taken is None:
            self.fail("The accepted takeover did not start.")
        request.release_switch_sent = True
        self.store.leave_open(taken.attempt, "The proxy returned a different page.", needs_operator=True, park_committed=True)
        self._try_closed_release_again(request, self._director())
        self._finish_production(request, data_set="adopted-fixture")
        self._repeat_finished_release(request)
        with cast(TestCase, self).assertRaisesRegex(Refused, "no earlier verified release"):
            self.store.rollback_target(request)
        after = testing.copy({"build": BASELINE, "generation": instance.new_generation()})
        later = replace(
            reading,
            proof=InvitationBackup(product.ids[0], str(product.name), BASELINE, "testing-fixture", None, at),
            testing=str(after.generation),
            baseline=BUILD,
            original=str(request.generation),
        )
        with patch.object(release_reviews, "try_lane_turn", return_value=True):
            second = release_reviews.publish_review(self.env, product, later, "Next ordinary release")
        self.assertEqual(release_reviews.save_decision(self.store, current_client, second.ids[0], "accept", "", later).status, 202)
        next_request = records(self.env, MoveRequest).search([("release_review_id", "=", second.ids[0])]).ensure_one()
        self._finish_production(next_request, data_set="adopted-fixture")
        self.assertEqual(self.store.rollback_target(next_request), request)

    def test_a_plain_takeover_is_the_clients_first_release_and_can_be_asked_again_after_it_went_back(self) -> None:
        self.product["description"] = {}
        self.product["production_use"] = LIVE
        records(self.env, ReleaseReview).browse(self.number).unlink()
        testing = self._testing_request(BUILD, requested=False)
        testing.stands = Stands.DONE
        old_site = instance.OldSite(container="old-web", port=3000, route="1" * 64)
        invitation = TakeoverInvitation(self.product.ids[0], str(self.product.name), BUILD, self.proof.invited_at, old_site)
        addresses = ReleaseAddresses(url="https://site.example.invalid", previous_host="site.example.invalid")
        self.product.public_address = addresses.url
        reading = ReleaseReading(self.store, invitation, str(testing.generation), "", "", (0, 0), addresses=addresses)

        def accept() -> tuple[MoveRequest, AcceptedRelease]:
            with patch.object(release_reviews, "try_lane_turn", return_value=True):
                review = release_reviews.publish_review(self.env, self.product, reading, "Move the website")
            moved = replace(invitation, old_site=old_site.model_copy(update={"route": "2" * 64}))
            with cast(TestCase, self).assertRaisesRegex(Refused, "adoption changed"):
                release_reviews.match_review(review, replace(reading, proof=moved))
            decided = release_reviews.save_decision(self.store, self.client.ids[0], review.ids[0], "accept", "", reading)
            self.assertEqual(decided.status, 202, decided.body)
            row = records(self.env, MoveRequest).search([("release_review_id", "=", review.ids[0])]).ensure_one()
            release = self.store.resolve_release(row)
            if release is None:
                self.fail("The worker could not resolve the accepted takeover.")
            return row, release

        def worker_ends(row: MoveRequest, release: AcceptedRelease, outcome: Outcome, seen: instance.OldSite) -> None:
            source, production = Mock(spec=ContainerHost), Mock()
            route = WrittenRoute("old-web", datetime.now(UTC), public_host=addresses.previous_host)
            lane = LaneReading(release.invitation.product, "production", LaneRoute(None, route))
            production.read.return_value.lane.return_value = lane

            def move(*_: object, forward: Callable[[], str | None], writes: act.ReleaseWriteCheck, **options: object) -> MoveResult:
                self.assertEqual((options["old_site"], options["first_production"]), (old_site, True))
                with patch.object(self_move, "read_old_site", return_value=seen):
                    if refusal := forward():
                        raise Stopped(refusal)
                self.assertIsNone(writes.save(""))
                return MoveResult(
                    product=release.invitation.product,
                    lane="production",
                    build=BUILD,
                    web_address="fixture",
                    outcome=outcome,
                    container_receiving_visitors="old-web",
                )

            production.move_with_backup.side_effect = move
            connection = Mock(spec=self_move.ProductionStorage)
            connection.open.return_value = nullcontext(source)
            connection.proxy.return_value = TraefikProxy(source)
            lanes = BedLanes(Mock(spec=ContainerHost), Mock(), self.store)
            taken = self.store.take_up(row.ids[0])
            if taken is None:
                self.fail("The accepted takeover did not start.")
            with (
                patch.object(self_move.ProductionStorage, "for_product", return_value=connection),
                patch.object(lanes, "release_lanes", return_value=production),
                patch.object(lanes, "release_verdict", return_value=Verdict.NONE),
                patch.object(lanes, "check_release_backup") as backup,
                patch.object(self_move, "read_old_site", return_value=old_site),
            ):
                target = LaneBuild(product=release.invitation.product, lane="production", build=BUILD)
                lanes.accepted_move(target, release, Witness(generation=str(row.generation), attempt=taken.attempt))
            backup.assert_called()
            self.store.end(taken.attempt, Stands.FAILED, {"outcome": outcome, "build": BUILD}, "Fixture", decided=Verdict.COMMITTED)

        def may_reject() -> bool:
            with patch.object(release_reviews, "try_lane_turn", return_value=True):
                review = release_reviews.publish_review(self.env, self.product, reading, "Move the website again")
            return not review._refusal(accepting=False)  # pyright: ignore[reportPrivateUsage]

        row, release = accept()
        self.assertEqual((release.invitation, release.old_site, release.first_production), (invitation, old_site, True))
        director = self._director()
        self.product.with_user(director).write({"production_use": FIRST_LIVE_RELEASE})
        self.assertTrue(self.store.release_permission(str(row.generation)))
        self.product.with_user(director).write({"production_use": LIVE})
        self.assertIsNone(self.store.release_permission(str(row.generation)))
        with cast(TestCase, self).assertRaisesRegex(Stopped, "changed since the review"):
            worker_ends(row, release, Outcome.SWITCHED, old_site.model_copy(update={"port": 1}))
        self.assertFalse(row.release_switch_sent)
        row.record_end(Stands.FAILED, {"release_verdict": Verdict.NONE})

        row, release = accept()
        worker_ends(row, release, Outcome.PUBLIC_CHECK_FAILED, old_site)
        self.assertTrue(may_reject())
        self.assertFalse(production_secrets.release_rows(self.product))
        row.release_rollback_verified = False
        self.assertFalse(may_reject())
        row.release_verdict = Verdict.NONE
        self.assertTrue(may_reject())
        again, _ = accept()
        self._finish_production(again, data_set=None)
        with cast(TestCase, self).assertRaisesRegex(Refused, "no earlier verified release"):
            self.store.rollback_target(again)

    def test_a_stateless_retry_interrupted_in_maintenance_can_return_to_its_predecessor(self) -> None:
        invitation = WebsiteInvitation(self.product.ids[0], self.proof.product, BUILD, datetime.now(UTC))
        release = AcceptedRelease(invitation, ProductDescription(), BASELINE, retry=False, switch_recorded=True)
        closed = WrittenRoute(instance.BACK_SOON, datetime.now(UTC), by="fixture 2")
        lane = LaneReading(self.proof.product, "production", LaneRoute(None, closed))
        lanes = BedLanes(Mock(), Mock(), self.store)
        with patch.object(self.store, "release_permission", return_value=RELEASE_HELD) as permission:
            placed, _ = lanes.release_permission(lanes.scratch, lane, release, Witness(generation="fixture"), Verdict.COMMITTED)
        self.assertFalse(placed)
        permission.assert_not_called()

    def test_an_ended_jobs_failure_can_retry_once_only_while_its_build_still_serves(self) -> None:
        row = self._accept_release()
        self._sign_in(self._director())
        self._retry_jobs(row)

    def test_web_restart_is_the_directors_and_serial_with_a_production_change(self) -> None:
        self.product["description"] = ODOO_DESCRIPTION
        serving = self._checked_release(records(self.env, ReleaseReview).browse(self.number), self.proof, "production")
        site = records(self.env, HomeProduct).browse(self.product.ids)
        with cast(TestCase, self).assertRaises(AccessError):
            site.with_user(self.client).restart_web()
        product = site.with_user(self._director())
        with cast(TestCase, self).assertRaises(UserError):
            product.restart_web(workers=0, memory_mib=2048)
        number = product.restart_web(workers=3, memory_mib=2048)
        restart = records(self.env, MoveRequest).browse(number)
        self.assertEqual(restart["lane_id"], serving["lane_id"])
        self.assertFalse(restart.build)
        self.assertEqual(restart["applied_settings"]["workers"], 3)
        self.assertEqual(restart["applied_settings"]["memory_mib"], 2048)
        with cast(TestCase, self).assertRaises(UserError):
            product.restart_web()
        self.assertIn(number, [row.id for row in self.store.next_up()])
        taken = self.store.take_up(number)
        if not taken:
            reason = "The restart should have a production turn."
            raise AssertionError(reason)
        self.store.leave_open(taken[0], "Both web checks failed.", needs_operator=True)
        self.assertNotIn(number, [row.id for row in self.store.next_up()])
        self.assertEqual(product.restart_web(), number)
        self.assertIn(number, [row.id for row in self.store.next_up()])

    def _odoo_settings_change(self, director: models.BaseModel) -> MoveRequest:
        self.product["description"] = ODOO_DESCRIPTION | {
            "odoo": ODOO_DESCRIPTION["odoo"] | {"production_secrets": ["account"], "production_jobs": {}}
        }
        serving = self._checked_release(records(self.env, ReleaseReview).browse(self.number), self.proof, "production")
        changed = self.store.admit_private_settings(
            str(self.product.name), serving.ids[0], "next", "settings-with-jobs", director.ids[0], key="odoo_bundle"
        )
        return records(self.env, MoveRequest).browse(changed.id)

    def test_an_odoo_settings_change_can_retry_jobs_without_a_new_release_review(self) -> None:
        director = self._director()
        self._sign_in(director)
        self._retry_jobs(self._odoo_settings_change(director))

    def test_a_hold_allows_retrying_jobs_on_the_release_still_serving(self) -> None:
        row = self._accept_release()
        self._sign_in(self._director())
        self._retry_jobs(row, held=True)

    def _retry_jobs(self, row: MoveRequest, *, held: bool = False) -> None:
        _, writes = self.store.release_recovery(str(row.generation))
        self.assertIsNone(writes.save("production 42|1.0|99"))

        def fail_jobs() -> None:
            taken = self.store.take_up(row.ids[0])
            if taken is None:
                self.fail("The accepted release did not start.")
            answer = {"outcome": Outcome.BACKGROUND_SERVICE_FAILED, "build": row.build, "data_set": "production"}
            self.store.end(taken.attempt, Stands.FAILED, answer, "Stopped", decided=Verdict.COMMITTED)
            self.assertIsNone(self.store.take_up(row.ids[0]))

        fail_jobs()
        if held:
            self.product.releases_held = True
        url = f"/requests/{row.ids[0]}/release/retry"
        description = ProductDescription.model_validate(row["accepted_description"])
        serving = self.production_source.model_copy(
            update={"generation": row.generation, "build": row.build, "settings_revision": description.settings_revision}
        )
        with (
            patch.object(operations, "call_operation", self._socket),
            patch.object(rollback, "read_production", return_value=rollback.ProductionReading(serving, checked=True)) as read,
            patch.object(release_reviews, "last_switch", return_value=row.ids[0] + 1),
        ):
            pending = row.copy({"generation": "next", "stands": Stands.WAITING})
            blocked = self.url_open(url, data={"csrf_token": self.csrf_token()})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            self.assertEqual(blocked.status_code, 409)
            pending.record_end(Stands.CANCELLED)
            for _ in range(2):
                retry = self.url_open(url, data={"csrf_token": self.csrf_token()})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                self.assertEqual(retry.status_code, 202, retry.text)
            fail_jobs()
            self.assertEqual(len(row["attempt_ids"]), 2)
            older = serving.model_copy(update={"generation": self.production_source.generation})
            read.return_value = rollback.ProductionReading(older, checked=True)
            stale = self.url_open(url, data={"csrf_token": self.csrf_token()})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            self.assertEqual(stale.status_code, 409)
        self.assertIsNone(self.store.take_up(row.ids[0]))

    def _working_release(self) -> tuple[MoveRequest, AcceptedRelease]:
        row = self._accept_release()
        self.assertIsNotNone(self.store.take_up(row.ids[0]))
        accepted = self.store.resolve_release(row)
        if accepted is None:
            self.fail("The accepted release is missing.")
        return row, accepted

    def test_a_hold_blocks_new_work_but_allows_recording_the_current_switch(self) -> None:
        row, accepted = self._working_release()
        generation = str(row.generation)
        route = WrittenRoute(instance.BACK_SOON, datetime.now(UTC), by=f"{generation} 1")
        lane = LaneReading(str(row.product), "production", LaneRoute(None, route))
        lanes = BedLanes(Mock(), Mock(), self.store)
        production = lanes.release_lanes(accepted.description, lanes.scratch, Mock())
        _, permission = lanes.release_permission(lanes.scratch, lane, accepted, Witness(generation=generation), Verdict.NONE)
        _, writes = self.store.release_recovery(generation)
        self.product.releases_held = True
        with cast(TestCase, self).assertRaisesRegex(RefreshWaiting, escape(RELEASE_HELD)):
            production.check_release_close(generation, production.release_start)
        self.assertIsNone(permission())
        self.assertIsNone(writes.save("production 42|1.0|99"))
        self.assertEqual(row.release_write_position, "production 42|1.0|99")

    def test_a_hold_prevents_repeating_a_backup_before_maintenance(self) -> None:
        row, accepted = self._working_release()
        self.product.releases_held = True
        lanes = BedLanes(Mock(), Mock(), self.store)
        verify = Mock()
        with cast(TestCase, self).assertRaises(RefreshWaiting):
            lanes.require_release_start(accepted, self.production_source, str(row.generation), verify)
        verify.assert_not_called()

    def test_a_hold_allows_rechecking_an_interrupted_release_before_the_old_jobs_resume(self) -> None:
        row, accepted = self._working_release()
        self.product.releases_held = True
        lanes = BedLanes(Mock(), Mock(), self.store)
        verify = Mock()
        with patch.object(lanes, "require_tested_release", return_value=accepted.invitation):
            lanes.require_release_start(accepted, self.production_source, str(row.generation), verify, resuming=True)
        verify.assert_called_once()

    def test_a_changed_client_still_blocks_the_switch_after_maintenance(self) -> None:
        row = self._accept_release()
        self.assertIsNotNone(self.store.take_up(row.ids[0]))
        _, writes = self.store.release_recovery(str(row.generation))
        self.product["client_id"] = self.other["partner_id"]
        self.assertTrue(writes.save("production 42|1.0|100"))
        self.assertFalse(row.release_switch_sent)

    def test_held_settings_wait_before_the_first_attempt(self) -> None:
        row = self._odoo_settings_change(self._director())
        self.product.releases_held = True
        self.assertIsNone(self.store.take_up(row.ids[0]))
        self.assertFalse(row["attempt_ids"])

    def test_a_late_hold_allows_recording_the_settings_switch(self) -> None:
        row = self._odoo_settings_change(self._director())
        self.assertIsNotNone(self.store.take_up(row.ids[0]))
        self.product.releases_held = True
        _, writes = self.store.release_recovery(str(row.generation))
        self.assertIsNone(writes.save("production 42|1.0|99"))

    def test_changed_position_keeps_an_ordinary_release_available_for_director_retry(self) -> None:
        self._retry_after_write(self._accept_release(), self._director())

    def test_changed_position_keeps_an_odoo_settings_change_available_for_director_retry(self) -> None:
        director = self._director()
        self._sign_in(self.client)
        self._retry_after_write(self._odoo_settings_change(director), director)

    def _retry_after_write(self, row: MoveRequest, director: models.BaseModel) -> None:
        _, writes = self.store.release_recovery(str(row.generation))
        self.assertIsNone(writes.save("production 42|1.0|99"))
        host = Mock()
        lanes = BedLanes(host, Mock(), self.store)
        worker = Worker(self.store, lanes, host)

        def run_attempt() -> None:
            taken = self.store.take_up(row.ids[0])
            if taken is None:
                self.fail("The accepted release did not start.")
            witness = Witness(generation=str(row.generation), attempt=taken.attempt)
            self.assertTrue(worker.ended_or_left_open(requests.as_request(row), taken.attempt, witness, taken.again))
            row.invalidate_recordset()

        def changed(_target: LaneBuild, _accepted: AcceptedRelease, _witness: Witness) -> None:
            writes.verify("production 42|1.0|100")

        with patch.object(lanes, "move_accepted_release", side_effect=changed):
            run_attempt()
        self.assertFalse(row.release_rollback_verified)
        self._try_closed_release_again(row, director)
        with patch.object(lanes, "move_accepted_release", side_effect=ReleaseRecoveryWaiting("Still unconfirmed")):
            run_attempt()
        self.assertFalse(row.retry_at)
        self._retry_as_director(row)
        production = Mock()
        production.read.return_value.proxy.route_of.return_value = LaneRoute(
            LoadedRoute("winner", RouteStatus.ENABLED), WrittenRoute("winner", datetime.now(UTC), by=f"{row.generation} 2")
        )
        with (
            patch.object(lanes, "move_accepted_release", side_effect=ContainerHostError("Read interrupted after opening")),
            patch.object(lanes, "production_lane", return_value=nullcontext(production)),
        ):
            run_attempt()
        retry = row.retry_at
        if not retry:
            self.fail("A serving release still needs the worker to finish starting jobs.")
        self.assertFalse(row.waiting_for)
        self.assertTrue(self.store.ready_for_turn(row, retry))

    def _try_closed_release_again(self, request: MoveRequest, director: models.BaseModel) -> None:
        self.assertEqual(request.release_verdict, Verdict.COMMITTED)
        self.assertIsNone(self.store.take_up(request.ids[0]))

        url = f"/requests/{request.ids[0]}/release/retry"
        refused = self.url_open(url, data={"csrf_token": self.csrf_token()})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        self.assertEqual(refused.status_code, 403)
        self._sign_in(director)
        self._retry_as_director(request)

    def _retry_as_director(self, request: MoveRequest) -> None:
        url = f"/requests/{request.ids[0]}/release/retry"
        lane = cast(
            LaneRecovery,
            self.env["launchplane.lane"].new(
                {"product_id": request["product_id"].id, "product": request.product, "lane": "production"}
            ),
        )
        with patch.object(monitor, "read_snapshot", return_value=None):
            screen = lane._recovery()  # pyright: ignore[reportPrivateUsage]
        self.assertFalse(screen.maintenance)
        self.assertEqual(screen.pending, request)
        self.assertTrue(screen.retry_label)
        with patch.object(operations, "call_operation", self._socket):
            reopened = self.url_open(url, data={"csrf_token": self.csrf_token()})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            repeated = self.url_open(url, data={"csrf_token": self.csrf_token()})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        self.assertEqual(reopened.status_code, 202, reopened.text)
        self.assertEqual(repeated.json(), reopened.json())
        self.assertFalse(request.cancel_asked_at)
        resolved = self.store.resolve_release(request)
        self.assertTrue(resolved and resolved.switch_recorded)

    def _repeat_finished_release(self, request: MoveRequest) -> None:
        attempts = request["attempt_ids"].ids
        url = f"/requests/{request.ids[0]}/release/retry"
        with patch.object(operations, "call_operation", self._socket):
            done = self.url_open(url, data={"csrf_token": self.csrf_token()})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        self.assertEqual(done.status_code, 200)
        self.assertIsNone(self.store.take_up(request.ids[0]))
        self.assertEqual(request["attempt_ids"].ids, attempts)

    def test_empty_production_queues_only_an_explicit_prelaunch_release_of_the_tested_build(self) -> None:
        director = self._director()
        self.product = records(self.env, Product).create(
            {
                "name": "first-production-fixture",
                "client_id": self.client["partner_id"].id,
                "responsible_id": director.id,
                "description": ODOO_DESCRIPTION,
                "production_use": PRELAUNCH,
            }
        )
        row = self._testing_request(BUILD)
        name = str(self.product.name)
        original = f"first-{row.generation}-1"
        active = self.production_source.model_copy(
            update={"product": name, "build": BUILD, "generation": row.generation, "lane": "testing", "data_set": original}
        )
        database = instance.DataSetDatabase(
            container="testing-postgresql", state=InstanceState.RUNNING, networks=(), accepts_connections=True
        )
        data = instance.DataSet(
            product=name,
            lane="testing",
            data_set=str(active.data_set),
            networks=(),
            volumes=(),
            databases=(database,),
            generation=str(row.generation),
            first_start_generation=str(row.generation),
        )
        seeded = LaneReading(
            name,
            "testing",
            LaneRoute(LoadedRoute(active.container, RouteStatus.ENABLED), None),
            instances=(active,),
            data_sets=(data,),
        )
        attached = Mock(id=0, is_default=True)
        attached.connect.return_value.secrets_seen.return_value = ()
        source = Mock()
        source.open.return_value = nullcontext(Mock())
        tested = object.__new__(BedLanes)
        tested.scratch = Mock()
        tested.store = Mock()
        tested.require_fit_testing = Mock()
        empty = LaneReading(name, "production", LaneRoute(None, None))
        production = Mock()
        production.read.return_value.lane.return_value = empty
        with (
            patch.object(self.env.cr, "rollback"),
            patch.object(release_reviews, "lane_host", return_value=attached),
            patch.object(release_reviews.ProductionStorage, "for_product", return_value=source),
            patch.object(release_reviews, "BedLanes", return_value=tested),
            patch.object(release_reviews, "Lanes", return_value=production),
            patch.object(release_reviews, "TraefikProxy"),
            patch.object(tested, "read") as testing,
        ):
            testing.return_value.lane.return_value = seeded
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                release_reviews.observe(self.env, self.product, BUILD)
            production.read.return_value.lane.return_value = replace(empty, instances=(self.production_source,))
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                release_reviews.observe(self.env, self.product, BUILD, inviting=True)
            production.read.return_value.lane.return_value = empty
            with cast(TestCase, self).assertRaises(ReviewNotReady):
                release_reviews.observe(self.env, self.product, BUILD, inviting=True)
            down = instance.PageFailure(instance.PageState.DOWN, "The testing database is restarting.")
            testing.return_value.lane.return_value = replace(seeded, web_address_failure=down)
            released = self._unopened_release()
            opening = release_reviews.read_opening(released, BUILD, inviting=True)
            self.assertTrue(opening.retry)

            unread = instance.Unread(asked="First-start commit", why="Database connection lost.")
            testing.return_value.lane.return_value = replace(seeded, data_sets=(data.model_copy(update={"commit_seen": unread}),))
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                release_reviews.observe(self.env, self.product, BUILD, inviting=True)
            committed = data.model_copy(update={"commit_seen": True})
            testing.return_value.lane.return_value = replace(seeded, data_sets=(committed,))
            release_reviews.observe(self.env, self.product, BUILD, inviting=True)

            copy = data.model_copy(
                update={
                    "data_set": "updated-testing",
                    "copy_of": "retired-intermediate-copy",
                    "first_start_generation": None,
                    "databases": (database,),
                }
            )
            testing.return_value.lane.return_value = replace(
                seeded, instances=(active.model_copy(update={"data_set": copy.data_set}),), data_sets=(committed, copy)
            )
            tested.scratch.first_start_committed.return_value = False
            with cast(TestCase, self).assertRaises(ReviewNotReady):
                release_reviews.observe(self.env, self.product, BUILD, inviting=True)
            tested.scratch.first_start_committed.return_value = True
            reading = release_reviews.observe(self.env, self.product, BUILD, inviting=True)
            tested.scratch.first_start_committed.assert_called_with(database.container, original)
        self._finish_testing(row, AssertionError("A finished testing move must not open a release."))
        self._open_release(released, reading)
        review: ReleaseReview = released["release_review_id"]
        self.assertEqual(review["decided_by_id"], director)
        accepted = self.store.accepted_release(str(released.generation))
        if accepted is None:
            raise AssertionError("The first production request lost its accepted build.")
        self.assertIsInstance(accepted.invitation, FirstProductionInvitation)
        self.assertEqual(accepted.invitation.build, row.build)

    def test_switched_refresh_failures_free_testing_without_certifying_the_copy(self) -> None:
        registration = self.env["launchplane.lane.registration"].create({"product_id": self.product.id, "name": "testing"})
        for problem in ("public", "copy", "source", "receipt", "route", "busy", "delete", "registration"):
            with self.subTest(problem=problem), self.env.cr.savepoint():
                row = self._testing_request(BUILD, refresh=True)
                if problem != "registration":
                    row["lane_id"] = registration
                taken = self.store.take_up(row.ids[0])
                if taken is None:
                    raise AssertionError("The refresh could not start.")
                request = requests.as_request(row)
                lanes = object.__new__(BedLanes)
                lanes.store = self.store
                host = lanes.scratch = Mock()
                host.secrets_seen.return_value = frozenset()
                storage = host.lane_storage.return_value
                storage.is_kept.return_value = False
                storage.restored_snapshot.return_value = None if problem == "source" else self.snapshot
                pair = Mock(data_set="new", generation=request.generation)
                host.read_for_move.return_value.data_sets = [] if problem == "copy" else [pair]
                if problem == "delete":
                    host.delete_data_set.side_effect = ContainerHostError("fixture delete failed")
                gate = Mock()
                gate.verdict.return_value.verdict = gate.fence.return_value.verdict = Verdict.COMMITTED
                result = MoveResult(
                    product=request.product,
                    lane=request.lane,
                    build=BUILD,
                    web_address="testing.example",
                    outcome=Outcome.PUBLIC_CHECK_FAILED if problem == "public" else Outcome.SWITCHED,
                    error="fixture public failure" if problem == "public" else None,
                    container_receiving_visitors="replacement",
                    data_set="new",
                )
                reading = Mock()
                lane = reading.lane.return_value
                lane.active.build = BUILD
                lane.active.data_set = "old" if problem == "route" else "new"
                lane.instances = [lane.active]
                lane.background_services = [Mock(data_set="old")] if problem == "busy" else []
                with (
                    patch.object(lanes, "gate", return_value=gate),
                    patch.object(lanes, "read", return_value=reading),
                    patch.object(lanes, "operation_product", return_value=self.store.description(self.product)),
                    patch.object(lanes, "restore_copy", return_value=result),
                    patch.object(lanes, "refuse_to_take_from_visitors"),
                    patch.object(self.store, "displaced_data", return_value="old"),
                    patch.object(self.store, "can_use_replica", return_value=problem != "receipt"),
                    patch.object(self.store, "restore_failed", return_value=False),
                    patch.object(self.store, "checked_replica") as certify,
                ):
                    worker = Worker(self.store, lanes, host)
                    worker.ended_or_left_open(request, taken.attempt, NOBODY, again=False)
                row.invalidate_recordset()
                self.assertEqual((row.stands, row.release_verdict), (Stands.FAILED, Verdict.COMMITTED))
                self.assertTrue(row.error)
                self.assertEqual(host.delete_data_set.call_count, int(problem == "delete"))
                host.discard_restores.assert_not_called()
                certify.assert_not_called()
                with cast(TestCase, self).assertRaises(Refused):
                    release_reviews.completed(row, self.product, "testing", request.generation)

    def test_an_older_release_keeps_its_settings_revision_when_an_empty_default_is_added(self) -> None:
        self.product.description = ODOO_DESCRIPTION
        fixture = self._rollback_fixture()
        released = json.loads(Path(__file__).with_name("released_odoo.json").read_text())
        saved = released["description"]
        fixture.original["accepted_description"] = saved
        serving = fixture.active.model_copy(update={"settings_revision": released["revision"]})
        self.assertEqual(self.store.released_product(serving), ProductDescription.model_validate(saved))
        fixture.original["accepted_description"] = saved | {"health_path": "/different"}
        with cast(TestCase, self).assertRaises(NeedsOperator):
            self.store.released_product(serving)

    def test_update_scope_uses_the_addon_directory_odoo_found_even_when_the_image_links_the_module(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            addons = root / "addons"
            shared = root / "shared" / "linked_fixture_addon"
            addons.mkdir()
            shared.mkdir(parents=True)
            (shared / "__manifest__.py").write_text(repr({"name": "Linked fixture", "license": "LGPL-3"}))
            (shared / "__init__.py").touch()
            (addons / shared.name).symlink_to(shared)
            result = subprocess.run(  # noqa: S603
                [sys.executable, "-c", READ_ADDON_SCOPE, str(addons), json.dumps(["base", shared.name, "absent_fixture_addon"])],
                capture_output=True,
                text=True,
                check=True,
            )
        self.assertEqual(json.loads(result.stdout), {"updates": [shared.name], "missing": ["absent_fixture_addon"]})

    def test_a_failed_serving_release_can_be_rolled_back_to_the_verified_build(self) -> None:
        fixture = self._rollback_fixture()
        fixture.original.record_end(Stands.FAILED, {"answer": False})
        director = self._director()
        with patch.object(rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)):
            reply = rollback.admit_rollback(self.env, str(self.product.name), fixture.original.ids[0], "repair", director.ids[0])
        self.assertEqual(reply.status, 202)
        row = records(self.env, MoveRequest).search([("rollback_of_id", "=", fixture.original.id)])
        self.assertEqual(row["rollback_to_id"], fixture.target)
        self.assertIsNotNone(self.store.accepted_release(str(row.generation)))
        row.record_end(Stands.FAILED, {"release_verdict": Verdict.COMMITTED})
        self.assertEqual(self.store.checked_acceptance(row), fixture.target)

    def test_a_failed_serving_release_allows_a_fix_and_is_never_the_hotfix_fallback(self) -> None:
        fixture = self._rollback_fixture()
        fixture.original.record_end(Stands.FAILED, {"answer": False})
        proof = self._rollback_proof(fixture.active, BUILD, "hotfix-after-failure")
        testing = self._testing_request(BUILD, requested=False)
        testing.stands = Stands.DONE
        reading = replace(fixture.reading, proof=proof, testing=str(testing.generation))
        director = self._director()
        with cast(TestCase, self).assertRaises(Refused):
            self.store.checked_data(fixture.original)
        self.assertEqual(release_reviews.review_baseline(self.env, self.product, reading, False), fixture.original)
        reply = hotfix.keep_hotfix(reading, "Repair", "hotfix", director.ids[0])
        self.assertEqual(reply.status, 202)
        self.assertEqual(self.store.checked_acceptance(fixture.original), fixture.target)

    def test_refresh_keeps_testing_when_prelaunch_production_has_no_data(self) -> None:
        self.product.sudo().write({"production_use": PRELAUNCH, "description": ODOO_DESCRIPTION})
        name = str(self.product.name)
        self._director()
        release = self._queue_prelaunch_release()
        self._finish_production(release)
        request = self.store.admit(Asked(product=name, lane="testing", work=Work.REFRESH), self.env.uid, "empty-refresh")
        refresh_attempt = self.store.take_up(request.id)
        if refresh_attempt is None:
            raise AssertionError("The worker could not take the refresh.")
        description = self.store.description(self.product)
        empty = LaneReading(name, "production", LaneRoute(None, None))
        active = self.production_source.model_copy(update={"lane": "testing", "build": BUILD})
        testing = LaneReading(
            name, "testing", LaneRoute(LoadedRoute(active.container, RouteStatus.ENABLED), None), instances=(active,)
        )
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        lanes.scratch = Mock()
        lanes.scratch.system_information.return_value = {"ID": "testing"}
        host = Mock()
        host.system_information.return_value = {"ID": "production"}
        storage = Mock()
        storage.open.return_value = nullcontext(host)
        production = Mock()
        production.read.return_value.lane.return_value = empty
        gate = Mock()
        gate.verdict.return_value.verdict = Verdict.NONE
        with (
            patch.object(self_move.ProductionStorage, "for_product", return_value=storage),
            patch.object(self_move, "Lanes", return_value=production),
            patch.object(lanes, "operation_product", return_value=description),
            patch.object(lanes, "read") as read,
            patch.object(lanes, "gate", return_value=gate),
            patch.object(lanes, "check_deployment_room") as capacity,
            patch.object(lanes, "backup_for_refresh") as backup,
        ):
            read.return_value.lane.return_value = testing
            witness = Witness(tell=partial(self.store.note, refresh_attempt.attempt))
            result = lanes.refresh(request, 1, witness)
            history = self.store.read(request.id)
            if history is None:
                raise AssertionError("The refresh history was lost.")
            result = of_every_attempt(result, history)
            self.assertEqual((result.outcome, result.build, result.data_set), (Outcome.UNCHANGED, BUILD, active.data_set))
            capacity.assert_not_called()
            backup.assert_not_called()
            lanes.scratch.discard_restores.assert_called_once_with(name, "testing", request.generation)

            production.read.return_value.lane.return_value = replace(empty, instances=(self.production_source,))
            self.assertFalse(lanes.empty_prelaunch_source(request))
            production.read.return_value.lane.return_value = empty
            host.system_information.return_value = {"ID": "testing"}
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                lanes.empty_prelaunch_source(request)
            production.read.side_effect = ContainerHostError("Could not read production.")
            with cast(TestCase, self).assertRaises(ContainerHostError):
                lanes.empty_prelaunch_source(request)

        with patch.object(release_reviews, "observe", return_value=self.reading) as observe:
            self.assertTrue(self.store.end(refresh_attempt.attempt, Stands.DONE, result.model_dump(), None, decided=Verdict.NONE))
            release_reviews.reconcile_opening(self.store)
            observe.assert_not_called()

    def test_reopening_an_invitation_does_not_hold_the_testing_turn_during_host_reads(self) -> None:
        intent = self._testing_request(BUILD)
        intent.write({"stands": Stands.DONE, "retry_at": datetime.now(UTC).replace(tzinfo=None)})

        def reading(*_args: object, **_kwargs: object) -> ReleaseReading:
            with self.store.turn(str(self.product.name), "testing") as held:
                self.assertIsNotNone(held, "A blocked host read holds the testing lane.")
            return self.reading

        with patch.object(release_reviews, "observe", side_effect=reading) as observe:
            release_reviews.reconcile_opening(self.store)
        observe.assert_called_once()
        self.assertFalse(intent.retry_at)

    def test_reopening_retries_if_testing_moves_while_the_hosts_are_read(self) -> None:
        self._assert_opening_retries_during_move("testing")

    def _assert_opening_retries_during_move(self, lane: str) -> None:
        name = str(self.product.name)
        intent = self._testing_request(BUILD)
        intent.write({"stands": Stands.DONE, "retry_at": datetime.now(UTC).replace(tzinfo=None)})
        intent.flush_recordset(["stands"])
        successor = self.store.admit(Asked(product=name, lane=lane, work=Work.MOVE, build=BASELINE), self.env.uid, "overlap")

        def read_while_the_lane_moves(*_args: object, **_kwargs: object) -> ReleaseReading:
            with self.store.turn(name, lane) as held:
                self.assertIsNotNone(held)
                taken = self.store.take_up(successor.id)
                if taken is None:
                    raise AssertionError("The newer request did not start.")
                self.assertTrue(self.store.end(taken.attempt, Stands.DONE, {"build": BASELINE}, None, decided=Verdict.COMMITTED))
            return self.reading

        with patch.object(release_reviews, "observe", side_effect=read_while_the_lane_moves) as observe:
            release_reviews.reconcile_opening(self.store)
        observe.assert_called_once()
        self.assertTrue(intent.retry_at)
        self.assertFalse(intent["answer"])

    def test_release_observation_allows_the_current_build_only_for_the_first_live_release(self) -> None:
        active = self.production_source.model_copy(update={"build": BUILD})
        attached = Mock(address="tcp://scratch.example", id=0, is_default=True)
        source = Mock()
        source.open.return_value = nullcontext(Mock())
        observed = Mock()
        observed.testing_for_invitation.return_value.active = active.model_copy(update={"generation": self.reading.testing})
        observed.tested_proof.return_value = self.proof
        production = Mock()
        route = LaneRoute(LoadedRoute(active.container, RouteStatus.ENABLED), None)
        lane = LaneReading(active.product, "production", route, instances=(active,))
        production.read.return_value.lane.return_value = lane
        description = self.store.description(self.product).model_copy(update={"database": Database(image="postgres:18")})
        with (
            patch.object(self.env.cr, "rollback"),
            patch.object(release_reviews, "lane_host", return_value=attached),
            patch.object(release_reviews.ProductionStorage, "for_product", return_value=source),
            patch.object(release_reviews, "BedLanes", return_value=observed),
            patch.object(release_reviews, "Lanes", return_value=production),
            patch.object(release_reviews, "TraefikProxy"),
            patch.object(RequestStore, "description", return_value=description),
        ):
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                release_reviews.observe(self.env, self.product, BUILD)
            written = WrittenRoute(active.container, datetime.now(UTC), "", str(active.generation))
            production.read.return_value.lane.return_value = replace(lane, route=replace(route, file=written))
            with cast(TestCase, self).assertRaises(ReviewNotReady):
                release_reviews.observe(self.env, self.product, BUILD)
            self.product.sudo().write({"production_use": FIRST_LIVE_RELEASE})
            checked = release_reviews.observe(self.env, self.product, BUILD)
            observed.require_fit_testing.side_effect = Stopped("The background service is stopped.")
            with cast(TestCase, self).assertRaises(Stopped):
                release_reviews.observe(self.env, self.product, BUILD, check_parts=True)
            missing = active.model_copy(update={"settings_revision": None})
            production.read.return_value.lane.return_value = replace(lane, route=replace(route, file=written), instances=(missing,))
            with cast(TestCase, self).assertRaises(ReviewNotReady):
                release_reviews.observe(self.env, self.product, BUILD)
        self.assertEqual((checked.baseline, checked.proof.build), (BUILD, BUILD))

    def _open_release(self, row: MoveRequest, reading: ReleaseReading | Exception) -> None:
        worker = RequestStore(self.env.registry, Gate(process_secrets), host_id=row["lane_id"]["host_id"].id or None)
        with patch.object(release_reviews, "observe", side_effect=[reading]) as observe:
            release_reviews.reconcile_opening(worker)
        observe.assert_called_once()
        self.assertTrue(observe.call_args.kwargs["check_parts"])
        row.invalidate_recordset()

    def _queue_prelaunch_release(self) -> MoveRequest:
        release = self._request_release_again(str(uuid4()))
        self._open_release(release, self.reading)
        self.assertTrue(release["release_review_id"], release["saved_error"])
        return release

    def test_empty_prelaunch_releases_the_same_build_again_without_retiring_a_record(self) -> None:
        self.product.with_user(self._director()).write({"production_use": PRELAUNCH})
        release = self._queue_prelaunch_release()
        self._finish_production(release)
        proof = FirstProductionInvitation(self.product.ids[0], str(self.product.name), BUILD, datetime.now(UTC))
        hosts = release_reviews.assignments(self.env, self.product)
        reading = ReleaseReading(self.store, proof, self.reading.testing, "", "", hosts)
        queued = self._request_release_again("the-same-build")
        self._open_release(queued, reading)
        self.assertNotEqual(queued, release)
        accepted = self.store.accepted_release(str(queued.generation))
        self.assertTrue(accepted and accepted.first_production)
        self.product.write({"production_use": LIVE})
        with cast(TestCase, self).assertRaises(ReviewNotReady):
            release_reviews.review_baseline(self.env, self.product, reading, False)

    def _retire(self, headers: dict[str, str], **values: str) -> Response:
        return self.url_open(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            f"/lanes/{self.product.name}/production/retire",
            data=json.dumps(values),
            headers=headers | {"Content-Type": "application/json"},
        )

    def test_agent_resets_only_prelaunch_production_without_displacing_a_testing_hold(self) -> None:
        self.product.with_user(self._director()).write({"production_use": PRELAUNCH})
        release = self._served_rehearsal()
        client = {"Authorization": f"Bearer {reader_key(self.env, self.client.ids[0])}"}
        self.assertEqual(self._retire(client).status_code, 403)
        with self._routine_publisher() as (agent, headers):
            headers["Idempotency-Key"] = "retire-fixture"
            with patch.object(moves, "lane_host", return_value=Mock(id=release["lane_id"]["host_id"].id, is_default=False)):
                refused = self._retire(headers, delete_data_set="before-live")
                self.assertTrue(400 <= refused.status_code < 500, refused.text)
                self.assertFalse(
                    records(self.env, MoveRequest).search_count([("product_id", "=", self.product.id), ("work", "=", Work.RETIRE)])
                )
                for use in (FIRST_LIVE_RELEASE, LIVE):
                    self.product.write({"production_use": use})
                    self.assertEqual(self._retire(headers).status_code, 409)
                self.product.write({"production_use": PRELAUNCH})
                set_testing_hold(self.env, self.product, True)
                review = release["release_review_id"]
                review.write({"production_use": FIRST_LIVE_RELEASE})
                self.assertEqual(self._retire(headers).status_code, 409)
                review.write({"production_use": PRELAUNCH})
                response = self._retire(headers)
                self.assertEqual(response.status_code, 202, response.text)
                self.assertEqual(response.headers["Location"], self._retire(headers).headers["Location"])
                request = records(self.env, MoveRequest).browse(response.json()["id"])
                self.assertEqual(request["asked_by_id"], agent)
                self.assertTrue(is_testing_held(self.env, self.product.ids[0]))

    def _served_rehearsal(self) -> MoveRequest:
        release = self._queue_prelaunch_release()
        self._finish_production(release)
        with patch.object(Host, "prepared") as prepared:
            prepared.return_value.name = "retire-fixture"
            prepared.return_value.address = "tcp://fixture.example:2376"
            host = self.env["launchplane.host"].create({"name": "retire-fixture"})
        release["lane_id"].write({"host_id": host.id})
        return release

    def _retirement(self, release: MoveRequest, key: str) -> tuple[RequestStore, MoveRequest]:
        store = RequestStore(self.env.registry, Gate(process_secrets), host_id=release["lane_id"]["host_id"].id)
        asked = Asked(product=str(self.product.name), lane="production", work=Work.RETIRE)
        request = store.admit(asked, self.env.uid, key)
        return store, records(self.env, MoveRequest).browse(request.id)

    def test_a_prelaunch_bot_must_be_stopped_before_retirement(self) -> None:
        self.product.with_user(self._director()).write({"production_use": PRELAUNCH})
        release = self._served_rehearsal()
        description = {"single_instance": True, "health_path": "/health", "port": 8787}
        self.product.write({"description": description, "production_use": LIVE})
        release.write({"accepted_description": description, "answer": {"outcome": Outcome.SWITCHED, "build": BUILD}})
        with cast(TestCase, self).assertRaises(Refused):
            self._retirement(release, "live")
        self.product.write({"production_use": PRELAUNCH})
        name = str(self.product.name)
        store, request = self._retirement(release, "stopped")
        taken = store.take_up(request.ids[0])
        if not taken:
            raise AssertionError("The retirement did not reach the worker.")
        host, proxy = Mock(), Mock()
        lanes = BedLanes(host, proxy, store)
        retire = partial(
            lanes.retire, name, "production", witness=Witness(generation=str(request.generation), attempt=taken.attempt)
        )
        address = instance.web_address_of(name, "production")
        stopped = self.production_source.model_copy(
            update={
                "build": BUILD,
                "generation": release.generation,
                "data_set": None,
                "state": InstanceState.STOPPED,
                "mounts": (),
            }
        )
        inventory = instance.OnHost([stopped], [], [])
        host.read.return_value = inventory
        proxy.read.return_value = instance.ProxySeen(
            True,
            True,
            {address: WrittenRoute(stopped.container, datetime.now(UTC), "bot route", str(release.generation), private=True)},
            {address: LoadedRoute(stopped.container, RouteStatus.ENABLED, private=True)},
        )
        inventory.instances[:] = [stopped.model_copy(update={"state": InstanceState.RUNNING})]
        with cast(TestCase, self).assertRaisesRegex(Stopped, "stopped"):
            retire()
        proxy.edit.assert_not_called()
        inventory.instances[:] = [stopped]

        def remove_route(*_args: object, **_kwargs: object) -> None:
            proxy.read.return_value = instance.ProxySeen(True, True)

        def remove_instance(_container: str, _by: Witness) -> None:
            inventory.instances.clear()

        proxy.edit.side_effect = remove_route
        host.retire_instance.side_effect = remove_instance
        result = retire()
        self.assertEqual(result.outcome, RetireOutcome.RETIRED)
        host.open_guest_backup.assert_not_called()
        host.delete_data_set.assert_not_called()
        self.assertFalse(inventory.instances)
        self.assertIsNone(proxy.read().route_of(address).file)

    def test_retirement_keeps_every_data_set_even_when_the_route_is_broken_and_pbs_is_offline(self) -> None:
        director = self._director()
        self.product.with_user(director).write({"production_use": PRELAUNCH})
        release = self._served_rehearsal()
        name = str(self.product.name)
        store, request = self._retirement(release, "fixture")
        taken = store.take_up(request.ids[0])
        if not taken:
            raise AssertionError("The retirement did not reach the worker.")
        host, proxy = Mock(), Mock()
        lanes = BedLanes(host, proxy, store)
        retire = partial(
            lanes.retire, name, "production", witness=Witness(generation=str(request.generation), attempt=taken.attempt)
        )
        self.product.write({"production_use": LIVE})
        with cast(TestCase, self).assertRaises(Stopped):
            retire()
        self.product.write({"production_use": PRELAUNCH})
        with cast(TestCase, self).assertRaises(Stopped):
            retire("before-live")
        now = datetime.now(UTC)
        address = instance.web_address_of(name, "production")
        active = self.production_source.model_copy(
            update={"build": BUILD, "generation": release.generation, "data_set": "before-live"}
        )
        database = instance.DataSetDatabase(container="postgres", state=InstanceState.RUNNING, networks=(), accepts_connections=True)
        data = instance.DataSet(
            product=name,
            lane="production",
            data_set="before-live",
            generation=str(release.generation),
            networks=(),
            volumes=("db",),
            databases=(database,),
        )
        inventory = instance.OnHost([active], [], [data])
        host.read.return_value = inventory
        proxy.read.return_value = instance.ProxySeen(
            True,
            True,
            {
                address: WrittenRoute(
                    active.container, now - timedelta(hours=1), route_text(address, active.container, prelaunch=True)
                )
            },
            {address: LoadedRoute("old-target", RouteStatus.ENABLED)},
        )
        proxy.await_route.side_effect = AssertionError("A stale route should be removed before waiting for it to load")
        host.open_guest_backup.side_effect = AssertionError("Retiring kept data asked for a release backup")
        inventory.instances.clear()
        orphan = data.model_copy(update={"data_set": "spare", "generation": None, "databases": (), "initializer": "initializing"})
        inventory.data_sets.append(orphan)

        def remove_route(*_args: object, **_kwargs: object) -> None:
            proxy.read.return_value = instance.ProxySeen(True, True)

        proxy.edit.side_effect = remove_route

        def remove_instance(container: str, _by: Witness) -> None:
            self.assertEqual(container, orphan.initializer)
            inventory.data_sets[1] = orphan.model_copy(update={"initializer": None})

        def stop_database(container: str) -> None:
            self.assertEqual(container, database.container)
            stopped = database.model_copy(update={"state": InstanceState.STOPPED})
            inventory.data_sets[0] = data.model_copy(update={"databases": (stopped,)})

        def mark(volume_name: str, *, labels: dict[str, str]) -> Mock:
            volume = DockerVolumeSummary.model_validate({"Name": volume_name, "Labels": labels})
            [marked] = data_sets_from([], [], [volume], {})
            index = next(i for i, pair in enumerate(inventory.data_sets) if pair.data_set == marked.data_set)
            self.assertTrue(inventory.data_sets[index].writers_stopped)
            inventory.data_sets[index] = marked
            return Mock(attrs={"Labels": labels})

        host.retire_instance.side_effect = remove_instance
        host.mark_set_aside.side_effect = partial(ContainerHost.mark_set_aside, host)
        host.client.volumes.create.side_effect = mark
        worker = Worker(store, lanes, host)
        queued = requests.as_request(request)
        recorded = worker.witness_of(queued, taken.attempt, lambda: True, again=False)
        host.stop_database.side_effect = ContainerHostRefused("The database is still stopping.")
        interrupted = worker.ending_of(queued, taken.attempt, recorded, again=False)
        self.assertEqual(interrupted.stands, Stands.FAILED)
        proxy.edit.assert_called_once()
        store.end(taken.attempt, interrupted.stands, None, interrupted.error)
        _, retry = self._retirement(release, "retry")
        resumed = store.take_up(retry.ids[0])
        if not resumed:
            raise AssertionError("The interrupted retirement could not resume.")
        host.stop_database.side_effect = stop_database
        retry_witness = Witness(generation=str(retry.generation), attempt=resumed.attempt)
        result = lanes.retire(name, "production", witness=retry_witness)
        proxy.edit.assert_called_once()
        self.assertCountEqual(result.kept_data_sets, [data.data_set, orphan.data_set])
        self.assertTrue(all(pair.set_aside for pair in inventory.data_sets))
        host.delete_data_set.assert_not_called()
        store.end(resumed.attempt, Stands.DONE, result.model_dump(mode="json"), None)
        empty = LaneReading(name, "production", LaneRoute(None, None), data_sets=tuple(inventory.data_sets))
        self.assertTrue(empty.is_unopened())
        target = Host(retry["host_id"].id, "fixture", "tcp://fixture.example:2376", Path())
        host.secrets_seen.return_value = frozenset()

        def observe_host() -> monitor.Snapshot:
            with patch.object(Host, "connect", return_value=host), patch.object(monitor, "TraefikProxy", return_value=proxy):
                return monitor.inventory_once(self.env, None, target)

        unowned = observe_host()
        self.assertTrue(json.loads(unowned.body)["lanes"])
        self.assertFalse(lane_models.data_health(self.product, unowned)[self.product.ids[0]].before_production)
        inventory.data_sets.pop()
        self._check_retired_inventory(observe_host())
        retained = inventory.data_sets[0]
        inventory.data_sets[:] = [retained.model_copy(update={"databases": (database,), "first_start_generation": data.generation})]
        restarted = observe_host()
        self.assertTrue(json.loads(restarted.body)["lanes"])
        self.assertFalse(lane_models.data_health(self.product, restarted)[self.product.ids[0]].before_production)
        inventory.data_sets[:] = [retained]
        proxy.read.return_value = instance.ProxySeen(False, False)
        self.assertEqual(monitor.summarize_host(observe_host(), "", "", "").condition, "Down")
        proxy.read.return_value = instance.ProxySeen(True, True)
        self.product.write({"production_use": LIVE})
        live = observe_host()
        self.assertEqual(monitor.summarize_host(live, "", "", "").condition, "Down")
        self.assertFalse(lane_models.data_health(self.product, live)[self.product.ids[0]].before_production)
        self.product.write({"production_use": PRELAUNCH})
        proof = FirstProductionInvitation(self.product.ids[0], name, BUILD, now)
        hosts = release_reviews.assignments(self.env, self.product)
        reading = ReleaseReading(self.store, proof, self.reading.testing, "", "", hosts)
        queued_release = self._request_release_again("after-retirement")
        self._open_release(queued_release, reading)
        self.assertTrue(queued_release["release_review_id"])
        self.assertEqual(queued_release.stands, Stands.WAITING)
        self._check_retired_inventory(observe_host())
        self._finish_production(queued_release)
        self._check_retired_inventory(observe_host())

    def _check_retired_inventory(self, checked: monitor.Snapshot) -> None:
        body = json.loads(checked.body)
        self.assertTrue(body["data_sets"])
        self.assertFalse(body["web_addresses"])
        self.assertFalse(body["lanes"])
        self.assertNotEqual(monitor.summarize_host(checked, "", "", "").condition, "Down")
        product = self.product.ids[0]
        self.assertTrue(lane_models.data_health(self.product, checked)[product].before_production)
        self.assertFalse(lane_models.data_health(self.product, None)[product].before_production)

    def _finish_production(self, row: MoveRequest, *, data_set: str | None = "before-live") -> None:
        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The gated release was not taken up.")
        self.assertTrue(
            self.store.end(
                taken.attempt,
                Stands.DONE,
                {"outcome": Outcome.SWITCHED, "build": row.build, "data_set": data_set},
                None,
                decided=Verdict.COMMITTED,
            )
        )

    def test_only_a_requested_passing_testing_move_opens_one_inbox_notice_without_email(self) -> None:
        reviews = records(self.env, ReleaseReview)
        reviews.browse(self.number).unlink()
        self.client.write({"notification_type": "email"})
        self.other.write({"notification_type": "email"})
        mail = self.env["mail.mail"]
        notifications = self.env["mail.notification"]
        previous_mail = mail.search([])
        for requested, done in ((False, True), (True, False)):
            self._finish_testing(self._testing_request(BUILD, requested=requested), self.reading, done=done)
            self.assertFalse(reviews.search([("product_id", "=", self.product.id)]))
        row = self._testing_request(BUILD)
        row.message_subscribe(partner_ids=self.other["partner_id"].ids)  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType]
        with patch.object(type(mail), "create", side_effect=AssertionError("Release invitation attempted to create email")):
            self._finish_testing(row, self.reading)
        review = reviews.search([("product_id", "=", self.product.id)])
        self.assertEqual(len(review), 1)
        self.assertEqual(review["asked_by_id"], self.env.user)
        self.assertEqual(row["answer"]["release_review"]["review"], review.id)
        notice = notifications.search(
            [
                ("mail_message_id.model", "=", "launchplane.request"),
                ("mail_message_id.res_id", "=", row.id),
                ("notification_type", "=", "inbox"),
            ]
        )
        self.assertEqual(notice["res_partner_id"], self.client["partner_id"])
        self.assertEqual(len(notice), 1)
        self.assertEqual(review["notice_id"], notice["mail_message_id"])
        self.assertTrue(notice.with_user(self.client).has_access("read"))
        self.assertFalse(notice.with_user(self.other).has_access("read"))
        self.assertEqual(mail.search([]), previous_mail)
        again = self._testing_request(BUILD)
        self._finish_testing(again, self.reading)
        replacement = reviews.browse(again["answer"]["release_review"]["review"])
        self.assertNotEqual(replacement, review)
        self.assertEqual(replacement["testing_id"], again)
        self.assertTrue(
            notifications.search([("mail_message_id.model", "=", "launchplane.request"), ("mail_message_id.res_id", "=", again.id)])
        )
        self.assertEqual(mail.search([]), previous_mail)

    def test_check_completion_opens_the_waiting_review_and_newer_ready_build_replaces_it(self) -> None:
        self.product.description = ODOO_DESCRIPTION
        reviews = records(self.env, ReleaseReview)
        older = reviews.browse(self.number)
        newer = f"fixture@sha256:{'c' * 64}"
        row = self._testing_request(newer)
        check_asked = Asked(product=str(self.product.name), lane="testing", work=Work.CHECK, build=newer)
        with patch.object(requests, "executor_running", return_value=True):
            self._finish_testing(row, InvitationCheck(check_asked))
        self.assertEqual(row["answer"]["release_review"]["next_actor"], "Lane worker")
        self.assertEqual(reviews.search([("product_id", "=", self.product.id)]), older)
        self._passed(self.backup, newer)
        reading = replace(self.reading, proof=replace(self.proof, build=newer))
        check = records(self.env, MoveRequest).search(
            [("product_id", "=", self.product.id), ("work", "=", Work.CHECK), ("stands", "=", Stands.WAITING)]
        )
        self.assertEqual(len(check), 1)
        self._finish_testing(check, replace(reading, testing=str(row.generation)))
        current_review = reviews.search([("product_id", "=", self.product.id)], limit=1)
        self.assertNotEqual(current_review, older)
        self.assertEqual(current_review.build, newer)
        self.assertEqual(current_review["testing_id"], row)
        row.invalidate_recordset()
        self.assertEqual(row["answer"]["release_review"]["review"], current_review.id)
        self.assertEqual(current_review["asked_by_id"], self.env.user)
        self.assertFalse(older._is_current())  # pyright: ignore[reportPrivateUsage]

        self._sign_in(self.client)
        self.assertIn("Tested on a copy of your data", self._record(current_review.ids[0])["details"])
        cleaned = {"image": "postgres:18", "testing": {"clean": ["clean"], "check": ["check"]}}
        for database, told in (({"image": "postgres:18"}, False), (cleaned, True)):
            self.product.sudo().description = {"database": database}
            self.env.flush_all()
            self.assertEqual("Tested on a copy of your data" in self._record(current_review.ids[0])["details"], told)

    def test_a_failed_or_waiting_check_never_opens_the_review(self) -> None:
        self.product.description = ODOO_DESCRIPTION
        reviews = records(self.env, ReleaseReview)
        reviews.browse(self.number).unlink()
        asked = Asked(product=str(self.product.name), lane="testing", work=Work.CHECK, build=BUILD)
        failed = self._testing_request(BUILD)
        self._finish_testing(failed, InvitationCheck(asked))
        refresh = records(self.env, MoveRequest).browse(failed["answer"]["release_review"]["check"])
        self._finish_testing(refresh, self.reading, done=False)
        state = release_reviews.check_wait(failed, failed["answer"]["release_review"])
        self.assertEqual(state["waiting"], refresh.error)
        self.assertEqual(state["next_actor"], "Testing operator")
        self.assertFalse(reviews.search([("product_id", "=", self.product.id)]))

        retry = self._testing_request(BUILD)
        self._finish_testing(retry, InvitationCheck(asked))
        refresh = records(self.env, MoveRequest).browse(retry["answer"]["release_review"]["check"])
        attempt = self.store.take_up(refresh.ids[0])
        if attempt is None:
            raise AssertionError("Refresh was not taken up.")
        self.store.leave_open(attempt.attempt, "The backup server did not answer.", waiting_for="Storage operator")
        refresh.invalidate_recordset()
        self.assertEqual(refresh.stands, Stands.WAITING)
        with patch.object(requests, "executor_running", return_value=True):
            state = release_reviews.check_wait(retry, retry["answer"]["release_review"])
        self.assertEqual((state["waiting"], state["next_actor"]), ("The backup server did not answer.", "Storage operator"))
        self.assertFalse(reviews.search([("product_id", "=", self.product.id)]))

    def test_a_release_accepted_without_a_pass_on_fresh_data_does_not_start(self) -> None:
        proof = replace(self.proof, snapshot=None)
        accepted = AcceptedRelease(proof, RequestStore.description(self.product), str(self.production_source.build), retry=False)
        lanes = BedLanes(Mock(), Mock(), self.store)
        backup = Mock()
        with patch.object(self.store, "release_permission", return_value=None):
            with cast(TestCase, self).assertRaisesRegex(Stopped, "fresh production data"):
                lanes.require_release_start(accepted, self.production_source, "release", backup)
            backup.assert_not_called()
            with patch.object(lanes, "retest_release", return_value=self.proof):
                retried = lanes.require_release_start(replace(accepted, retry=True), self.production_source, "retry", Mock())
            self.assertEqual(retried, self.proof)
            hotfix = replace(accepted, temporary_hotfix=True)
            self.assertEqual(lanes.require_release_start(hotfix, self.production_source, "release", backup), proof)
        backup.assert_called_once()

    def test_a_refresh_candidate_is_retired_before_the_refresh_waits_or_fails(self) -> None:
        row = self._testing_request(BUILD, refresh=True)
        request = requests.as_request(row)
        proxy = Mock()
        lanes = BedLanes(Mock(), proxy, self.store)
        target = LaneBuild(product=request.product, lane="testing", build=BUILD)
        candidate: list[str] = []
        proxy.gate.fence.return_value.verdict = Verdict.NONE
        proxy.gate.verdict.return_value.verdict = Verdict.NONE

        def retire(*_args: object, **_kwargs: object) -> list[str]:
            candidate.clear()
            return ["Could not read the serving database's logins."]

        for error in (
            RefreshWaiting("Production turn busy.", "Lane worker"),
            ContainerHostError("Production could not be read."),
            Stopped("The candidate failed its check."),
        ):
            with (
                cast(TestCase, self).subTest(error=type(error).__name__),
                patch.object(lanes, "clean_up", side_effect=retire) as cleanup,
                patch.object(lanes, "refresh_testing", side_effect=error),
                cast(TestCase, self).assertRaisesRegex(type(error), str(error)),
            ):
                candidate.append(target.build)
                lanes.refresh(request, 1)
            cleanup.assert_called_once()
            self.assertFalse(candidate)

    def test_a_passed_check_is_recorded_and_its_copy_deleted_without_touching_testing(self) -> None:
        self.product.description = ODOO_DESCRIPTION
        request = self._awaited_check()
        row = records(self.env, MoveRequest).browse(request.id)
        host, proxy = Mock(), Mock()
        proxy.gate.fence.return_value.verdict = proxy.gate.verdict.return_value.verdict = Verdict.NONE
        lanes = BedLanes(host, proxy, self.store)
        active = self.production_source.model_copy(update={"lane": "testing", "build": BUILD, "generation": self.reading.testing})
        route = LaneRoute(LoadedRoute(active.container, RouteStatus.ENABLED), None)
        testing = LaneReading(str(self.product.name), "testing", route, instances=(active,))
        checked = self_move.unmoved(testing).model_copy(update={"outcome": Outcome.CHECKED})
        done: list[str] = []

        def discard(*_args: object, **_kwargs: object) -> set[str]:
            done.append("copy deleted")
            return set()

        host.discard_restores.side_effect = discard
        with (
            patch.object(lanes, "read", return_value=Mock(lane=Mock(return_value=testing))),
            patch.object(lanes, "production_for_testing", return_value=self.production_source),
            patch.object(lanes, "empty_prelaunch_source", return_value=False),
            patch.object(lanes, "refresh_backup", return_value=self.snapshot),
            patch.object(lanes, "clean_up") as clean_up,
            patch.object(self_move, "serving_data_set", return_value="what-testers-entered"),
            patch.object(lanes, "restore_copy", side_effect=[Stopped("The home page failed."), checked, checked]) as restore,
        ):
            with cast(TestCase, self).assertRaisesRegex(Stopped, "home page failed"):
                lanes.refresh(request, 1)
            clean_up.side_effect = ContainerHostRefused("The copy is in use.")
            with cast(TestCase, self).assertRaisesRegex(Waiting, "copy is in use"):
                lanes.refresh(request, 1)
            self.assertFalse(row["passed_backup_id"], "A pass was recorded while its copy was still there.")
            clean_up.side_effect = None
            done.clear()
            self.assertEqual(lanes.refresh(request, 2).outcome, Outcome.CHECKED)
            self.assertTrue(restore.call_args.kwargs["private"])
            self.assertEqual((row["passed_backup_id"], bool(row.passed_settings)), (self.backup, True))
            self.assertEqual(done[-1:], ["copy deleted"])
            self.assertEqual(restore.call_count, 3)
            with (
                patch.object(lanes, "refresh_backup", side_effect=ContainerHostError("Production did not answer.")),
            ):
                taken = self.store.take_up(request.id)
                if taken is None:
                    raise AssertionError("The check was not taken up.")
                Worker(self.store, lanes, host).ended_or_left_open(request, taken.attempt, NOBODY, again=False)
        row.invalidate_recordset()
        self.assertEqual(row.stands, Stands.WAITING, "A check that cannot read production must not hold Testing.")
        proxy.switch.assert_not_called()
        self.assertFalse(row.displaced_data_set)

    def test_two_release_requests_of_a_website_with_its_own_database_each_pass_and_go_to_production(self) -> None:
        cleaned = {"image": "postgres:18", "testing": {"clean": ["clean"], "check": ["check"]}}
        self.product.description = {"database": cleaned}
        host, proxy = Mock(), Mock()
        host.discard_restores.return_value = set()
        proxy.gate.fence.return_value.verdict = proxy.gate.verdict.return_value.verdict = Verdict.NONE
        lanes, name = BedLanes(host, proxy, self.store), str(self.product.name)
        live, taken = self.production_source, datetime.now(UTC).replace(microsecond=0)
        for number, build in enumerate(f"fixture@sha256:{digit * 64}" for digit in "cd"):
            request = self._testing_request(build)
            active = live.model_copy(update={"lane": "testing", "build": build, "generation": str(request.generation)})
            route = LaneRoute(LoadedRoute(active.container, RouteStatus.ENABLED), None)
            testing = LaneReading(name, "testing", route, instances=(active,))
            facts = self.snapshot.facts.model_copy(update={"build": live.build, "generation": f"live-{number}", "files": False})
            backup = replace(self.snapshot, name=f"live-{number}", guid=f"live-{number}", created=taken, facts=facts)
            self.store.record_replica(self.product.ids[0], backup)
            checked = self_move.unmoved(testing).model_copy(update={"outcome": Outcome.CHECKED})
            with (
                patch.object(self_move, "serving_data_set", return_value="what-testers-entered"),
                patch.object(lanes, "read", return_value=Mock(lane=Mock(return_value=testing))),
                patch.object(lanes, "production_for_testing", return_value=live),
                patch.object(lanes, "empty_prelaunch_source", return_value=False),
                patch.object(lanes, "refresh_backup", return_value=backup),
                patch.object(lanes, "clean_up"),
                patch.object(lanes, "restore_copy", return_value=checked),
            ):
                proof = partial(
                    lanes.invitation_backup, name, build, datetime.now(UTC), defer=True, testing=testing, production=live
                )
                with cast(TestCase, self).assertRaises(InvitationCheck) as needed:
                    proof()
                self._finish_testing(request, needed.exception)
                check = records(self.env, MoveRequest).browse(request["answer"]["release_review"]["check"])
                self.assertEqual(lanes.refresh(requests.as_request(check), 1).outcome, Outcome.CHECKED)
                passed = replace(self.reading, proof=proof(), baseline=str(live.build), original=str(live.generation))
            self._finish_testing(check, replace(passed, testing=str(request.generation)))
            review = records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)], limit=1)
            self.assertEqual((review.build, review["testing_id"], recorded_snapshot(review["backup_id"])), (build, request, backup))
            self._sign_in(self.client)
            with (
                patch.object(release_reviews, "call_operation", self._socket),
                patch.object(release_reviews, "observe", return_value=replace(passed, testing=str(request.generation))),
            ):
                accepted = self._post("accept", number=review.ids[0])
            self.assertEqual(accepted.status_code, 202, accepted.text)
            self.env.invalidate_all()
            released = records(self.env, MoveRequest).search([("release_review_id", "=", review.id), ("lane", "=", "production")])
            self.assertEqual((released.build, released.stands), (build, Stands.WAITING))
            # The next backup is taken once this version is live. One from before would not count.
            went_live = (taken - timedelta(minutes=1)).replace(tzinfo=None)
            released.record_end(Stands.DONE, {"release_verdict": Verdict.COMMITTED}, at=went_live)
            live = live.model_copy(update={"build": build, "generation": str(released.generation)})

    def test_unconfirmed_candidate_retirement_cannot_be_replaced_or_cancelled_as_waiting(self) -> None:
        row = self._testing_request(BUILD, refresh=True)
        attempt = self.store.take_up(row.ids[0])
        if attempt is None:
            raise AssertionError("The refresh was not taken up.")
        queued = self._testing_request(BUILD, refresh=True)
        proxy = Mock()
        proxy.gate.fence.return_value.verdict = Verdict.NONE
        host = Mock()
        lanes = BedLanes(host, proxy, self.store)
        worker = Worker(self.store, lanes, host)
        with (
            patch.object(lanes, "refresh_testing", side_effect=RefreshWaiting("No archive.", "Storage operator")),
            patch.object(lanes, "clean_up", side_effect=ContainerHostError("Testing host could not be read.")),
        ):
            worker.ended_or_left_open(requests.as_request(row), attempt.attempt, NOBODY, again=False)
        row.invalidate_recordset()
        self.assertEqual(row.stands, Stands.WORKING)
        self.assertEqual(queued.stands, Stands.WAITING)
        self.assertIn("No archive. Could not confirm retirement", row.error or "")
        self.assertIsNotNone(self.store.cancel(row.ids[0], self.env.uid))
        self.assertEqual(row.stands, Stands.WORKING)
        retry = self.store.take_up(row.ids[0])
        self.assertTrue(retry and retry.again)

    def test_a_post_switch_failure_keeps_its_original_error_and_serving_candidate(self) -> None:
        row = self._testing_request(BUILD, refresh=True)
        proxy = Mock()
        proxy.gate.fence.return_value.verdict = Verdict.COMMITTED
        lanes = BedLanes(Mock(), proxy, self.store)
        with (
            patch.object(lanes, "refresh_testing", side_effect=Stopped("The background service did not stay up.")),
            patch.object(lanes, "clean_up") as cleanup,
            cast(TestCase, self).assertRaisesRegex(Stopped, "The background service did not stay up"),
        ):
            lanes.refresh(requests.as_request(row), 2)
        cleanup.assert_not_called()

    def test_review_opening_retries_while_another_lane_is_working(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).unlink()
        asked = Asked(
            product=str(self.product.name),
            lane="testing",
            work=Work.MOVE,
            build=BUILD,
            release_changes="New layout",
            release_asked_by_id=self.env.uid,
        )
        admitted = self.store.admit(asked, self.env.uid, "reconcile")
        row = records(self.env, MoveRequest).browse(admitted.id)
        self._finish_testing(row, ContainerHostError("Host temporarily gone"))
        self.assertTrue(row.retry_at)
        self.assertFalse(records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)]))
        due = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        row.retry_at = due
        other = records(self.env, Product).create(
            {"name": "another-release", "client_id": self.client["partner_id"].id, "responsible_id": self.env.uid}
        )
        first = self.store.admit(asked.model_copy(update={"product": other.name}), self.env.uid, "first-retry")
        earlier = records(self.env, MoveRequest).browse(first.id)
        self._finish_testing(earlier, ContainerHostError("Host temporarily gone"))
        earlier.retry_at = due - timedelta(seconds=1)
        preview = self.store.admit(
            Asked(product=asked.product, lane="preview-7", work=Work.MOVE, build=BUILD), self.env.uid, "busy-preview"
        )
        self.assertIsNotNone(self.store.take_up(preview.id))

        def read_while_another_retry_starts(*_args: object, **_kwargs: object) -> ReleaseReading:
            row.retry_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=1)
            return replace(self.reading, testing=str(row.generation))

        def read_displaced_production(*_args: object, **_kwargs: object) -> ReleaseReading:
            return replace(read_while_another_retry_starts(), original="displaced")

        with (
            self.store.turn(str(other.name), "testing") as other_turn,
            self.store.turn(asked.product, "preview-7") as preview_turn,
            patch.object(release_reviews, "observe") as observe,
        ):
            self.assertIsNotNone(other_turn)
            self.assertIsNotNone(preview_turn)
            observe.side_effect = read_displaced_production
            self.assertIn(preview.id, [request.id for request in self.store.next_up()])
            self.assertTrue(row.retry_at, "A stale read cleared the newer retry.")
            row.retry_at = due
            observe.side_effect = read_while_another_retry_starts
            self.assertIn(preview.id, [request.id for request in self.store.next_up()])
        replay = self.store.admit(asked, self.env.uid, "reconcile")
        result = (replay.answer or {})["release_review"]
        self.assertIn("review", result)
        review = records(self.env, ReleaseReview).browse(result["review"])
        self.assertTrue(review["notice_id"])
        row.invalidate_recordset()
        self.assertFalse(row.retry_at)
        review._save_decision(self.client.ids[0], "reject", "Keep the old build")  # pyright: ignore[reportPrivateUsage]
        result = (self.store.admit(asked, self.env.uid, "reconcile").answer or {})["release_review"]
        self.assertEqual(result["decision"], "reject")
        self.assertIsNone(result["waiting"])

    def test_a_check_ends_once_testing_runs_a_newer_version(self) -> None:
        intent = Asked(
            product=str(self.product.name),
            lane="testing",
            work=Work.MOVE,
            build=BUILD,
            release_changes="Old layout",
            release_asked_by_id=self.env.uid,
        )
        admitted = self.store.admit(intent, self.env.uid, "old-refresh")
        old_move = records(self.env, MoveRequest).browse(admitted.id)
        self._finish_testing(old_move, InvitationCheck(Asked(product=intent.product, lane="testing", work=Work.CHECK, build=BUILD)))
        older = records(self.env, MoveRequest).browse(old_move["answer"]["release_review"]["check"])
        newer = f"fixture@sha256:{'c' * 64}"
        row = self._testing_request(newer)
        self._finish_testing(row, self.reading)
        self.assertIsNone(self.store.take_up(older.ids[0]))
        older.invalidate_recordset()
        self.assertEqual(older.stands, Stands.REPLACED)
        replay = self.store.admit(intent, self.env.uid, "old-refresh")
        result = (replay.answer or {})["release_review"]
        self.assertIn("replaced", result["waiting"])
        self.assertEqual(result["next_actor"], "Release requester")

    def test_replay_reads_testing_after_an_unrequested_newer_move(self) -> None:
        intent = Asked(
            product=str(self.product.name),
            lane="testing",
            work=Work.MOVE,
            build=BUILD,
            release_changes="Old layout",
            release_asked_by_id=self.env.uid,
        )
        admitted = self.store.admit(intent, self.env.uid, "old-review")
        row = records(self.env, MoveRequest).browse(admitted.id)
        self._finish_testing(row, self.reading)
        newer = self._testing_request(f"fixture@sha256:{'c' * 64}", requested=False)
        self._finish_testing(newer, self.reading)
        replay = self.store.admit(intent, self.env.uid, "old-review")
        with patch.object(release_reviews, "observe", side_effect=Stopped("The requested build must pass testing.")):
            status = release_reviews.review_status(self.env, replay.id, from_request=True)
            self.assertEqual(status.status, 409)
            self.assertEqual(
                release_reviews.review_status(self.env(user=self.other.ids[0], su=False), replay.id, from_request=True).status, 404
            )
        with patch.object(release_reviews, "call_operation", return_value=status):
            projected = release_reviews.project_review_answer(self.env, replay.id, replay.answer) or {}
        result = projected["release_review"]
        if not isinstance(result, dict):
            raise AssertionError("The replay did not report review status.")
        self.assertIn("must pass testing", str(result["waiting"]))
        self.assertEqual(result["next_actor"], "Testing operator")

    def test_waiting_refresh_disables_acceptance_and_names_the_actor(self) -> None:
        self._testing_request(BUILD, refresh=True)
        self._sign_in(self.client)
        with patch.object(requests, "executor_running", return_value=True):
            record = self._record()
        self.assertEqual(record["state"], "Waiting")
        self.assertFalse(record["can_agree"])
        self.assertTrue(record["can_refuse"])

    def test_stateless_release_binds_the_tested_build_and_waits_for_the_production_backup(self) -> None:
        self.product["description"] = {}
        row = self._testing_request(BUILD)
        active = self.production_source.model_copy(update={"data_set": None})
        candidate = active.model_copy(update={"lane": "testing", "build": BUILD, "generation": str(row.generation)})
        route = LaneRoute(LoadedRoute(candidate.container, RouteStatus.ENABLED), None)
        testing = LaneReading(self.proof.product, "testing", route, instances=(candidate,))
        attached = Mock(address="tcp://scratch.example", id=0, is_default=True)
        attached.connect.return_value.secrets_seen.return_value = ()
        storage = Mock()
        storage.open.return_value = nullcontext(Mock())
        production = Mock()
        production_route = LaneRoute(
            LoadedRoute(active.container, RouteStatus.ENABLED),
            WrittenRoute(active.container, datetime.now(UTC), "", str(active.generation)),
        )
        serving = LaneReading(active.product, "production", production_route, instances=(active,))
        production.read.return_value.lane.return_value = serving
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        lanes.scratch = attached.connect.return_value
        with (
            patch.object(self.env.cr, "rollback"),
            patch.object(release_reviews, "lane_host", return_value=attached),
            patch.object(release_reviews.ProductionStorage, "for_product", return_value=storage),
            patch.object(release_reviews, "BedLanes", return_value=lanes),
            patch.object(release_reviews, "Lanes", return_value=production),
            patch.object(self_move, "Lanes", return_value=production),
            patch.object(release_reviews, "TraefikProxy"),
            patch.object(lanes, "read", return_value=Mock(lane=Mock(return_value=testing))),
            patch.object(lanes, "tested_proof") as restore,
        ):
            with TestCase.assertRaises(cast(TestCase, self), Stopped):
                release_reviews.observe(self.env, self.product, BASELINE)
            reading = release_reviews.observe(self.env, self.product, BUILD, inviting=True)
            with TestCase.assertRaises(cast(TestCase, self), RefreshWaiting):
                lanes.production_for_testing(active.product)
            self._finish_testing(row, reading)
            self.assertIn("review", row["answer"]["release_review"], row["answer"])
            production.read.return_value.lane.return_value = replace(
                serving, instances=(active.model_copy(update={"data_set": "unexpected"}),)
            )
            with TestCase.assertRaises(cast(TestCase, self), ReviewNotReady) as unavailable:
                release_reviews.observe(self.env, self.product, BUILD, inviting=True)
            self.assertEqual(unavailable.exception.actor, "Testing operator")
        restore.assert_not_called()
        self.assertIsInstance(reading.proof, WebsiteInvitation)

        review = records(self.env, ReleaseReview).browse(row["answer"]["release_review"]["review"])
        self.assertFalse(review["backup_id"])
        self.assertEqual(review["testing_id"], row)
        with TestCase.assertRaises(cast(TestCase, self), ReviewNotReady):
            release_reviews.match_review(review, replace(reading, testing=self.reading.testing, testing_settings="changed"))
        with TestCase.assertRaises(cast(TestCase, self), ReviewNotReady):
            release_reviews.match_review(review, replace(reading, original=str(row.generation)))

        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=reading),
        ):
            after = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=2)
            answer = self._post("accept", number=review.ids[0], release_at=after.replace(tzinfo=None))
        self.assertEqual(answer.status_code, 202, answer.text)
        release = records(self.env, MoveRequest).browse(answer.json()["request"])
        self.assertEqual(release.build, BUILD)
        self.assertFalse(release["accepted_backup_id"])
        later = f"fixture@sha256:{'c' * 64}"
        with patch("odoo.addons.launchplane.store.datetime") as clock:
            clock.now.return_value = after - timedelta(minutes=1)
            self.assertIsNone(self.store.take_up(release.ids[0]))
        self._testing_request(later).write({"stands": Stands.DONE})
        with patch("odoo.addons.launchplane.store.datetime") as clock:
            clock.now.return_value = after
            self.assertIsNotNone(self.store.take_up(release.ids[0]))
        accepted = self.store.accepted_release(str(release.generation))
        if accepted is None:
            raise AssertionError("The accepted website release could not be read.")
        self.assertEqual(accepted.invitation.build, BUILD)
        check = Mock(side_effect=RefreshWaiting("Waiting for its checked PBS backup.", "Launchplane"))
        with TestCase.assertRaises(cast(TestCase, self), RefreshWaiting):
            lanes.require_release_start(accepted, active, str(release.generation), check)
        check.assert_called_once()
        check.side_effect = None
        self.assertEqual(lanes.require_release_start(accepted, active, str(release.generation), check), reading.proof)

    def test_checked_backup_does_not_close_production_while_another_guest_backs_up(self) -> None:
        facts = self.snapshot.facts
        data = DataSet(product=facts.product, lane=facts.lane, data_set=facts.data_set, volumes=("db",), databases=(), networks=())
        lane = LaneReading(facts.product, facts.lane, LaneRoute(None, None), data_sets=(data,))
        target = LaneBuild(product=lane.product, lane=lane.lane, build=BUILD)
        guest = Mock()
        guest.check_backup.return_value = self.snapshot
        guest.storage_busy.return_value = True
        guest.snapshot.return_value = None
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        with (
            patch.object(self.store, "release_backup_task", return_value="UPID:checked-backup"),
            cast(TestCase, self).assertRaises(RefreshWaiting) as waiting,
        ):
            serving = self.production_source
            lanes.require_guest_release_backup(guest, target, lane, serving, self.proof.registration, Mock(generation="release"))
        self.assertEqual((waiting.exception.actor, str(waiting.exception)), ("Launchplane", OTHER_BACKUP))
        guest.snapshot.assert_not_called()

    def test_a_planned_release_that_meets_another_backup_waits_says_why_and_goes_on_by_itself(self) -> None:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
        row.release_at = row.retry_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        accepted = self.store.accepted_release(str(row.generation))
        self.assertIsNotNone(accepted)
        lane = LaneReading(str(self.product.name), "production", LaneRoute(None, None))
        target = LaneBuild(product=lane.product, lane=lane.lane, build=BUILD)
        active = self.production_source.model_copy(update={"data_set": None})
        guest = Mock(spec=GuestBackup)
        guest.start_backup.return_value = None
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        for _ in range(2):
            taken = self.store.take_up(row.ids[0])
            if taken is None:
                raise AssertionError("The worker did not try the release again.")
            with cast(TestCase, self).assertRaises(RefreshWaiting) as waiting:
                lanes.require_guest_release_backup(guest, target, lane, active, self.product.ids[0], Mock(generation=row.generation))
            self.store.leave_open(taken.attempt, str(waiting.exception), waiting_for=waiting.exception.actor)
            row.waiting_since = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
            row.invalidate_recordset()
            with patch.object(requests, "executor_running", return_value=True):
                self.assertFalse(row.overdue, "An hour of another backup is not a stuck release.")
                self.assertIn(OTHER_BACKUP, self._record()["details"])
                self.assertEqual(self._record()["state"], "Waiting")
                self.assertEqual(client_bar.accepted_stage(row["release_review_id"]), ("backup", None))
            with patch.object(requests, "executor_running", return_value=False):
                row.invalidate_recordset()
                self.assertNotIn(OTHER_BACKUP, self._record()["details"], "A stopped worker is what holds it up now.")
            row.retry_at = False
        guest.snapshot.assert_not_called()
        self.assertFalse(row.release_pause_observed_at or row.release_switch_sent)
        guest.start_backup.return_value = self.snapshot
        guest.storage_busy.return_value = False
        guest.snapshot.return_value = None
        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The worker did not try the release again.")
        lanes.require_guest_release_backup(guest, target, lane, active, self.product.ids[0], Mock(generation=row.generation))
        guest.check_snapshot.assert_called_once()
        self.store.end_other_backup(taken.attempt)
        row.invalidate_recordset()
        self.assertNotIn(OTHER_BACKUP, self._record()["details"], "The backup ended, so nothing says it is in the way.")

    def _planned_release(self, *, late: timedelta) -> MoveRequest:
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            row = self._accept_scheduled_release()
        row.release_at = row.retry_at = datetime.now(UTC).replace(tzinfo=None) - late
        return row

    def _set_aside_late(self) -> None:
        self.env.invalidate_all()
        late_releases.set_aside_late_releases(Mock(cursor=lambda: nullcontext(self.env.cr)), datetime.now(UTC))
        self.env.invalidate_all()

    def test_a_planned_release_starts_up_to_an_hour_late_and_not_after(self) -> None:
        row = self._planned_release(late=timedelta(minutes=59))
        on_time = row.release_at
        self._set_aside_late()
        self.assertFalse(requests.was_set_aside(row))
        row.release_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=61)
        self.assertIsNone(self.store.take_up(row.ids[0]), "The worker refuses it even before housekeeping has looked.")
        row.release_at = on_time
        self.assertIsNotNone(self.store.take_up(row.ids[0]))

    def test_a_pause_after_the_first_try_does_not_let_a_late_release_start(self) -> None:
        row = self._planned_release(late=timedelta(minutes=30))
        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The worker did not try the release.")
        self.store.leave_open(taken.attempt, RELEASE_HELD, waiting_for="Control administrator")
        row.write({"release_at": datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=61), "retry_at": False})
        self.assertIsNone(self.store.take_up(row.ids[0]))
        self._set_aside_late()
        self.assertTrue(requests.was_set_aside(row["replaced_by_id"]))

    def test_a_try_that_crashed_before_doing_anything_does_not_start_late(self) -> None:
        row = self._planned_release(late=timedelta(minutes=30))
        self.assertIsNotNone(self.store.take_up(row.ids[0]))
        row.release_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=61)
        with patch.object(self.store, "held_back_after_crashes", return_value=row.browse()):
            self.assertIsNone(self.store.take_up(row.ids[0]))
        self._set_aside_late()
        self.assertTrue(requests.was_set_aside(row["replaced_by_id"]))

    def test_a_late_release_names_the_work_that_was_ahead_of_it(self) -> None:
        row = self._planned_release(late=timedelta(hours=2))
        ahead = {"product": row.product, "product_id": self.product.id, "lane": "production", "lane_id": row["lane_id"].id}
        records(self.env, MoveRequest).create(ahead | {"work": Work.RESTART, "stands": "working"})
        self._set_aside_late()
        self.assertEqual(row.error, f"{requests.LATE} Other work on the site was still running.")

    def test_now_starts_however_long_it_waited(self) -> None:
        row = self._planned_release(late=timedelta(hours=9))
        row.release_at = False
        self._set_aside_late()
        self.assertIsNotNone(self.store.take_up(row.ids[0]))

    @patch.object(requests, "executor_running", new=Mock(return_value=True))
    def test_a_late_release_says_why_and_starts_once_a_new_time_is_picked(self) -> None:
        row = self._planned_release(late=timedelta(hours=2))
        review = row["release_review_id"]
        for held, why in ((True, "Updates were paused."), (False, "")):
            with self.subTest(why=why):
                row.write({"error": False, "waiting_for": False})
                self.product.releases_held = held
                self._set_aside_late()
                self.assertEqual(row.error, f"{requests.LATE} {why}".strip())
        self.assertEqual((row.next_actor, row.overdue), ("Client", False))
        self.assertEqual(client_bar.accepted_stage(review), ("late", None))
        self.assertEqual(self._record()["state"], "Didn't start")
        self.assertIn("Pick a new time.", release_reviews.under_way_line(review, row))
        self.assertFalse(row["attempt_ids"])
        self.assertIsNone(self.store.take_up(row.ids[0]))
        row.failure_notified = True
        seen = {"request_id": row.id, "product_id": self.product.id, "seen_at": row.release_at, "start": "now"}
        with patch.object(release_schedule, "accepted_by_reader", return_value=True):
            cast(release_schedule.ReleaseSchedule, self.env["launchplane.release.schedule"].create(seen)).action_save()
        self.assertFalse(row.failure_notified, "If it's late again, that is news again.")
        self.assertIsNotNone(self.store.take_up(row.ids[0]))

    @patch.object(requests, "executor_running", new=Mock(return_value=True))
    def test_a_late_release_behind_another_backup_stops_only_before_its_own_work(self) -> None:
        row = self._planned_release(late=timedelta(minutes=30))
        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The worker did not try the release.")
        row.release_backup_task = "UPID:own-backup"
        row.release_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=90)
        self._set_aside_late()
        self.assertEqual(row.stands, "working", "It isn't stopped in the middle of a try.")
        self.store.leave_open(taken.attempt, BACKING_UP, waiting_for="Launchplane")
        self._set_aside_late()
        self.assertEqual(row.stands, "working", "Its own backup is its own work.")
        row.write({"error": OTHER_BACKUP})
        begun = records(self.env, EventRecord).create(
            {"attempt_id": taken.attempt, "saved_did": "make the database volume of the data set copy"}
        )
        self._set_aside_late()
        self.assertEqual(row.stands, "working", "It has begun, so it finishes.")
        begun.saved_did = "check deployment capacity for small"
        self._set_aside_late()
        waiting = row["replaced_by_id"]
        self.assertEqual((row.stands, waiting.stands), ("replaced", "waiting"))
        self.assertEqual(waiting.error, f"{requests.LATE} Another backup was still running.")
        self.assertFalse(waiting.release_backup_task, "A backup from before the new time must not count for it.")
        self.assertTrue(release_schedule.has_open_time(waiting))
        self.assertIsNone(self.store.take_up(waiting.id))
        waiting.release_at = False
        self.assertIsNotNone(self.store.take_up(waiting.id))

    def test_stateless_production_needs_a_checked_lxc_snapshot_after_the_pbs_backup(self) -> None:
        active = self.production_source.model_copy(update={"data_set": None})
        lane = LaneReading(active.product, "production", LaneRoute(None, None))
        target = LaneBuild(product=active.product, lane="production", build=BUILD, settings_revision=active.settings_revision)
        proof = WebsiteInvitation(self.proof.registration, active.product, BUILD, self.proof.invited_at)
        source = Mock()
        guest = source.open_guest_backup.return_value
        guest.start_backup.return_value = self.snapshot
        guest.storage_busy.return_value = False
        guest.snapshot.return_value = None
        guest.check_snapshot.side_effect = GuestBackupError("The fixture snapshot could not be verified.")
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        with (
            patch.object(self.store, "release_backup_task", return_value=None),
            TestCase.assertRaises(cast(TestCase, self), RefreshWaiting),
        ):
            lanes.check_release_backup(source, target, lane, active, proof, Mock(generation="website-release"))
        source.lane_storage.assert_not_called()
        guest.start_backup.assert_called_once()
        guest.check_snapshot.assert_called_once()

    def test_first_ordinary_bot_release_checks_the_shared_guests_backup_and_snapshot_with_dockers_data(self) -> None:
        product = self.proof.product
        target = LaneBuild(product=product, lane="production", build=BUILD)
        lane = LaneReading(product, "production", LaneRoute(None, None))
        proof = FirstProductionInvitation(self.proof.registration, product, BUILD, self.proof.invited_at)
        guest = Mock(spec=GuestBackup)
        source = Mock(
            spec=ContainerHost,
            open_guest_backup=Mock(return_value=guest),
            bot_state_folder=Mock(return_value="/var/lib/docker/volumes/state/_data"),
        )
        guest.start_backup.return_value = self.snapshot
        lanes = BedLanes(source, Mock(), self.store)
        description = ProductDescription(single_instance=True, health_path="/health")
        release = lanes.release_lanes(description, source, Mock())
        self.assertIs(release.host, source)
        with patch.object(self.store, "release_backup_task", return_value=None):
            lanes.check_release_backup(
                source, target, lane, None, proof, Mock(generation="ordinary-bot"), first=True, shared_bot_host=True
            )
        guest.start_backup.assert_called_once()
        guest.check_snapshot.assert_called_once()
        guest.bind_folder.assert_called_once_with("/var/lib/docker/volumes/state/_data")
        source.system_information.assert_not_called()

    def test_a_later_database_release_still_refuses_a_shared_testing_and_production_host(self) -> None:
        product = self.proof.product
        target = LaneBuild(product=product, lane="production", build=BUILD)
        lane = LaneReading(product, "production", LaneRoute(None, None))
        scratch = Mock(address="tcp://testing.example", system_information=Mock(return_value={"ID": "same-host"}))
        production = Mock(address="tcp://production.example", system_information=Mock(return_value={"ID": "same-host"}))
        lanes = BedLanes(scratch, Mock(), self.store)
        with cast(TestCase, self).assertRaises(RefreshWaiting):
            lanes.check_release_backup(production, target, lane, self.production_source, self.proof, NOBODY)
        production.open_guest_backup.assert_not_called()

    def test_production_only_database_moves_check_the_backup_without_a_testing_engine(self) -> None:
        product = self.proof.product
        rollback_proof = RollbackProof(self.proof.registration, product, BUILD, self.proof.invited_at)
        settings = WebsiteInvitation(self.proof.registration, product, BUILD, self.proof.invited_at)
        target = LaneBuild(product=product, lane="production", build=BUILD)
        lane = LaneReading(product, "production", LaneRoute(None, None))

        for proof in (rollback_proof, settings):
            with self.subTest(proof=type(proof).__name__):
                directory = "/srv/fixture-data"
                storage = Mock(filesystem=Mock(return_value=directory))
                guest = Mock(spec=GuestBackup)
                production = Mock(
                    spec=ContainerHost,
                    system_information=Mock(return_value={"ID": "production"}),
                    open_guest_backup=Mock(return_value=guest),
                    lane_storage=Mock(return_value=storage),
                )
                lanes = BedLanes(production, Mock(), self.store)
                with patch.object(lanes, "require_guest_release_backup") as backup:
                    lanes.check_release_backup(production, target, lane, self.production_source, proof, NOBODY)
                production.system_information.assert_not_called()
                guest.bind_data_volume.assert_called_once_with(directory)
                backup.assert_called_once()

    def test_a_bots_production_lane_is_refused_on_another_host_than_its_testing_lane(self) -> None:
        from launchplane.proxy import TraefikProxy

        target = LaneBuild(product=self.proof.product, lane="production", build=BUILD)
        proof = FirstProductionInvitation(self.proof.registration, self.proof.product, BUILD, self.proof.invited_at)
        description = ProductDescription(single_instance=True, health_path="/health")
        accepted = Mock(invitation=proof, description=description, first_production=True, settings_change=False)
        scratch = Mock(spec=ContainerHost)
        connection = Mock(spec=self_move.ProductionStorage)
        connection.open.return_value = nullcontext(Mock(spec=ContainerHost))
        connection.proxy.return_value = TraefikProxy(scratch)
        lanes = BedLanes(scratch, Mock(), self.store)
        with (
            patch.object(self_move.ProductionStorage, "for_product", return_value=connection),
            cast(TestCase, self).assertRaisesRegex(Stopped, "host of its testing lane"),
        ):
            lanes.accepted_move(target, accepted, Witness())

    def test_empty_first_production_needs_no_proxy_but_a_stopped_live_proxy_must_answer(self) -> None:
        proxy = Mock()
        proxy.is_running.return_value = False
        proxy.gate.verdict.return_value.verdict = Verdict.ABANDONED
        production = Lanes(Mock(), proxy)
        reading = Mock()
        reading.proxy.route_of.return_value = LaneRoute(None, None, proxy_runs=False)
        witness = Witness(generation="release")
        with patch.object(production, "read", return_value=reading):
            self.assertEqual(BedLanes.release_verdict(production, "site", witness, first=True), Verdict.NONE)
            proxy.start.assert_not_called()
            self.assertEqual(BedLanes.release_verdict(production, "site", witness), Verdict.ABANDONED)
        proxy.start.assert_called_once()

    def test_a_serving_build_without_secret_fields_keeps_the_lane_bundle_for_the_next_release(self) -> None:
        lane = self.env["launchplane.lane.registration"].create(
            {"product_id": self.product.id, "name": "production", "settings": {"odoo_bundle": "retained"}}
        )
        serving = records(self.env, MoveRequest).search([("generation", "=", self.reading.original)], limit=1)
        serving["accepted_description"] = ODOO_DESCRIPTION
        description = ProductDescription.model_validate(
            ODOO_DESCRIPTION | {"odoo": ODOO_DESCRIPTION["odoo"] | {"production_secrets": ["account"]}}
        )
        kept = self.store.accepted_values(self.env, self.proof, description, serving=serving)
        self.assertEqual(ProductDescription.model_validate(kept["accepted_description"]).odoo_bundle, "retained")

        serving["accepted_description"] = description.model_copy(update={"odoo_bundle": "serving"}).model_dump(mode="json")
        kept = self.store.accepted_values(self.env, self.proof, description, serving=serving)
        self.assertEqual(ProductDescription.model_validate(kept["accepted_description"]).odoo_bundle, "serving")
        self.assertEqual(lane["settings"]["odoo_bundle"], "retained")

    def test_odoo_settings_are_admitted_on_production_and_queued_on_the_release_worker(self) -> None:
        self.product["description"] = ODOO_DESCRIPTION | {"odoo": ODOO_DESCRIPTION["odoo"] | {"production_secrets": ["account"]}}
        with patch.object(Host, "prepared") as prepared:
            prepared.return_value.name = "settings-coordinator"
            prepared.return_value.address = "tcp://settings-coordinator.example:2376"
            coordinator = self.env["launchplane.host"].create({"name": "settings-coordinator"})
            prepared.return_value.name = "settings-production"
            prepared.return_value.address = "tcp://settings-production.example:2376"
            production = self.env["launchplane.host"].create({"name": "settings-production"})
        lane = self.env["launchplane.lane.registration"].create(
            {"product_id": self.product.id, "name": "production", "host_id": production.id}
        )
        worker = RequestStore(self.env.registry, self.store.gate, host_id=coordinator.ids[0])
        review = records(self.env, ReleaseReview).browse(self.number)
        review.write({"decision": "accept", "decided_by_id": self.client.id, "decided_at": review.invited_at})
        serving = worker.keep_accepted(review, self.proof, self.client.ids[0])
        serving.write(
            {
                "stands": Stands.DONE,
                "release_verdict": Verdict.COMMITTED,
                "answer": {"outcome": Outcome.SWITCHED, "build": serving.build, "data_set": "production"},
            }
        )
        director = self._director()
        key = "odoo-settings-split-host"
        digest = key_digest(key)
        if digest is None:
            raise AssertionError("The fixture idempotency key is invalid.")
        with cast(TestCase, self).assertRaises(Refused):
            worker.admit_private_settings(str(self.product.name), serving.ids[0], "next", digest, director.ids[0], key="odoo_bundle")
        target = Host(production.ids[0], str(production["name"]), str(production["address"]), Path("fixture"))
        description = ProductDescription.model_validate(serving["accepted_description"])
        active = self.production_source.model_copy(
            update={"generation": serving.generation, "build": serving.build, "settings_revision": description.settings_revision}
        )
        reading = rollback.ProductionReading(active, True, production.ids[0])
        env = self.env(user=director.ids[0], su=False)
        product = str(self.product.name)
        with (
            TemporaryDirectory() as directory,
            patch.object(Host, "prepared", return_value=target) as prepared,
            patch.object(production_secrets, "odoo_bundle_root", return_value=Path(directory)),
            patch.object(production_secrets, "read_production", return_value=reading),
        ):
            baseline = serving.ids[0]
            saved = production_secrets.save_from_session(
                env, {"product": product, "action": "save", "baseline": baseline, "values": {"account": "invented"}}
            )
            self.assertEqual(saved.status, 200, saved.body)
            path = Path(directory) / product / production_secrets.WAITING
            waiting = production_secrets.Waiting.model_validate_json(path.read_bytes())
            admitted = production_secrets.save_from_session(
                env, {"product": product, "action": "apply", "baseline": baseline, "expected": waiting.version}
            )
            self.assertEqual(admitted.status, 200, admitted.body)
            prepared.assert_called_once_with(target.name, target.id)
            request = records(self.env, MoveRequest).search([("settings_source_id", "=", serving.id)]).ensure_one()
            self.assertEqual(request["settings_source_id"], serving)
            self.assertEqual(request["host_id"], coordinator)
            self.assertEqual(request["lane_id"], lane)
            self.assertEqual(request["lane_id"]["host_id"], production)
            production_store = RequestStore(self.env.registry, self.store.gate, host_id=production.ids[0])
            self.assertIn(request.id, {row.id for row in worker.unfinished()})
            self.assertNotIn(request.id, {row.id for row in production_store.unfinished()})
            accepted = worker.accepted_release(str(request.generation))
            if accepted is None:
                raise AssertionError("The queued settings request did not resolve as a production release.")
            self.assertEqual(accepted.baseline_generation, serving.generation)
            self.assertEqual(accepted.description.odoo_bundle, waiting.version)

            request.write(
                {
                    "stands": Stands.FAILED,
                    "error": "The private check for account did not confirm the production destination.",
                }
            )
            view = production_secrets.save_from_session(env, {"product": product, "action": "view"})
            self.assertEqual(view.status, 200, view.body)
            if not isinstance(view.body, dict):
                raise AssertionError("The settings view did not return a record.")
            self.assertEqual(view.body["failed_key"], "account")
            self.assertTrue(view.body["waiting"])
            self.assertNotIn("invented", str(view.body))

            request.write(
                {
                    "release_verdict": Verdict.COMMITTED,
                    "release_switch_sent": True,
                    "release_rollback_verified": True,
                }
            )
            pending = production_secrets.save_from_session(env, {"product": product, "action": "pending"})
            self.assertEqual(pending.body, {"pending": True})

            request.release_rollback_verified = False
            pending = production_secrets.save_from_session(env, {"product": product, "action": "pending"})
            self.assertEqual(pending.body, {"pending": False})

    def test_production_settings_request_keeps_the_serving_build_and_requires_the_director(self) -> None:
        description = ProductDescription(single_instance=True, health_path="/health")
        self.product["description"] = description.model_dump(mode="json")
        lane = self.env["launchplane.lane.registration"].create({"product_id": self.product.id, "name": "production"})
        original = records(self.env, MoveRequest).search([("generation", "=", self.reading.original)], limit=1)
        review = records(self.env, ReleaseReview).browse(self.number)
        review.write({"build": BASELINE, "backup_id": False, "decision": "accept", "decided_at": review.invited_at})
        review["decided_by_id"] = self.client
        original.write(
            {
                "lane_id": lane.id,
                "accepted_build": BASELINE,
                "accepted_description": description.model_dump(mode="json"),
                "release_review_id": review.id,
                "asked_by_id": self.client.id,
                "invited_at": review.invited_at,
                "release_verdict": Verdict.COMMITTED,
                "answer": {"outcome": Outcome.SWITCHED, "build": BASELINE},
            }
        )
        director = self._director()
        name, number = str(self.product.name), original.ids[0]
        key = key_digest("settings-fixture")
        if key is None:
            raise AssertionError("The fixture idempotency key is invalid.")
        with TestCase.assertRaises(cast(TestCase, self), Refused):
            self.store.admit_bot_settings(name, number, "next", key, self.client.ids[0])
        newer = original.copy({"generation": "newer", "stands": Stands.DONE, "release_verdict": Verdict.COMMITTED})
        asked = self.store.admit_bot_settings(name, number, "next", key, director.ids[0])
        self.assertEqual(self.store.admit_bot_settings(name, number, "next", key, director.ids[0]), asked)
        with TestCase.assertRaises(cast(TestCase, self), Refused):
            self.store.admit_bot_settings(name, number, "different", key, director.ids[0])
        release = self.store.accepted_release(asked.generation)
        if release is None:
            raise AssertionError("The request did not authorize its settings move.")
        self.assertTrue(release.settings_change)
        self.assertEqual(release.invitation.build, BASELINE)
        self.assertEqual(release.baseline_generation, original.generation)
        self.assertEqual(release.description.bot_settings, "next")
        lanes = BedLanes(Mock(), Mock(), self.store)
        active = self.production_source.model_copy(update={"generation": newer.generation, "data_set": None})
        check = Mock()
        with cast(TestCase, self).assertRaises(Stopped):
            lanes.require_release_start(release, active, asked.generation, check)
        check.assert_not_called()
        restored = active.model_copy(update={"generation": original.generation})
        lanes.require_release_start(release, restored, asked.generation, check)
        check.assert_called_once()
        self.assertNotIn("bot_settings", lane["settings"] or {})
        self.assertIsNone(self.store.release_permission(asked.generation))
        failed = records(self.env, MoveRequest).browse(asked.id)
        taken = self.store.take_up(asked.id)
        if taken is None:
            self.fail("The approved settings did not start.")
        failed.release_switch_sent = True
        self.store.leave_open(taken.attempt, "Public check uncertain", needs_operator=True, park_committed=True)
        self.assertFalse(failed.retry_at)
        self.assertIsNone(self.store.take_up(asked.id))
        self._sign_in(director)
        self._retry_as_director(failed)
        failed.record_end(Stands.FAILED, {"release_verdict": Verdict.COMMITTED})
        self.assertEqual(self.store.production_lane_settings(self.env, self.product.ids[0], serving=failed)["bot_settings"], "next")
        repair = self.store.admit_bot_settings(name, asked.id, "corrected", "correct-settings", director.ids[0])
        self.assertEqual(self.store.checked_acceptance(failed), original)
        self.assertIsNone(self.store.release_permission(repair.generation))
        lane["settings"] = {"bot_settings": "next"}
        self.assertEqual(self.store.set_settings(name, "production", {SIZE_SETTING: None}), {"bot_settings": "next"})
        original["lane_id"] = False
        rollback_values = rollback.rollback_values(self.store, self.product, original)
        self.assertEqual(ProductDescription.model_validate(rollback_values["accepted_description"]).bot_settings, "next")

    def test_a_client_without_an_account_is_waited_for_only_once_they_were_told(self) -> None:
        newcomer = self.env["res.partner"].create({"name": "New Client", "email": "new-client@example.test"})
        self.product["client_id"] = newcomer
        row = self._testing_request(BUILD)
        self._finish_testing(row, self.reading)
        review = records(self.env, ReleaseReview).browse(row["answer"]["release_review"]["review"])

        def status() -> tuple[int, object]:
            with patch.object(release_reviews, "observe", return_value=replace(self.reading, testing=str(row.generation))):
                reply = release_reviews.review_status(self.env, row.ids[0], from_request=True)
            body = cast(dict[str, JsonValue], reply.body)
            return reply.status, body.get("error") or body["next_actor"]

        self.assertEqual(status(), (409, release_reviews.NOT_TOLD))
        self.assertFalse(release_start.can_still_answer(review), "It said a Client nobody told is reviewing it.")
        review["emailed_at"] = datetime.now(UTC).replace(tzinfo=None)
        self.assertTrue(release_start.can_still_answer(review))
        self.assertEqual(status(), (200, "New Client"))
        review["emailed_at"] = False
        self.client["partner_id"] = newcomer
        self.assertEqual(status(), (409, release_reviews.NOT_TOLD))
        self._sign_in(self.client)
        self.env.flush_all()
        for ago, told in (("-1 minute", (409, release_reviews.NOT_TOLD)), ("1 minute", (200, "New Client"))):
            asked = "UPDATE launchplane_release_review SET create_date = %s::timestamp - %s::interval WHERE id = %s"
            self.env.cr.execute(asked, (self.client["login_date"], ago, review.id))  # pyright: ignore[reportUnknownMemberType]
            self.env.invalidate_all()
            self.assertEqual(status(), told, f"Asked {ago} before the Client signed in.")

    def test_reassigning_the_client_while_testing_requires_a_new_release_request(self) -> None:
        row = self._testing_request(BUILD)
        self.product["client_id"] = self.other["partner_id"]
        self._finish_testing(row, AssertionError("A reassigned release must not open a review."))
        self.assertIn("Ask again", row["answer"]["release_review"]["waiting"])
        self.assertEqual(records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)]).ids, [self.number])

    def test_the_new_client_cannot_read_old_release_history_exports_status_or_chatter(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).unlink()
        row = self._testing_request(BUILD)
        self._finish_testing(row, self.reading)
        review = records(self.env, ReleaseReview).browse(row["answer"]["release_review"]["review"])
        review._save_decision(self.client.ids[0], "reject", "Private rejection note")  # pyright: ignore[reportPrivateUsage]
        message = review["notice_id"]
        self.assertTrue(message.with_user(self.client).has_access("read"))
        old = self.env(user=self.client.ids[0], su=False)
        records(self.env, MoveRequest).create(
            {
                "product": self.product.name,
                "product_id": self.product.id,
                "lane": "production",
                "work": Work.MOVE,
                "release_review_id": review.id,
                "release_client_id": self.client["partner_id"].id,
                "stands": "working",
                "waiting_for": "Lane worker",
                "error": "Unverified legacy diagnostic",
            }
        )
        with patch.object(requests, "executor_running", return_value=True):
            status = release_reviews.review_status(old, row.ids[0], from_request=True)
        self.assertEqual(status.status, 200)
        self.assertNotIn("Unverified legacy diagnostic", str(status.body))
        self.product["client_id"] = self.other["partner_id"]
        self.other.write({"group_ids": [fields.Command.link(self.env.ref("base.group_allow_export").ids[0])]})
        ordinary = self._testing_request(BUILD, requested=False)
        visible = records(self.env(user=self.other.ids[0], su=False), MoveRequest).search([("id", "in", (row | ordinary).ids)])
        self.assertEqual(visible.ids, ordinary.ids)
        self.assertNotIn("New invoice layout", str(visible.export_data(["release_changes", "answer"])))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        with cast(TestCase, self).assertRaises(AccessError):
            row.with_user(self.other).read(["release_changes", "answer"])
        with cast(TestCase, self).assertRaises(AccessError):
            row.with_user(self.other).export_data(["release_changes", "answer"])  # pyright: ignore[reportUnknownMemberType]
        self.assertFalse(message.with_user(self.other).has_access("read"))
        self.assertEqual(release_reviews.review_status(visible.env, row.ids[0], from_request=True).status, 404)
        self._sign_in(self.other)
        headers = {"Authorization": f"Bearer {reader_key(self.env, self.other.ids[0])}"}
        listing = self.url_open("/requests", headers=headers)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(listing.status_code, 200)
        self.assertNotIn("Private rejection note", listing.text)
        self.assertEqual(self.url_open(f"/requests/{row.id}", headers=headers).status_code, 404)  # pyright: ignore[reportUnknownMemberType]

    def test_a_new_client_can_accept_a_build_rejected_by_the_previous_client(self) -> None:
        previous = records(self.env, ReleaseReview).browse(self.number)
        previous._save_decision(self.client.ids[0], "reject", "Keep the previous layout")  # pyright: ignore[reportPrivateUsage]
        self.product["client_id"] = self.other["partner_id"]
        row = self._testing_request(BUILD)
        self._finish_testing(row, self.reading)
        review = records(self.env, ReleaseReview).browse(row["answer"]["release_review"]["review"])
        self.assertEqual(review["client_id"], self.other["partner_id"])
        self.assertIsNone(review._refusal(accepting=True))  # pyright: ignore[reportPrivateUsage]

    def _upgrade_release_clients(self) -> None:
        self.env.flush_all()
        migration = Path(__file__).resolve().parents[1] / "upgrades/20.0.1.19.0/post-release-client.py"
        run_path(str(migration))["migrate"](self.env.cr, "")
        self.env.invalidate_all()

    def test_upgrade_keeps_a_waiting_release_intent_able_to_open_its_review(self) -> None:
        row = self._testing_request(BUILD)
        row.write({"release_asked_by_id": self.client.id, "release_client_id": False})
        self._upgrade_release_clients()
        self.assertEqual(row["release_client_id"], self.client["partner_id"])
        self._finish_testing(row, self.reading)
        self.assertTrue(row["answer"]["release_review"]["review"])

    def test_upgrade_drops_a_waiting_release_for_the_previous_client(self) -> None:
        row = self._testing_request(BUILD)
        row.write({"release_asked_by_id": self.client.id, "release_client_id": False})
        self.product["client_id"] = self.other["partner_id"]

        self._upgrade_release_clients()

        self.assertFalse(row["release_client_id"])
        result = row["answer"]["release_review"]
        self.assertIn("original Client", result["waiting"])
        self.assertIn("Ask again", result["waiting"])
        self.assertEqual(result["next_actor"], "Release requester")
        with cast(TestCase, self).assertRaises(AccessError):
            row.with_user(self.other).read(["release_changes", "answer"])
        self._finish_testing(row, AssertionError("A reassigned release must not open a review."))
        self.assertEqual(row["answer"]["release_review"]["next_actor"], "Release requester")
        self.assertEqual(records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)]).ids, [self.number])

    def test_upgrade_keeps_a_completed_release_intent_until_its_refresh_finishes(self) -> None:
        row = self._testing_request(BUILD)
        row["release_asked_by_id"] = self.client.id
        self._finish_testing(row, Stopped("The earlier version queued a refresh here."))
        refresh = self._testing_request(BUILD, refresh=True)
        row["release_client_id"] = False
        row["answer"] = {"release_review": {"refresh": refresh.id}}

        self._upgrade_release_clients()

        self._finish_testing(refresh, self.reading)
        row.invalidate_recordset()
        review = records(self.env, ReleaseReview).browse(row["answer"]["release_review"]["review"])
        self.assertEqual(review["client_id"], self.client["partner_id"])
        self.assertEqual(review["testing_id"], refresh)
        self.assertEqual(review["notice_id"]["partner_ids"], self.client["partner_id"])

    def test_a_cancel_that_wins_before_completion_does_not_queue_the_invitation_refresh(self) -> None:
        row = self._testing_request(BUILD)
        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The testing request was not taken up.")

        def cancelled(*_args: object, **_kwargs: object) -> ReleaseReading:
            row.write({"cancel_asked_at": datetime.now(UTC).replace(tzinfo=None)})
            raise InvitationCheck(Asked(product=str(self.product.name), lane="testing", work=Work.CHECK, build=BUILD))

        with patch.object(release_reviews, "observe", side_effect=cancelled):
            self.assertFalse(self.store.end(taken.attempt, Stands.DONE, {"build": BUILD}, None, decided=Verdict.NONE))
        self.assertFalse(
            records(self.env, MoveRequest).search(
                [("product_id", "=", self.product.id), ("work", "=", Work.CHECK), ("stands", "=", Stands.WAITING)]
            )
        )

    def test_an_agent_opens_the_exact_release_under_their_name(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).unlink()
        with self._routine_publisher() as (agent, headers):
            link = "https://example.test/issues/32#comment-1"
            set_testing_hold(self.env, self.product, True)
            held = self._run_move(headers, release_changes="New layout", release_source=link)
            self.assertEqual(held.status_code, 409, held.text)
            set_testing_hold(self.env, self.product, False)
            admitted = self._run_move(headers, release_changes="New layout", release_source=link)
        self.assertEqual(admitted.status_code, 202, admitted.text)
        row = records(self.env, MoveRequest).browse(admitted.json()["id"])
        self._finish_testing(row, self.reading)
        review = records(self.env, ReleaseReview).browse(row["answer"]["release_review"]["review"])
        self.assertEqual(review["asked_by_id"], agent)
        director = self._director()
        self._sign_in(director)
        director_view = self.url_open(  # pyright: ignore[reportUnknownMemberType]
            "/web/dataset/call_kw",
            json={
                "jsonrpc": "2.0",
                "method": "call",
                "params": {
                    "model": "launchplane.request",
                    "method": "web_read",
                    "args": [row.ids, {"asked_by_id": {"fields": {"display_name": {}}}}],
                    "kwargs": {},
                },
            },
        )
        self.assertEqual(director_view.json()["result"][0]["asked_by_id"]["display_name"], agent["name"])
        client_row = row.with_user(self.client)
        self.assertTrue(client_row.has_access("read"))
        client_request = requests.as_request(client_row)
        self.assertNotIn(agent["name"], client_request.model_dump_json())
        self.assertIsNone(client_request.asked_by_id)
        self.assertNotIn("asked_by_id", client_row.fields_get(["asked_by_id"]))
        self.assertEqual(review.build, BUILD)
        self.assertEqual(review.source_link, link)
        self.assertFalse(review.decision)

    @contextmanager
    def _routine_publisher(self) -> Generator[tuple[models.BaseModel, dict[str, str]]]:
        self.product["description"] = {
            "publisher": {"repository": "owner/site", "workflow": ".github/workflows/build.yml", "image": "ghcr.io/owner/site"},
            "database": {"image": "postgres:18"},
        }
        # noinspection PyUnnecessaryCast
        agent = cast(models.BaseModel, new_test_user(self.env, login="routine-agent", groups="launchplane.group_agent"))  # pyright: ignore[reportUnknownArgumentType]
        agent.write({"name": "Routine seat", "launchplane_seat_product_ids": [fields.Command.link(self.product.ids[0])]})
        with (
            patch.object(moves, "lane_host", return_value=Mock(id=None, is_default=True)),
            patch.object(moves, "read_admission_gate", return_value=Gate(process_secrets)),
            patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(BUILD, COMMIT)),
        ):
            yield agent, {"Authorization": f"Bearer {reader_key(self.env, agent.ids[0])}"}

    def _run_move(self, headers: dict[str, str], lane: str = "testing", **body: object) -> Response:
        return self.url_open(  # pyright: ignore[reportUnknownMemberType]
            f"/lanes/{self.product.name}/{lane}/move", json={"run": 123} | body, headers=headers
        )

    def test_routine_agent_admits_and_replays_runs_without_release_intent(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        with self._routine_publisher() as (agent, headers):
            for lane in ("testing", "preview-7"):
                named = headers | {"Idempotency-Key": f"routine-{lane}"}
                admitted = self._run_move(named, lane)
                self.assertEqual(admitted.status_code, 202, admitted.text)
                row = records(self.env, MoveRequest).browse(admitted.json()["id"])
                self.assertEqual(row["asked_by_id"], agent)
                self.assertEqual(row.build, BUILD)
                self.assertFalse(row.release_changes or row["release_review_id"])
                self.assertFalse(cancellation_permission(self.env(user=agent.ids[0], su=False), row))
                # noinspection PyUnnecessaryCast
                stranger = cast(models.BaseModel, new_test_user(self.env, login=f"other-{lane}", groups="launchplane.group_agent"))  # pyright: ignore[reportUnknownArgumentType]
                self.assertTrue(cancellation_permission(self.env(user=stranger.ids[0], su=False), row))
                with patch.object(git_host, "published_build", side_effect=AssertionError("Replay verified again")):
                    replay = self._run_move(named, lane)
                self.assertEqual(replay.headers["Location"], admitted.headers["Location"])
            for lane in ("production", "other-lane"):
                self.assertEqual(self._run_move(headers, lane).status_code, 403)
            self.assertEqual(
                self._run_move(headers, release_changes="New layout", release_asked_by_id=self.client.id).status_code, 422
            )
            self.assertEqual(records(self.env, ReleaseReview).search_count([("product_id", "=", self.product.id)]), 1)

    def test_agent_preview_number_is_passed_to_the_publisher_and_refusal_writes_nothing(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        with self._routine_publisher() as (_, headers):
            with patch.object(git_host, "published_build", side_effect=git_host.NotABuild("No matching pull request")) as verify:
                refused = self._run_move(headers, "preview-37")
            self.assertEqual(refused.status_code, 422)
            self.assertEqual(verify.call_args.kwargs, {"preview": 37})
            self.assertFalse(
                records(self.env, MoveRequest).search([("product_id", "=", self.product.id), ("lane", "=", "preview-37")])
            )

    def test_an_explicit_preview_move_wakes_idle_preview_and_can_retry_the_same_key(self) -> None:
        from .. import preview_idle

        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        lane = "preview-7"
        row = self.env["launchplane.lane.registration"].create({"product_id": self.product.id, "name": lane})
        preview_moves = records(self.env, MoveRequest)
        preview_moves.create(
            {
                "product": self.product.name,
                "product_id": self.product.id,
                "lane": lane,
                "lane_id": row.id,
                "work": Work.BEGIN_MAINTENANCE,
                "stands": Stands.DONE,
                "preview_idle_before": datetime.now(UTC).replace(tzinfo=None),
            }
        )
        target = Host(None, "fixture", "tcp://fixture.example:2376", Path("/fixture"))
        with self._routine_publisher() as (_, auth), patch.object(preview_idle, "lane_host", return_value=target):
            headers = auth | {"Idempotency-Key": "wake-then-move"}
            waking = self._run_move(headers, lane)
            self.assertEqual(waking.status_code, 409, waking.text)
            self.assertEqual(waking.json()["next_actor"], "Preview worker")
            retry = self._run_move(headers, lane)
            self.assertEqual(retry.status_code, 409, retry.text)
            [wake] = preview_moves.search([("lane_id", "=", row.id), ("work", "=", Work.END_MAINTENANCE)])
            wake.stands = Stands.DONE
            admitted = self._run_move(headers, lane)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            self.assertEqual(preview_moves.browse(admitted.json()["id"]).build, BUILD)

    def test_routine_agent_cannot_replace_release_work(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        with self._routine_publisher() as (agent, headers):
            for lane, values in (
                ("testing", {"release_changes": "Release changes"}),
                ("testing", {"release_asked_by_id": self.client.id}),
                ("testing", {"release_review_id": self.number}),
                ("testing", {"accepted_backup_id": self.backup.id}),
                ("production", {"release_backup_reopened": True}),
            ):
                row = records(self.env, MoveRequest).create(
                    {
                        "product": self.product.name,
                        "product_id": self.product.id,
                        "lane": lane,
                        "work": Work.MOVE,
                        "build": BASELINE,
                        "run": "456",
                        "asked_by_id": agent.id,
                    }
                    | values
                )
                refused = self._run_move(headers)
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertIn("release requester", refused.json()["error"].lower())
                self.assertEqual(row.stands, Stands.WAITING)
                self.assertFalse(row["replaced_by_id"])
                self.assertTrue(cancellation_permission(self.env(user=agent.ids[0], su=False), row))
                row.stands = Stands.CANCELLED
                row.flush_recordset(["stands"])

    def test_a_release_never_replaces_work_waiting_for_testing(self) -> None:
        self.product.with_user(self._director()).write({"production_use": PRELAUNCH})
        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        with self._routine_publisher() as (_, headers):
            pending = self._testing_request(BASELINE)
            refused = self._run_move(headers, release_changes="Check the revised layout")
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(pending.stands, Stands.WAITING)
            pending.record_end(Stands.DONE)
            pending.flush_recordset()
            response = self._run_move(headers, release_changes="Check the revised layout")
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(response.json()["lane"], "production")
            self.assertEqual(self._run_move(headers, run=456, release_changes="Working").status_code, 409)

    def test_a_release_never_replaces_work_waiting_for_production(self) -> None:
        self.product.write({"client_id": self._director()["partner_id"].id})
        asked = Asked(product=str(self.product.name), lane="testing", work=Work.MOVE, build=BUILD, release_changes="Next build")
        for stands in (Stands.WAITING, Stands.WORKING):
            pending = self._testing_request(BASELINE, requested=False)
            pending.write({"lane": "production", "stands": stands})
            with cast(TestCase, self).assertRaisesRegex(Refused, str(pending.id)):
                self.store.admit(asked, self.env.uid, f"busy-{stands}")
            self.assertEqual(pending.stands, stands)
            pending.record_end(Stands.DONE)
            pending.flush_recordset()

    def test_a_repeated_release_request_finds_the_one_already_opened(self) -> None:
        self.product.write({"client_id": self._director()["partner_id"].id})
        with self._routine_publisher() as (agent, headers):
            headers["Idempotency-Key"] = "one-release"
            first = self._run_move(headers, release_changes="New layout")
            self.assertEqual(first.status_code, 202, first.text)
            row = records(self.env, MoveRequest).browse(first.json()["id"])
            self._open_release(row, self.reading)
            again = self._run_move(headers, release_changes="New layout")
        self.assertEqual(again.json()["id"], row.id, again.text)
        self.assertEqual(row["release_review_id"]["asked_by_id"], agent)

    def test_an_agent_release_does_not_replace_another_waiting_release(self) -> None:
        with self._routine_publisher() as (_, headers):
            pending = self._testing_request(BASELINE)
            refused = self._run_move(headers, release_changes="New layout")
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("release requester", refused.json()["error"].lower())
            self.assertEqual(pending.stands, Stands.WAITING)
            self.assertFalse(pending["replaced_by_id"])

    def test_routine_agent_respects_current_review_and_staff_hold_without_restricting_admin(self) -> None:
        with self._routine_publisher() as (_, headers):
            admin = {"Authorization": f"Bearer {reader_key(self.env, self.env.ref('base.user_admin').ids[0])}"}
            refused = self._run_move(headers)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("Client", refused.json()["error"])
            self.assertEqual(self._run_move(admin).status_code, 202)
            records(self.env, ReleaseReview).browse(self.number).decision = "reject"
            set_testing_hold(self.env, self.product, True)
            refused = self._run_move(headers)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("tester", refused.json()["error"].lower())
            self.assertEqual(self._run_move(admin, run=124).status_code, 202)
            set_testing_hold(self.env, self.product, False)
            self.assertEqual(self._run_move(headers, run=125).status_code, 202)

    def test_a_releases_check_leaves_a_seats_refresh_in_line_and_the_seats_to_cancel(self) -> None:
        model = records(self.env, MoveRequest)
        review = records(self.env, ReleaseReview).browse(self.number)
        route = f"/lanes/{self.product.name}/testing/refresh"
        with self._routine_publisher() as (seat, headers):
            open_review = self.url_open(route, headers=headers, json={}, method="POST")  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(open_review.status_code, 409, open_review.text)
            self.assertIn("Client", open_review.json()["error"])
            review.decision = "reject"
            admitted = self.url_open(route, headers=headers, json={}, method="POST")  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(admitted.status_code, 202, admitted.text)
            refresh = model.browse(admitted.json()["id"])
            release = model.create(
                {
                    "product": self.product.name,
                    "product_id": self.product.id,
                    "lane": "production",
                    "work": Work.MOVE,
                    "build": BUILD,
                    "release_review_id": review.id,
                }
            )
            self.assertIsNone(self.store.take_up(refresh.ids[0]))
            refresh.invalidate_recordset()
            self.assertEqual(refresh.stands, Stands.WAITING)
            self.assertIn("Release work", refresh.error or "")

            required = self.store.invitation_check(
                self.env, Asked(product=str(self.product.name), lane="testing", work=Work.CHECK, build=BUILD), self.product.ids[0]
            )
            check = model.browse(cast(int, required["check"]))
            self.assertEqual((check.work, check.stands), (Work.CHECK, Stands.WAITING))
            self.assertEqual((refresh.stands, refresh["asked_by_id"]), (Stands.WAITING, seat))
            self.assertFalse(moves.cancellation_permission(self.env(user=seat.ids[0], su=False), refresh))
            self.store.cancel(refresh.ids[0], seat.ids[0])
            refresh.invalidate_recordset()
            self.assertEqual((refresh.stands, check.stands), (Stands.CANCELLED, Stands.WAITING))
            self.store.cancel(check.ids[0], self.env.uid)
            self.assertEqual(release_reviews.check_wait(refresh, required)["next_actor"], "Release requester")
            self.assertEqual(release.stands, Stands.WAITING)

    def test_a_release_waits_for_a_seat_refresh_and_never_replaces_it(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        route = f"/lanes/{self.product.name}/testing/refresh"
        with self._routine_publisher() as (_, headers):
            refresh = self.url_open(route, headers=headers, json={}, method="POST")  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(refresh.status_code, 202, refresh.text)
            waiting = records(self.env, MoveRequest).browse(refresh.json()["id"])
            refused = self._run_move(headers, release_changes="Fixture release")
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(waiting.stands, Stands.WAITING)
            waiting.record_end(Stands.DONE)
            waiting.flush_recordset()
            release = self._run_move(headers, release_changes="Fixture release")
            self.assertEqual(release.status_code, 202, release.text)

    def test_an_expired_review_allows_a_new_testing_request_even_when_releases_are_paused(self) -> None:
        self.product.releases_held = True
        with self._routine_publisher() as (_, headers), patch.object(requests, "executor_running", return_value=True):
            self.assertEqual(self._run_move(headers).status_code, 409)
            self._age_review(records(self.env, ReleaseReview).browse(self.number))
            admitted = self._run_move(headers, release_changes="Newer layout")
            self.assertEqual(admitted.status_code, 202, admitted.text)
            self.assertIsNotNone(self.store.take_up(admitted.json()["id"]))

        self.assertFalse(records(self.env, ReleaseReview).browse(self.number).decision)

    def test_an_unanswered_website_review_cannot_freeze_testing_after_an_admin_moves_it(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        review["backup_id"] = False
        with self._routine_publisher() as (_, headers):
            self.product["description"] = {"publisher": self.product["description"]["publisher"]}
            failed = self._testing_request(BASELINE, requested=False)
            self._finish_testing(failed, self.reading, done=False)
            self.assertEqual(self._run_move(headers, release_changes="Newer layout").status_code, 409)
            moved = self._testing_request(BASELINE, requested=False)
            self._finish_testing(moved, self.reading)
            admitted = self._run_move(headers, release_changes="Newer layout")
        self.assertEqual(admitted.status_code, 202, admitted.text)
        self.assertIsNotNone(self.store.take_up(admitted.json()["id"]))
        self.assertFalse(review.decision)

    def _set_review_sent(self, review: ReleaseReview, sent: datetime) -> None:
        review.flush_recordset(["create_date"])
        query = SQL("UPDATE launchplane_release_review SET create_date = %s WHERE id = %s", sent.replace(tzinfo=None), review.id)
        self.env.cr.execute(query)  # pyright: ignore[reportUnknownMemberType]
        review.invalidate_recordset(["create_date"])

    def _age_review(self, review: ReleaseReview) -> None:
        sent = datetime.now(UTC) - release_reviews.REVIEW_WINDOW - timedelta(seconds=1)
        self._set_review_sent(review, sent)
        review["invited_at"] = sent.replace(tzinfo=None)

    def test_an_unanswered_website_review_expires_and_releases_testing(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        review["backup_id"] = False
        with self._routine_publisher() as (_, headers), patch.object(requests, "executor_running", return_value=True):
            self.product["description"] = {"publisher": self.product["description"]["publisher"]}
            self.assertEqual(self._run_move(headers, release_changes="Newer layout").status_code, 409)
            self.product.releases_held = True
            self._age_review(review)
            admitted = self._run_move(headers, release_changes="Newer layout")
            self.assertEqual(admitted.status_code, 202, admitted.text)
            self.assertIsNotNone(self.store.take_up(admitted.json()["id"]))
            self.product.releases_held = False
            proof = WebsiteInvitation(self.proof.registration, self.proof.product, BUILD, self.proof.invited_at)
            self._sign_in(self.client)
            with (
                patch.object(release_reviews, "call_operation", self._socket),
                patch.object(release_reviews, "observe", return_value=replace(self.reading, proof=proof)) as observe,
            ):
                record = self._record()
                self.assertEqual(record["state"], "Expired")
                self.assertIn(release_reviews.REVIEW_EXPIRED, record["details"])
                answer = self._post("accept")
                self.assertEqual(answer.status_code, 409, answer.text)
                self.assertEqual(answer.json()["next_actor"], "Release requester")
                observe.assert_not_called()
        self.assertFalse(review.decision)

    def test_requesting_the_same_build_renews_an_expired_website_review(self) -> None:
        self.product["description"] = {}
        proof = WebsiteInvitation(self.proof.registration, self.proof.product, BUILD, self.proof.invited_at)
        reading = replace(self.reading, proof=proof)
        review = release_reviews.publish_review(self.env, self.product, reading, "New website layout")
        self.assertEqual(release_reviews.publish_review(self.env, self.product, reading, "New website layout"), review)

        self._age_review(review)
        reopened = release_reviews.publish_review(self.env, self.product, reading, "New website layout")
        self.assertNotEqual(reopened, review)
        self.assertEqual(reopened["testing_id"], review["testing_id"])

    def test_a_website_they_rejected_days_ago_goes_live_with_one_press(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        review["backup_id"] = False
        self.product["description"] = {}
        proof = WebsiteInvitation(self.proof.registration, self.proof.product, BUILD, datetime.now(UTC))
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=replace(self.reading, proof=proof)),
        ):
            self.assertEqual(self._post("reject", reason="Keep the current layout.").status_code, 200)
            self._age_review(review)
            self.assertNotIn("error", self._send(self._window("accept")))
        accepted: ReleaseReview = review["reopened_review_id"]
        self.assertEqual((review.decision, accepted.decision, accepted.build), ("reject", "accept", BUILD))
        self.assertTrue(accepted._request())  # pyright: ignore[reportPrivateUsage]

    def test_a_refresh_of_testing_keeps_the_question_and_the_way_back(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        review["testing_settings"] = self.store.description(self.product).settings_revision_for("testing")
        refresh = self._testing_request(BUILD, requested=False, refresh=True)
        refresh.write(
            {
                "build": False,
                "answer": {"build": BUILD},
                "stands": Stands.DONE,
                "release_verdict": Verdict.COMMITTED,
                "ended_at": datetime.now(UTC).replace(tzinfo=None),
            }
        )
        self.assertFalse(was_review_testing_replaced(review))
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            self.assertEqual(self._post("reject", reason="Keep the current layout.").status_code, 200)
        self.assertTrue(self._record()["can_agree"])
        refresh["answer"] = {"build": BASELINE}
        self.assertFalse(self._record()["can_agree"])

    def test_a_rejected_version_testing_has_left_says_it_cannot_go_live(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            self.assertEqual(self._post("reject", reason="Keep the current layout.").status_code, 200)
            newer = self._testing_request(BASELINE, requested=False)
            newer.write(
                {"stands": Stands.DONE, "release_verdict": Verdict.COMMITTED, "ended_at": datetime.now(UTC).replace(tzinfo=None)}
            )
            record = self._record()
            self.assertFalse(record["can_agree"])
            self.assertIn(release_reviews.CANNOT_GO_LIVE, record["details"])
            self.assertEqual(self._post(release_reviews.AFTER_ALL).json()["error"], release_reviews.CANNOT_GO_LIVE)
        self.assertFalse(review["reopened_review_id"])

    def test_an_acceptance_that_fails_or_comes_late_never_removes_a_rejection(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", side_effect=ContainerHostError("Host unavailable")) as observe,
        ):
            self.assertEqual(self._post("reject", reason="Not this week.").status_code, 200)
            self.assertEqual(self._post(release_reviews.AFTER_ALL).status_code, 503)
            self.assertFalse(review["reopened_review_id"])
            observe.side_effect = None
            observe.return_value = self.reading
            accepted = self._post(release_reviews.AFTER_ALL)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            newer = accepted.json()["review"]
            self.assertEqual(self._post("reject", number=newer, reason="Not at all.").status_code, 200)
            self.assertEqual(self._post(release_reviews.AFTER_ALL).status_code, 409, "The first page must not undo the newer no.")
            self.assertEqual(self._post("accept", number=newer).status_code, 409, "Nor may a yes that was already on its way.")
        self.assertEqual(records(self.env, ReleaseReview).browse(newer).decision, "reject")

    def test_the_same_version_on_testing_again_keeps_the_question_unless_its_settings_changed(self) -> None:
        self.product["description"] = {}
        proof = WebsiteInvitation(self.proof.registration, self.proof.product, BUILD, self.proof.invited_at)
        settings = self.store.description(self.product).settings_revision_for("testing")
        reading = replace(self.reading, proof=proof, testing_settings=settings)
        review = release_reviews.publish_review(self.env, self.product, reading, "New website layout")
        again = self._testing_request(BUILD, requested=False)
        again.write(
            {"stands": Stands.DONE, "release_verdict": Verdict.COMMITTED, "ended_at": datetime.now(UTC).replace(tzinfo=None)}
        )
        redeployed = replace(reading, testing=str(again.generation))
        self.assertEqual(release_reviews.publish_review(self.env, self.product, redeployed, "New website layout"), review)
        self.assertEqual(release_reviews.match_review(review, redeployed).build, BUILD)
        self.assertFalse(was_review_testing_replaced(review))

        self.product["description"] = {"health_path": "/other"}
        changed = replace(redeployed, testing_settings=self.store.description(self.product).settings_revision_for("testing"))
        with cast(TestCase, self).assertRaises(ReviewNotReady):
            release_reviews.match_review(review, changed)
        self.assertTrue(was_review_testing_replaced(review))
        self.assertNotEqual(release_reviews.publish_review(self.env, self.product, changed, "New website layout"), review)

    def test_a_rejected_version_with_new_settings_is_asked_about_again(self) -> None:
        intent = self._testing_request(BUILD)
        self._finish_testing(intent, self.reading)
        review = records(self.env, ReleaseReview).browse(intent["saved_answer"]["release_review"]["review"])
        again = self._testing_request(BUILD)
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            self.assertEqual(self._post("reject", number=review.ids[0], reason="Keep the current layout.").status_code, 200)
            self._finish_testing(again, self.reading)
            changed = replace(self.reading, testing=str(again.generation), testing_settings="changed since")
            with patch.object(release_reviews, "observe", return_value=changed):
                answer = self._post(release_reviews.AFTER_ALL, number=review.ids[0])
                self.assertEqual(answer.json()["error"], release_reviews.ASKED_AGAIN)
                release_reviews.retry_due_opening(self.store)
        asked = records(self.env, ReleaseReview).browse(again["saved_answer"]["release_review"]["review"])
        self.assertEqual((asked.decision, asked.testing_settings), (False, "changed since"))

    def test_a_planned_release_can_be_stopped_while_the_server_is_away(self) -> None:
        self._sign_in(self.client)
        review = records(self.env, ReleaseReview).browse(self.number)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "decision_reason_store", side_effect=ContainerHostError("Host unavailable")),
        ):
            row = self._accept_scheduled_release()
            told = self._send(self._window("reject"), "The totals are wrong")["error"]["data"]
            self.assertIn("RedirectWarning", told["name"])
            self.assertEqual(told["arguments"][0], client_questions.RELEASE_STOPPED)
            # The test shares one transaction with the page, so the page's message also undid the answer.
            answer = self._post("reject", reason="The totals are wrong")
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual((row.stands, row["cancel_asked_by_id"]), (Stands.CANCELLED, self.client))
        self.assertIsNone(self.store.take_up(row.ids[0]))
        self.assertEqual((review.decision, review.reason), ("reject", release_reviews.REASON_NOT_SAVED))
        self.assertEqual(self._kept_acceptance(review).decision, "accept")
        record = self._record()
        self.assertEqual((record["state"], record["can_agree"]), ("Rejected", True))

    def test_queued_agent_moves_wait_for_a_later_staff_hold_before_starting(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        with self._routine_publisher() as (_, headers), patch.object(requests, "executor_running", return_value=True):
            for lane in ("testing", "preview-7"):
                admitted = self._run_move(headers, lane)
                self.assertEqual(admitted.status_code, 202, admitted.text)
                number = admitted.json()["id"]
                row = records(self.env, MoveRequest).browse(number)
                set_testing_hold(self.env, self.product, True)
                if lane != "testing":
                    self.assertIsNotNone(self.store.take_up(number))
                    set_testing_hold(self.env, self.product, False)
                    continue
                self.assertIsNone(self.store.take_up(number))
                waiting = self.store.read(number)
                if waiting is None:
                    raise AssertionError("The queued move disappeared.")
                self.assertEqual(waiting.stands, Stands.WAITING)
                self.assertEqual(waiting.next_actor, "Tester")
                self.assertIn("hold", waiting.wait_reason or "")
                self.assertFalse(waiting.attempts)
                row.invalidate_recordset()
                self.assertTrue(row.retry_at)
                row.retry_at = False
                self.assertIsNone(self.store.take_up(number))
                set_testing_hold(self.env, self.product, False)
                row.invalidate_recordset()
                row.retry_at = False
                taken = self.store.take_up(number)
                self.assertIsNotNone(taken)
                resumed = self.store.read(number)
                if resumed is None:
                    raise AssertionError("The resumed move disappeared.")
                self.assertEqual(resumed.stands, Stands.WORKING)
                self.assertEqual(len(resumed.attempts), 1)
                self.assertFalse(resumed.error)
                self.assertNotEqual(resumed.next_actor, "Tester")

    def test_isolated_agent_preview_starts_during_testing_holds_and_production_work(self) -> None:
        with self._routine_publisher() as (_, headers):
            admitted = self._run_move(headers, "preview-7")
            self.assertEqual(admitted.status_code, 202, admitted.text)
            set_testing_hold(self.env, self.product, True)
            records(self.env, MoveRequest).create(
                {
                    "product": self.product.name,
                    "product_id": self.product.id,
                    "lane": "production",
                    "work": Work.MOVE,
                    "build": BASELINE,
                    "stands": Stands.WORKING,
                    "release_backup_reopened": True,
                }
            )
            self.assertIsNotNone(self.store.take_up(admitted.json()["id"]))
            another = self._run_move(headers, "preview-8")
            self.assertEqual(another.status_code, 202, another.text)
            self.assertIsNotNone(self.store.take_up(another.json()["id"]))

    def test_an_agent_cannot_open_a_preview_for_a_bot(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        with self._routine_publisher() as (_, headers), patch.object(requests, "executor_running", return_value=True):
            self.product["description"] = {
                "publisher": self.product["description"]["publisher"],
                "single_instance": True,
                "health_path": "/health",
            }
            refused = self._run_move(headers, "preview-7")
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("testing lane and a production lane only", refused.json()["error"])

    def test_a_finished_move_retrying_its_invitation_does_not_block_a_new_deploy(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        intent = self._testing_request(BASELINE)
        intent.write({"stands": Stands.DONE, "retry_at": datetime.now(UTC).replace(tzinfo=None)})
        with self._routine_publisher() as (_, headers):
            admitted = self._run_move(headers)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            self.assertIsNotNone(self.store.take_up(admitted.json()["id"]))

    def test_a_routine_move_waiting_for_the_client_leaves_accept_available(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        review.decision = "reject"
        asked = Asked(product=str(self.product.name), lane="testing", work=Work.MOVE, build=BASELINE)
        queued = records(self.env, MoveRequest).browse(self.store.admit(asked, self.env.uid, "newer", agent=True).id)
        review.write({"decision": False, "emailed_at": datetime.now(UTC).replace(tzinfo=None)})
        self.assertIsNone(self.store.take_up(queued.ids[0]))
        self.assertEqual(queued.waiting_for, "Client")
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            self.assertTrue(self._record()["can_agree"])
            self.assertEqual(self._post("accept").status_code, 202)
        self.assertEqual(queued.stands, Stands.WAITING)
        queued.retry_at = False
        self.assertIsNone(self.store.take_up(queued.ids[0]))
        self.assertFalse(queued["attempt_ids"])

    def test_started_or_release_bound_testing_work_still_blocks_acceptance(self) -> None:
        self._sign_in(self.client)
        queued = self._testing_request(BASELINE)
        queued.agent_move = True
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            self.assertEqual(self._post("accept").status_code, 409)
            queued.stands = Stands.CANCELLED
            queued.flush_recordset(["stands"])
            active = self._testing_request(BASELINE, requested=False)
            active.write({"agent_move": True, "stands": Stands.WORKING})
            self.assertEqual(self._post("accept").status_code, 409)
        self.assertFalse(records(self.env, ReleaseReview).browse(self.number).decision)

    def test_routine_pickup_waits_for_an_open_client_review(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        review.decision = "reject"
        with self._routine_publisher() as (_, headers), patch.object(requests, "executor_running", return_value=True):
            admitted = self._run_move(headers)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            routine = records(self.env, MoveRequest).browse(admitted.json()["id"])
            review.write({"decision": False, "emailed_at": datetime.now(UTC).replace(tzinfo=None)})
            self.assertIsNone(self.store.take_up(routine.ids[0]))
            self.assertEqual(routine.stands, Stands.WAITING)
            self.assertEqual(routine.waiting_for, "Client")
            self.assertFalse(routine["attempt_ids"])

            refresh = self._testing_request(BASELINE, refresh=True)
            self.assertEqual([row.id for row in self.store.next_up()], refresh.ids)
            refresh.stands = Stands.CANCELLED
            routine.retry_at = False
            review.decision = "reject"
            self.assertIsNotNone(self.store.take_up(routine.ids[0]))

    def test_queued_admin_move_is_not_delayed_by_staff_hold(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        with self._routine_publisher():
            admin = {"Authorization": f"Bearer {reader_key(self.env, self.env.ref('base.user_admin').ids[0])}"}
            admitted = self._run_move(admin)
            self.assertEqual(admitted.status_code, 202, admitted.text)
            set_testing_hold(self.env, self.product, True)
            self.assertIsNotNone(self.store.take_up(admitted.json()["id"]))

    def test_replaying_an_agent_release_does_not_check_admission_again(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).unlink()
        # noinspection PyUnnecessaryCast
        agent = cast(models.BaseModel, new_test_user(self.env, login="replay-release", groups="launchplane.group_agent"))  # pyright: ignore[reportUnknownArgumentType]
        agent.write({"launchplane_seat_product_ids": [fields.Command.link(self.product.ids[0])]})
        body = {
            "build": BUILD,
            "release_changes": "New layout",
        }
        path = f"/lanes/{self.product.name}/testing/move"
        headers = {"Authorization": f"Bearer {reader_key(self.env, agent.ids[0])}", "Idempotency-Key": "replay-release"}
        with (
            patch.object(moves, "lane_host", return_value=Mock(id=None, is_default=True)),
            patch.object(moves, "read_admission_gate", return_value=Gate(process_secrets)),
        ):
            admitted = self.url_open(path, json=body, headers=headers)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(admitted.status_code, 202, admitted.text)
        row = records(self.env, MoveRequest).search([("product_id", "=", self.product.id), ("asked_by_id", "=", agent.id)])
        self._finish_testing(row, self.reading)
        with patch.object(moves, "read_admission_gate", side_effect=AssertionError("Replay checked admission again")):
            replay = self.url_open(path, json=body, headers=headers)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.headers["Location"], admitted.headers["Location"])
        self.assertEqual(replay.json()["id"], row.id)
        self.assertEqual(replay.json()["stands"], Stands.DONE)

    def test_a_testing_hold_never_stops_a_check_that_leaves_testing_alone(self) -> None:
        self.product.description = ODOO_DESCRIPTION
        set_testing_hold(self.env, self.product, True)
        request = self._awaited_check()
        self.assertIsNotNone(self.store.take_up(request.id))
        lanes = BedLanes(Mock(), Mock(), self.store)
        active = self.production_source.model_copy(update={"lane": "testing", "build": BUILD})
        route = LaneRoute(LoadedRoute(active.container, RouteStatus.ENABLED), None)
        testing = LaneReading(str(self.product.name), "testing", route, instances=(active,))
        description = self.store.description(self.product)
        lanes.check_refresh_source(request, description, testing)
        with cast(TestCase, self).assertRaises(RefreshWaiting):
            lanes.check_refresh_source(request.model_copy(update={"work": Work.REFRESH}), description, testing)

    def test_invitation_with_expired_production_data_requires_a_fresh_check(self) -> None:
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        expired = replace(self.snapshot, created=datetime.now(UTC) - FRESHNESS - timedelta(seconds=1))
        with (
            patch.object(lanes, "testing_for_invitation", return_value=Mock()),
            patch.object(lanes, "tested_proof", return_value=None),
            patch.object(self.store, "eligible_replica", return_value=expired),
            cast(TestCase, self).assertRaises(InvitationCheck) as waiting,
        ):
            lanes.invitation_backup(str(self.product.name), BUILD, datetime.now(UTC), defer=True)
        self.assertEqual((waiting.exception.asked.work, waiting.exception.asked.build), (Work.CHECK, BUILD))

    def test_only_a_pass_of_this_version_on_this_production_with_these_settings_counts(self) -> None:
        self.product.description = ODOO_DESCRIPTION
        settings = self.store.description(self.product).settings_revision_for("testing")
        passed = self._passed(self.backup)
        passed["passed_settings"] = settings
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        generation = records(self.env, ReleaseReview).browse(self.number)["testing_id"].generation
        active = self.production_source.model_copy(update={"lane": "testing", "build": BUILD, "generation": generation})
        now, production = datetime.now(UTC), self.production_source

        def invite(serving: RunningInstance, live: RunningInstance, at: datetime) -> InvitationBackup:
            route = LaneRoute(LoadedRoute(serving.container, RouteStatus.ENABLED), None)
            testing = LaneReading(serving.product, "testing", route, instances=(serving,))
            with patch("odoo.addons.launchplane.self_move.serving_data_set", return_value="what-testers-entered"):
                return lanes.invitation_backup(serving.product, str(serving.build), at, defer=True, testing=testing, production=live)

        proof = invite(active, production, now)
        self.assertEqual((proof.build, proof.snapshot, proof.testing_settings), (BUILD, self.snapshot, settings))
        for name, refused in {
            "another version": (active.model_copy(update={"build": BASELINE}), production, now),
            "production changed": (active, production.model_copy(update={"data_set": "new-production"}), now),
            "too old": (active, production, now + FRESHNESS + timedelta(minutes=1)),
        }.items():
            with cast(TestCase, self).subTest(name), cast(TestCase, self).assertRaises(InvitationCheck):
                invite(*refused)
        self.product.description = ODOO_DESCRIPTION | {"port": 8070}
        with cast(TestCase, self).assertRaises(InvitationCheck):
            invite(active, production, now)
        self.product.description = ODOO_DESCRIPTION
        switched = self._testing_request(BASELINE, requested=False, lane="production")
        switched.record_end(Stands.DONE, {"release_verdict": Verdict.COMMITTED}, at=now.replace(tzinfo=None) + timedelta(minutes=1))
        with cast(TestCase, self).assertRaises(InvitationCheck):
            invite(active, production, now)
        switched.unlink()
        self.store.checked_replica(self.product.ids[0], self.snapshot, "The archive is damaged.")
        with cast(TestCase, self).assertRaises(InvitationCheck):
            invite(active, production, now)

    def test_a_release_takes_a_new_backup_when_the_newest_is_too_old_and_restores_it_unverified(self) -> None:
        request = self._awaited_check()
        self.assertIsNotNone(self.store.take_up(request.id))
        witness = Witness(generation=request.generation, attempt=1)
        stale = replace(self.snapshot, created=datetime.now(UTC) - FRESHNESS - timedelta(seconds=1))
        lanes = BedLanes(Mock(), Mock(), self.store)
        guest = Mock()
        guest.restorable_archives.return_value = [stale]
        guest.start_backup.return_value = None
        with (
            patch.object(lanes, "production_for_testing", return_value=self.production_source),
            patch.object(lanes, "production_pbs", return_value=nullcontext(guest)),
        ):
            with cast(TestCase, self).assertRaises(RefreshWaiting) as waiting:
                lanes.backup_for_refresh(request, witness)
            self.assertFalse(who_acts(waiting.exception.actor), "A backup that is on its way needs nobody.")
            self.assertEqual(str(waiting.exception), BACKING_UP, "Another reason gets the short time limit.")
            [facts] = guest.start_backup.call_args.args
            taken = replace(self.snapshot, name="taken", guid="taken", created=datetime.now(UTC), facts=facts)
            guest.restorable_archives.return_value = [taken, stale]
            self.assertEqual(lanes.backup_for_refresh(request, witness), taken)
        guest.start_backup.assert_called_once()

    def test_a_damaged_backup_stops_the_refresh_and_an_unanswered_server_only_delays_it(self) -> None:
        row = self._testing_request(BUILD, refresh=True)
        request = requests.as_request(row).model_copy(update={"product_id": self.product.ids[0]})
        lanes = BedLanes(Mock(), Mock(), self.store)
        action = RestoreDataSet(self.snapshot, str(self.product.name), "testing", "copy", str(row.generation), scrub_odoo_files=True)
        for error, raised, problem in (
            (GuestBackupError("PBS did not answer."), RefreshWaiting, False),
            (GuestArchiveDamaged("The archive has no filesystem."), ReplicaDamaged, True),
        ):
            source = Mock(address="production", open=Mock(return_value=nullcontext(Mock())))
            with (
                patch.object(self_move.ProductionStorage, "for_product", return_value=source),
                patch.object(lanes, "require_separate_production"),
                patch.object(lanes, "serving_testing_data", return_value=None),
                patch.object(lanes.scratch, "restore_data_set", side_effect=error),
                patch.object(self.store, "checked_replica") as marked,
                cast(TestCase, self).assertRaises(raised),
            ):
                lanes.restore_refresh_data(request, self.snapshot, action)
            self.assertEqual(marked.called, problem)
        registration = self.product.ids[0]
        healthy = replace(self.snapshot, name="older", guid="older", created=self.snapshot.created - timedelta(hours=1))
        self.store.checked_replica(registration, self.snapshot, "Its check failed.", restore_failed=True)
        self.store.checked_replica(registration, self.snapshot, "The replica could not be restored.")
        for copy in (self.snapshot, healthy):
            self.store.record_replica(registration, copy)
        self.assertEqual(self.store.eligible_replica(registration, [self.snapshot, healthy]), healthy)
        self.assertIsNone(self.store.replica_to_recheck(registration, [self.snapshot], datetime.now(UTC) + timedelta(minutes=1)))

    def test_a_refresh_shares_saved_files_only_from_the_testing_data_that_serves(self) -> None:
        row = self._testing_request(BUILD, refresh=True)
        request = requests.as_request(row)
        lanes = BedLanes(Mock(), Mock(), self.store)
        action = RestoreDataSet(self.snapshot, str(self.product.name), "testing", "copy", str(row.generation), scrub_odoo_files=True)
        guest = Mock()
        for serving, sharing in (("serving-data", "serving-data"), (None, None), (instance.Unread(asked="", why="no route"), None)):
            with (
                patch.object(lanes, "read"),
                patch.object(self_move, "serving_data_set", return_value=serving),
                patch.object(lanes, "production_pbs", return_value=nullcontext(guest)),
                patch.object(lanes.scratch, "restore_data_set") as restore,
            ):
                lanes.restore_refresh_data(request, self.snapshot, action)
            restore.assert_called_once_with(action, guest, sharing=sharing)

    def test_testing_copies_launchplanes_own_data_only_while_no_release_of_it_runs(self) -> None:
        original = self._serving_control()
        lanes = BedLanes(Mock(), Mock(), self.store)
        lanes.scratch.system_information.return_value = {"ID": "test-server"}  # pyright: ignore[reportAttributeAccessIssue]
        guest = Mock()
        now = datetime.now(UTC)
        source = ControlSource(
            checked_at=now,
            valid_until=now + timedelta(minutes=5),
            docker="own-server",
            hostname="launchplane",
            filesystem="/dev/data",
            serving=original,
        )
        with (
            patch.object(self_move, "read_control_source", return_value=source) as read,
            patch.object(self_move, "control_backup", return_value=guest),
        ):
            self.assertEqual(lanes.production_for_testing(CONTROL_PRODUCT), original)
            with lanes.production_pbs(CONTROL_PRODUCT) as opened:
                self.assertEqual(opened, guest)
            guest.bind_data_volume.assert_called_once_with(source.filesystem)
            read.return_value = source.model_copy(update={"docker": "test-server"})
            with cast(TestCase, self).assertRaises(RefreshWaiting), lanes.production_pbs(CONTROL_PRODUCT):
                pass
            read.return_value = None
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                lanes.production_for_testing(CONTROL_PRODUCT)

            read.return_value = source
            with (
                patch.object(control_request, "try_lane_turn", return_value=False),
                cast(TestCase, self).assertRaisesRegex(RefreshWaiting, escape(TESTING_COPIES)),
            ):
                control_request.begin_control_request(self.store, self.env, original, BUILD, 22)
            control_request.begin_control_request(self.store, self.env, original, BUILD, 22)
            with cast(TestCase, self).assertRaisesRegex(RefreshWaiting, "updating itself"):
                lanes.production_for_testing(CONTROL_PRODUCT)

    def test_launchplanes_testing_and_previews_are_asked_for_like_any_other(self) -> None:
        self._serving_control()
        release = Asked(product=CONTROL_PRODUCT, lane="testing", work=Work.MOVE, build=BUILD, release_changes="New")
        with cast(TestCase, self).assertRaisesRegex(Refused, escape(RELEASES_ITSELF)):
            self.store.admit(release, self.env.uid, "own release")
        for lane in ("testing", "preview-5"):
            asked = Asked(product=CONTROL_PRODUCT, lane=lane, work=Work.RETIRE)
            self.assertEqual(self.store.admit(asked, self.env.uid, lane).lane, lane)

    def test_only_launchplanes_own_testing_takes_a_new_backup_for_every_refresh(self) -> None:
        request = self.store.admit(Asked(product=self.proof.product, lane="testing", work=Work.REFRESH), self.env.uid, "new-key")
        lanes = BedLanes(Mock(), Mock(), self.store)
        guest = Mock(restorable_archives=Mock(return_value=[self.snapshot]))
        with (
            patch.object(lanes, "production_for_testing", return_value=self.production_source),
            patch.object(lanes, "production_pbs", return_value=nullcontext(guest)),
            patch.object(lanes, "request_refresh_archive") as capture,
        ):
            self.assertEqual(lanes.backup_for_refresh(request, NOBODY), self.snapshot)
            capture.assert_not_called()
            with patch.object(self_move, "CONTROL_PRODUCT", self.proof.product):
                with cast(TestCase, self).assertRaises(RefreshWaiting):
                    lanes.backup_for_refresh(request, NOBODY)
                capture.assert_called_once()

    def test_refresh_ends_after_its_own_archive_fails_but_can_use_another_checked_copy(self) -> None:
        request = self.store.admit(Asked(product=self.proof.product, lane="testing", work=Work.REFRESH), self.env.uid, "damaged")
        failed = replace(
            self.snapshot,
            name="failed-copy",
            guid="failed-copy",
            facts=self.snapshot.facts.model_copy(update={"generation": request.generation}),
        )
        lanes = BedLanes(Mock(), Mock(), self.store)
        guest = Mock()
        guest.restorable_archives.return_value = [failed]
        self.store.record_replica(self.product.ids[0], failed)
        self.store.checked_replica(self.product.ids[0], failed, "Data check failed", restore_failed=True)
        with (
            patch.object(lanes, "production_for_testing", return_value=self.production_source),
            patch.object(lanes, "production_pbs", return_value=nullcontext(guest)),
            patch.object(lanes, "request_refresh_archive") as capture,
        ):
            with cast(TestCase, self).assertRaises(Stopped) as stopped:
                lanes.backup_for_refresh(request, NOBODY)
            self.assertNotIsInstance(stopped.exception, act.Waiting)
            capture.assert_not_called()
            guest.restorable_archives.return_value = [failed, self.snapshot]
            self.assertEqual(lanes.backup_for_refresh(request, NOBODY), self.snapshot)

    def test_a_refresh_cannot_switch_after_its_testing_registration_is_replaced(self) -> None:
        request = self.store.admit(Asked(product=self.proof.product, lane="testing", work=Work.REFRESH), self.env.uid, "lost-lane")
        row = records(self.env, MoveRequest).browse(request.id)
        lane = row["lane_id"]
        lane.unlink()
        self.env["launchplane.lane.registration"].create({"product_id": self.product.id, "name": "testing"})
        with cast(TestCase, self).assertRaises(Stopped) as lost:
            self.store.refresh_hold(request.generation)
        self.assertNotIsInstance(lost.exception, act.Waiting)
        for number in (request.lane_id, None):
            with cast(TestCase, self).assertRaises(Stopped) as stopped, self.store.before_refresh_switch(number):
                pass
            self.assertNotIsInstance(stopped.exception, act.Waiting)

    def test_refresh_without_a_testing_build_ends_unless_staff_hold_the_lane(self) -> None:
        self.product.description = ODOO_DESCRIPTION
        request = self.store.admit(Asked(product=self.proof.product, lane="testing", work=Work.REFRESH), self.env.uid, "gone")
        lanes = BedLanes(Mock(), Mock(), self.store)
        empty = LaneReading(request.product, request.lane, LaneRoute(None, None))
        description = self.store.description(self.product)
        for route in (
            empty.route,
            LaneRoute(LoadedRoute("gone", RouteStatus.ENABLED), WrittenRoute("gone", datetime.now(UTC))),
            LaneRoute(LoadedRoute(instance.BACK_SOON, RouteStatus.ENABLED), WrittenRoute(instance.BACK_SOON, datetime.now(UTC))),
        ):
            with cast(TestCase, self).assertRaises(Stopped) as stopped:
                lanes.check_refresh_source(request, description, replace(empty, route=route))
            self.assertNotIsInstance(stopped.exception, act.Waiting)
        with patch.object(self.store, "refresh_hold", return_value=True), cast(TestCase, self).assertRaises(RefreshWaiting):
            lanes.check_refresh_source(request, description, empty)

    def test_legacy_records_keep_the_website_company_name_and_remove_private_data(self) -> None:
        partner = self.env["res.partner"].create({"name": "Example Person", "email": "private@example.invalid"})
        company, other = self.env["res.company"].create(
            [{"name": "Website brand", "email": "private@example.invalid"}, {"name": "Other company"}]
        )
        note = self.env["mail.message"].create({"model": "res.partner", "res_id": partner.id, "body": "Private fixture note"})
        bank = self.env["res.partner.bank"].create(
            {
                "partner_id": partner.id,
                "account_number": "invented-123",
                "holder_name": "Private fixture holder",
            }
        )
        attachments = self.env["ir.attachment"]
        with TemporaryDirectory() as folder, patch.object(type(attachments), "_filestore", return_value=folder):
            private = attachments.create({"name": "private-note", "raw": b"Private fixture data"})
            picture = (Path(__file__).parents[1] / "static/description/icon.png").read_bytes()
            attrs = {"name": "fixture picture", "raw": picture, "public": True}
            public, message_photo = attachments.create([attrs, attrs])
            note["attachment_ids"] = [fields.Command.set(message_photo.ids)]
            field_file = attachments.create(attrs | {"res_model": "res.partner", "res_id": partner.id, "res_field": "image_1920"})
            static = self.env.ref("web.image_placeholder")
            private_file = Path(folder) / str(private["store_fname"])
            self.assertTrue(private_file.is_file())
            context: dict[str, object] = {
                "env": self.env,
                "declared": {"res.partner": {"function": "Fixture role"}},
                "photo_rules": {},
                "image_detail": "/fixture/1",
                "initial_picture_scrub": True,
            }
            exec(ANONYMIZATION, context)  # noqa: S102
            contacts = cast(Callable[[SimpleNamespace], object], context["website_company_contacts"])
            context["website_company_contacts"] = Mock(return_value=contacts(SimpleNamespace(company_id=company, _fields={})))
            scrub = LEGACY_RECORDS + PUBLIC_PICTURES + SCRUB_LEGACY_RECORDS
            verify = LEGACY_RECORDS + PUBLIC_PICTURES + CHECK_LEGACY_RECORDS
            exec(scrub, context)  # noqa: S102 the worker executes this same script
            context["initial_picture_scrub"] = False
            added = attachments.create(attrs)
            exec(scrub, context)  # noqa: S102 verify an update cannot add new retained pictures
            self.assertEqual(company["name"], "Website brand")
            self.assertFalse(company["email"] or partner["email"])
            for private_contact in other["partner_id"] | partner:
                self.assertEqual(private_contact.name, f"Contact {private_contact.id}")
            self.assertFalse(added.exists())
            self.assertEqual(bytes(public["raw"]), picture)
            self.assertTrue(static.exists())
            self.assertFalse(private.exists())
            self.assertFalse(field_file.exists())
            self.assertFalse(message_photo.exists())
            self.assertFalse(private_file.exists())
            self.assertEqual(partner["function"], "Fixture role")
            self.assertTrue(bank.exists())
            self.assertEqual(bank["account_number"], f"fixture-{bank.id}")
            self.assertEqual(bank["holder_name"], "Fixture holder")
            with cast(TestCase, self).assertRaisesRegex(SystemExit, "contact or account details"), self.env.cr.savepoint():
                partner["name"] = "Returned private contact"
                exec(verify, context)  # noqa: S102 the worker executes this same script
            exec(verify, context)  # noqa: S102 the worker executes this same script

    def test_legacy_pictures_linked_to_documents_and_signatures_are_removed_and_checked(self) -> None:
        attachments = self.env["ir.attachment"]
        documents = self.env["mail.template"]
        signatures = self.env["mail.compose.message"]
        private_models = {"documents.document": type(documents), "sign.request": type(signatures)}
        with (
            TemporaryDirectory() as folder,
            patch.object(type(attachments), "_filestore", return_value=folder),
            patch.dict(self.env.registry.models, private_models),
        ):
            attrs = {"name": "Page picture", "public": True}
            document_image = Path(file_path("web/static/img/logo.png")).read_bytes()
            document, duplicate, signature, public = attachments.create(
                [
                    attrs | {"raw": document_image},
                    attrs | {"raw": document_image},
                    attrs | {"raw": Path(file_path("web/static/img/default_icon_app.png")).read_bytes()},
                    attrs | {"raw": Path(file_path("web/static/img/odoo-icon-192x192.png")).read_bytes()},
                ]
            )
            document_url, public_url = (f"/web/image/{row.ids[0]}" for row in (document, public))
            self.env["ir.ui.view"].create(
                {
                    "name": "Public picture fixture",
                    "type": "qweb",
                    "inherit_id": self.env.ref("web.login").ids[0],
                    "arch": (
                        '<div id="oe_structure_login_top" position="inside">'
                        f'<img src="{document_url}"/><img src="{public_url}"/></div>'
                    ),
                }
            )
            login: Response = self.url_open("/web/login")  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(login.status_code, HTTPStatus.OK)
            self.assertIn(document_url, login.text)
            self.assertIn(public_url, login.text)
            document_file, signature_file = (Path(folder) / str(row["store_fname"]) for row in (document, signature))
            self.assertTrue(document_file.is_file() and signature_file.is_file())
            context: dict[str, object] = {
                "env": self.env,
                "declared": {},
                "photo_rules": {},
                "image_detail": "/fixture/1",
                "initial_picture_scrub": True,
            }
            pictures = ANONYMIZATION + LEGACY_RECORDS + PUBLIC_PICTURES
            scrub = pictures + SCRUB_LEGACY_RECORDS
            verify = pictures + CHECK_LEGACY_RECORDS
            exec(scrub, context)  # noqa: S102
            self.assertTrue(all(row.exists() for row in (document, duplicate, signature, public)))
            owners = (
                (documents.create({"name": "Private document", "active": False}), document),
                (signatures.create({}), signature),
            )
            context["initial_picture_scrub"] = False
            for owner, picture in owners:
                with (
                    cast(TestCase, self).subTest(picture=picture.ids[0]),
                    cast(TestCase, self).assertRaisesRegex(SystemExit, "linked to a document or signature"),
                    self.env.cr.savepoint(),
                ):
                    owner["attachment_ids"] = [fields.Command.link(picture.ids[0])]
                    picture.write({"res_model": False, "res_id": 0, "public": True})
                    exec(pictures, context)  # noqa: S102
                    context["retained"] = attachments.search([])
                    exec(CHECK_LEGACY_RECORDS, context)  # noqa: S102
            for owner, picture in owners:
                owner["attachment_ids"] = [fields.Command.link(picture.ids[0])]
                picture.write({"res_model": False, "res_id": 0, "public": True})
            context["initial_picture_scrub"] = True
            exec(scrub, context)  # noqa: S102
            context["initial_picture_scrub"] = False
            with cast(TestCase, self).subTest("the scrub removes both links and their files"):
                self.assertFalse(document.exists() or duplicate.exists() or signature.exists())
                self.assertFalse(document_file.exists() or signature_file.exists())
                self.assertTrue(public.exists())
            attachments.create(attrs | {"raw": document_image})
            with cast(TestCase, self).assertRaisesRegex(SystemExit, "linked to a document or signature"), self.env.cr.savepoint():
                exec(verify, context)  # noqa: S102
            exec(scrub, context)  # noqa: S102
            exec(verify, context)  # noqa: S102

    def test_only_the_icon_from_the_menu_and_the_site_companys_theme_fields_are_presentation(self) -> None:
        menu = self.env["ir.ui.menu"].create({"name": "Example", "web_icon": "launchplane,static/description/icon.png"})
        icon = (
            self.env["ir.attachment"]
            .search([("res_model", "=", "ir.ui.menu"), ("res_id", "=", menu.id), ("res_field", "=", "web_icon_data")])
            .ensure_one()
        )
        company = self.env.company
        site = SimpleNamespace(id=1, company_id=company, user_id=self.env.ref("base.public_user"))
        scope: dict[str, Any] = {"env": self.env, "declared": {}, "photo_rules": {}, "image_detail": "/item"}
        with TemporaryDirectory() as folder, patch.object(type(icon), "_filestore", return_value=folder):
            scope["initial_picture_scrub"] = True
            exec(ANONYMIZATION + LEGACY_RECORDS + PUBLIC_PICTURES, scope)  # noqa: S102
        allowed = scope["public_binary"]
        self.assertTrue(allowed(site, icon))
        icon.write({"raw": b"Private upload"})
        self.assertFalse(allowed(site, icon))
        for field in ("favicon", "appbar_image", "background_image"):
            image = SimpleNamespace(res_model="res.company", res_id=company.id, res_field=field)
            self.assertTrue(allowed(site, image))
            image.res_id = -1
            self.assertFalse(allowed(site, image))

    def test_legacy_refresh_replays_its_source_and_switches_without_a_managed_production_lane(self) -> None:
        digest = sha256(b"checked capture receipt").hexdigest()
        intent = Asked(product=self.proof.product, lane="testing", work=Work.REFRESH, legacy_import=digest)
        request = self.store.admit(intent, self.env.uid, "legacy-source")
        self.assertEqual(self.store.admit(intent, self.env.uid, "legacy-source").legacy_import, digest)
        lanes = BedLanes(Mock(), Mock(), self.store)
        source = replace(
            self.snapshot,
            guid=digest,
            name=digest,
            facts=self.snapshot.facts.model_copy(update={"lane": LEGACY_SOURCE, "generation": request.generation}),
        )
        candidate = Switch("testing.fixture.test", "candidate", request.generation, 1)
        settings: dict[str, object] = {}
        with (
            patch.object(lanes, "production_for_testing", side_effect=AssertionError("No managed production")) as production,
            patch.object(lanes, "production_pbs", side_effect=AssertionError("No production PBS connection")),
            patch.object(lanes, "read", return_value=Mock(lane=Mock(return_value=Mock(active=Mock(data_set="old-testing"))))),
            patch.object(self.store, "before_refresh_switch", return_value=nullcontext((True, settings))),
            patch.object(lanes, "take", return_value=Switched("candidate", True)) as switch,
        ):
            with cast(TestCase, self).assertRaises(Stopped):
                lanes.switch_refresh(request, self.snapshot, {}, candidate, NOBODY)
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                lanes.switch_refresh(request, source, {}, candidate, NOBODY)
            switch.assert_not_called()
            with (
                patch.object(self.store, "before_refresh_switch", return_value=nullcontext((False, settings))),
                patch.object(self.store, "bind_refresh_settings") as bind,
            ):
                lanes.switch_refresh(request, source, {}, candidate, NOBODY)
                bind.assert_called_once_with(request, {}, "old-testing")
            switch.assert_called_once_with(candidate, NOBODY)
            production.assert_not_called()

    def _record_testing_pause(self, request: MoveRequest) -> None:
        attempt: AttemptRecord = request["attempt_ids"][-1]
        address = instance.web_address_of(str(request.product), "testing")
        records(self.env, EventRecord).create(
            {
                "attempt_id": attempt.id,
                "did": "Sent the maintenance route",
                "action": Sent(web_address=address, to=instance.BACK_SOON).model_dump(mode="json"),
            }
        )

    def test_ordinary_testing_deploy_retry_does_not_require_a_checked_copy(self) -> None:
        records(self.env, ReleaseReview).browse(self.number).decision = "reject"
        model = records(self.env, MoveRequest)
        with self._routine_publisher() as (_, headers):
            self.product["description"] = ODOO_DESCRIPTION
            initial = self._run_move(headers | {"Idempotency-Key": "ordinary-initial"})
            self.assertEqual(initial.status_code, 202, initial.text)
            self._finish_testing(model.browse(initial.json()["id"]), self.reading)
            with patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(BASELINE, COMMIT)):
                failed = self._run_move(headers | {"Idempotency-Key": "ordinary-missing-file"}, run=124)
                self.assertEqual(failed.status_code, 202, failed.text)
                stopped = model.browse(failed.json()["id"])
                self._finish_testing(stopped, self.reading, done=False)
                self._record_testing_pause(stopped)
                retry = self._run_move(headers | {"Idempotency-Key": "ordinary-file-restored"}, run=124)
            self.assertEqual(retry.status_code, 202, retry.text)
            request = model.browse(retry.json()["id"])
            self.assertEqual(self.store.product_for_move(str(request.generation)).testing_settings, {})
            self.assertIsNone(self.store.settings_before_testing_move(str(request.generation)))
            stopped.record_end(Stands.CANCELLED, {"release_verdict": Verdict.ABANDONED})
            stopped["applied_settings"] = {SIZE_SETTING: {"cpu_millis": 2000, "memory_mib": 4096}}
            self.assertIsNone(self.store.settings_before_testing_move(str(request.generation)))

    def _apply_testing_update(self) -> None:
        odoo = ProductDescription.model_validate(ODOO_DESCRIPTION).odoo
        if odoo is None:
            self.fail("The testing update needs an Odoo product.")
        script = odoo.apply_testing({})[-1].split("<<'ODOO'\n", 1)[1].rsplit("\nODOO", 1)[0]
        with patch.object(self.env.cr, "commit", side_effect=self.env.cr.flush):
            exec(script, {"env": self.env})  # noqa: S102 the worker runs this script on the private copy
        self.env.invalidate_all()
        scope: dict[str, Any] = {"env": self.env, "re": re}
        exec(MODEL_CREDENTIALS, scope)  # noqa: S102 run the independent check, just as on the copy
        scope["check_model_credentials"](re.compile(CREDENTIAL, re.IGNORECASE), restored=False)

    def test_a_testing_update_still_refuses_an_unrecognized_credential(self) -> None:
        self.env.cr.execute(  # pyright: ignore[reportUnknownMemberType]
            "CREATE TABLE fixture_integration AS SELECT gen_random_uuid()::text AS private_key"
        )
        with cast(TestCase, self).assertRaisesRegex(SystemExit, "fixture_integration"):
            self._apply_testing_update()

    def test_a_testers_sign_in_and_shared_file_do_not_block_the_next_update(self) -> None:
        admin = self.env.ref("base.user_admin")
        admin.write({"oauth_access_token": "fixture", "authentik_session_key": "fixture"})
        attachment = self.env["ir.attachment"].create({"name": "sample.txt", "raw": b"Keep this file"})
        attachment["access_token"] = uuid4().hex
        self.assertTrue(attachment["access_token"])
        self._apply_testing_update()
        self.assertFalse(admin["oauth_access_token"] or admin["authentik_session_key"] or attachment["access_token"])
        self.assertEqual(bytes(attachment["raw"]), b"Keep this file")

    def test_a_paid_service_account_does_not_block_the_next_update(self) -> None:
        service = self.env["iap.service"].search([], limit=1)
        accounts = self.env["iap.account"].create([{"service_id": service.id, "account_token": uuid4().hex}])
        self._apply_testing_update()
        self.assertFalse(accounts.exists())

    def test_people_keep_their_password_and_second_factor_on_a_copy_and_nothing_else_passes_as_one(self) -> None:
        person = self.env["res.users"].create({"name": "Pat Example", "login": "pat@example.invalid", "password": "live-password"})
        second_factor = "JBSWY3DPEHPK3PXP"
        run = self.env.cr.execute  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        run("UPDATE res_users SET totp_secret = %s WHERE id = %s", [second_factor, person.id])
        run("UPDATE res_users SET password = '', totp_secret = '' WHERE id = %s", [self.env.ref("base.public_user").id])
        run("SELECT password FROM res_users WHERE id = %s", [person.id])
        stored = self.env.cr.fetchone()  # pyright: ignore[reportUnknownMemberType]
        self._apply_testing_update()
        run("SELECT password, totp_secret FROM res_users WHERE id = %s", [person.id])
        self.assertEqual(self.env.cr.fetchone(), (*(stored or ()), second_factor))  # pyright: ignore[reportUnknownMemberType]
        signed_in = cast(SignsIn, cast(object, person.with_user(person)))
        # noinspection PyProtectedMember
        signed_in._check_credentials({"type": "password", "password": "live-password"}, {"interactive": True})  # pyright: ignore[reportPrivateUsage]
        for plant in (
            "UPDATE res_users SET password = '$pbkdf2-sha512$sk_live_fixture0123456789' WHERE id = %s",
            "UPDATE res_users SET totp_secret = 'sk_live_fixture0123456789' WHERE id = %s",
        ):
            with self.subTest(plant), self.env.cr.savepoint() as planted:
                run(plant, [person.id])
                with TestCase.assertRaisesRegex(self, SystemExit, "res.users"):
                    self._apply_testing_update()
                planted.rollback()

    def test_a_testing_update_forgets_delivery_keys_but_preserves_the_guest_message_and_read_state(self) -> None:
        guest = self.env["mail.guest"].create([{"name": "Fixture guest"}])
        message = self.env["mail.message"].create({"body": "Keep this message", "author_guest_id": guest.id, "author_id": False})
        notification = self.env["mail.notification"].create(
            {
                "mail_message_id": message.id,
                "res_partner_id": self.env.ref("base.user_admin")["partner_id"].id,
                "notification_type": "inbox",
                "is_read": True,
            }
        )
        device = self.env["mail.push.device"].create([{"endpoint": "https://push.example.invalid", "keys": "{}"}])
        push = self.env["mail.push"].create([{"mail_push_device_id": device.id, "payload": "{}"}])
        self.env["bus.bus"].create([{"channel": "testing", "message": "Transient delivery"}])
        self.env.cr.flush()
        self.assertTrue(self.env["bus.bus"].search_count([], limit=1))
        for _ in range(2):
            previous = guest["access_token"]
            self._apply_testing_update()
            self.assertFalse(self.env["bus.bus"].search_count([], limit=1))
            self.assertFalse(push.exists() or device.exists())
            self.assertTrue(notification["is_read"])
            self.assertEqual(message["author_guest_id"], guest)
            self.assertNotEqual(guest["access_token"], previous)

    def test_agent_applies_and_undoes_testing_sign_in_without_access_to_production_settings(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        review.decision = "reject"
        provider = self.env["auth.oauth.provider"].create(
            {
                "name": "Fixture sign-in",
                "body": "Fixture sign-in",
                "auth_endpoint": "https://old.example.test/authorize",
                "validation_endpoint": "https://old.example.test/userinfo",
            }
        )
        self.env["ir.model.data"].create(
            {
                "module": "launchplane",
                "name": "fixture_sign_in",
                "model": "auth.oauth.provider",
                "res_id": provider.id,
            }
        )
        with self._routine_publisher() as (_, headers):
            publisher = self.store.description(self.product).publisher
            if publisher is None:
                raise AssertionError("The test product has no publisher.")
            odoo = {
                "repository": publisher.repository,
                "workflow": publisher.workflow,
                "image": publisher.image,
                "addons_path": ["/odoo/addons"],
                "modules": ["base"],
                "attachment": "Fixture witness",
                "sha256": "a" * 64,
                "testing": {
                    "endpoints": [{"hostname": "id.example.test", "address": "192.0.2.40"}],
                    "sign_in_providers": {
                        "launchplane.fixture_sign_in": {
                            "client_id": "test-audience",
                            "auth_endpoint": "https://id.example.test/authorize",
                            "validation_endpoint": "https://id.example.test/userinfo",
                        }
                    },
                },
            }
            self.product["description"] = {"database": {"image": "postgres:18"}, "odoo": odoo}
            legacy = self.store.admit(
                Asked(product=str(self.product.name), lane="testing", work=Work.REFRESH, legacy_import="a" * 64),
                self.env.uid,
                "legacy-sign-in-fixture",
            )
            model = records(self.env, MoveRequest)
            self._finish_testing(model.browse(legacy.id), self.reading)
            route = f"/lanes/{self.product.name}"
            selection = {"sign_in_provider": "launchplane.fixture_sign_in"}
            for lane in ("production", "preview-7", "testing"):
                response = self.url_open(f"{route}/{lane}/settings", json={"sizing": None}, headers=headers)  # pyright: ignore[reportUnknownMemberType]
                self.assertEqual(response.status_code, 403, response.text)
            unknown = self.url_open(f"{route}/testing/settings", json={"sign_in_provider": "unknown"}, headers=headers)  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(unknown.status_code, 422, unknown.text)
            saved = self.url_open(f"{route}/testing/settings", json=selection, headers=headers)  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(saved.status_code, 200, saved.text)
            for number, expected in enumerate((selection, {})):
                admitted = self._run_move(headers | {"Idempotency-Key": f"test-sign-in-{number}"})
                self.assertEqual(admitted.status_code, 202, admitted.text)
                deploy = model.browse(admitted.json()["id"])
                product = self.store.product_for_move(str(deploy.generation))
                self.assertEqual(product.testing_settings, expected)
                self.assertIsNotNone(self.store.settings_before_testing_move(str(deploy.generation)))
                if number == 0:
                    undone = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                        f"{route}/testing/settings", json={"sign_in_provider": None}, headers=headers
                    )
                    self.assertEqual(undone.status_code, 200, undone.text)
                    self.assertEqual(self.store.product_for_move(str(deploy.generation)).testing_settings, selection)
                if product.odoo is None:
                    raise AssertionError("The testing deploy did not load its Odoo settings.")
                script = product.odoo.apply_testing(product.testing_settings)[-1].split("<<'ODOO'\n", 1)[1].rsplit("\nODOO", 1)[0]
                # The fixture shares a database with the agent whose API key the copy must forget.
                with self.env.cr.savepoint() as copy, patch.object(self.env.cr, "commit", side_effect=self.env.cr.flush):
                    exec(script, {"env": self.env})  # noqa: S102
                    self.assertEqual(bool(provider["enabled"]), bool(expected))
                    self.assertEqual(
                        provider["validation_endpoint"],
                        "https://id.example.test/userinfo" if expected else "https://disabled.invalid/",
                    )
                    copy.rollback()
                self._finish_testing(deploy, self.reading)
            self.url_open(f"{route}/testing/settings", json=selection, headers=headers)  # pyright: ignore[reportUnknownMemberType]
            failed = self._run_move(headers | {"Idempotency-Key": "test-sign-in-failed"})
            self.assertEqual(failed.status_code, 202, failed.text)
            stopped = model.browse(failed.json()["id"])
            self._finish_testing(stopped, self.reading, done=False)
            self.url_open(f"{route}/testing/settings", json={"sign_in_provider": None}, headers=headers)  # pyright: ignore[reportUnknownMemberType]
            recovery = self._run_move(headers | {"Idempotency-Key": "test-sign-in-recovery"})
            self.assertEqual(recovery.status_code, 202, recovery.text)
            undo = model.browse(recovery.json()["id"])
            self.assertIsNone(self.store.settings_before_testing_move(str(undo.generation)))
            self._record_testing_pause(stopped)
            self.assertIsNotNone(self.store.settings_before_testing_move(str(undo.generation)))
            stopped.record_end(Stands.CANCELLED, {"release_verdict": Verdict.ABANDONED})
            self.assertIsNotNone(self.store.settings_before_testing_move(str(undo.generation)))
            self._finish_testing(undo, self.reading, done=False)

            for lane in ("testing", "preview-7"):
                automatic = self.store.new_request(
                    self.env,
                    Asked(product=str(self.product.name), lane=lane, work=Work.MOVE, run=123),
                    self.product,
                    self.store.description(self.product),
                    self.env.uid,
                    BUILD,
                    event=True,
                    agent_move=True,
                )
                self.assertFalse(automatic.testing_settings_move)
                self.assertEqual(self.store.product_for_move(str(automatic.generation)).testing_settings, {})
                self.assertIsNone(self.store.settings_before_testing_move(str(automatic.generation)))

    def test_manual_refresh_does_not_reuse_a_recent_copy_of_displaced_production_data(self) -> None:
        request = self.store.admit(Asked(product=self.proof.product, lane="testing", work=Work.REFRESH), self.env.uid, "new-source")
        newer = self.production_source.model_copy(update={"data_set": "new-production"})
        fresh = replace(
            self.snapshot,
            name="pbs:backup/ct/120/fresh",
            guid="pbs:backup/ct/120/fresh",
            facts=self.snapshot.facts.model_copy(update={"data_set": "new-production"}),
        )
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        lanes.scratch = Mock()
        guest = Mock()
        guest.restorable_archives.return_value = [fresh, self.snapshot]
        with (
            patch.object(lanes, "production_for_testing", return_value=newer),
            patch.object(lanes, "production_pbs", return_value=nullcontext(guest)),
        ):
            self.assertEqual(lanes.backup_for_refresh(request, NOBODY), fresh)

    def test_a_stopped_testing_proxy_starts_before_selecting_preview_data(self) -> None:
        proxy = Mock()
        proxy.is_running.return_value = False
        lanes = BedLanes(Mock(), proxy, self.store)
        route = LaneRoute(None, None, proxy_runs=False)
        lane = LaneReading(self.proof.product, "testing", route)
        with patch("odoo.addons.launchplane.hosts.lane_host", return_value=None), patch.object(lanes, "read") as read:
            read.return_value.lane.return_value = lane
            proxy.start.side_effect = lambda: setattr(
                read.return_value.lane, "return_value", replace(lane, route=LaneRoute(None, None))
            )
            self.assertIsNone(lanes.preview_source(self.proof.product))
        proxy.start.assert_called_once()

    def test_a_cancelled_preview_does_not_wait_for_a_deleted_products_maintenance_route(self) -> None:
        target = LaneBuild(product=self.proof.product, lane="preview-42", build=BUILD)
        witness = Witness(generation="orphan", cancel_asked=lambda: True)
        route = LaneRoute(
            LoadedRoute(instance.BACK_SOON, RouteStatus.ENABLED),
            WrittenRoute(instance.BACK_SOON, datetime.now(UTC), "maintenance", witness.generation),
        )
        lane = LaneReading(target.product, target.lane, route)
        host = Mock(storage=None)
        lanes = BedLanes(host, Mock(), self.store)
        gate = Mock()
        gate.abandon.return_value.verdict = Verdict.ABANDONED
        with (
            patch.object(lanes, "gate", return_value=gate),
            patch.object(lanes, "judging", return_value=(lambda: lane, Mock(return_value=Mock(lane=lane)))),
            patch.object(lanes, "take") as take,
            cast(TestCase, self).assertRaises(CouldNotPutBack),
        ):
            lanes.move(target, witness.generation, 1, witness)
        take.assert_not_called()

    def test_a_transient_host_wait_during_orphan_cleanup_does_not_discard_data(self) -> None:
        target = LaneBuild(product=self.proof.product, lane="preview-42", build=BUILD)
        host, proxy = Mock(), Mock()
        lanes = BedLanes(host, proxy, self.store)
        proxy.gate.abandon.return_value.verdict = Verdict.ABANDONED
        witness = Witness(generation="orphan", cancel_asked=lambda: True)
        with (
            patch.object(lanes, "read", side_effect=act.Waiting("Proxy restarting")),
            cast(TestCase, self).assertRaises(act.Waiting),
        ):
            lanes.move(target, witness.generation, 1, witness)
        host.discard_restores.assert_not_called()

    def test_an_unreadable_preview_route_fails_without_attempting_a_restore(self) -> None:
        target = LaneBuild(product=self.proof.product, lane="preview-42", build=BUILD)
        reading = Mock()
        reading.lane.return_value.route = LaneRoute(None, instance.Unread(asked="route", why="missing target"))
        lanes = BedLanes(Mock(), Mock(), self.store)
        with (
            patch.object(lanes, "read", return_value=reading),
            patch.object(lanes, "new_preview") as restore,
            cast(TestCase, self).assertRaises(Stopped) as stopped,
        ):
            lanes.move(target, "generation", 1, NOBODY)
        self.assertNotIsInstance(stopped.exception, act.Waiting)
        restore.assert_not_called()

    def test_an_unverifiable_preview_candidate_ends_without_switching(self) -> None:
        target = LaneBuild(product=self.proof.product, lane="preview-42", build=BUILD)
        request = self.store.admit(Asked(product=target.product, lane=target.lane, build=BUILD, work=Work.MOVE), self.env.uid, "bad")
        part = self.production_source.model_copy(update={"generation": request.generation, "lane": target.lane, "build": BASELINE})
        reading = instance.Reading(datetime.now(UTC), instance.ProxySeen(True, True), instance.OnHost([part], [], []))
        with cast(TestCase, self).assertRaises(Stopped) as stopped:
            self.store.prove_preview(request.generation, reading, target)
        self.assertNotIsInstance(stopped.exception, act.Waiting)

    def test_a_preview_with_a_missing_testing_copy_does_not_wait_for_the_old_route(self) -> None:
        lanes = BedLanes(Mock(), Mock(), self.store)
        route = LaneRoute(LoadedRoute("gone", RouteStatus.ENABLED), WrittenRoute("gone", datetime.now(UTC)))
        with (
            patch("odoo.addons.launchplane.hosts.lane_host", return_value=None),
            patch.object(lanes, "read") as reading,
            cast(TestCase, self).assertRaises(Stopped) as stopped,
        ):
            reading.return_value.lane.return_value = LaneReading(self.proof.product, "testing", route)
            lanes.preview_source(self.proof.product)
        self.assertNotIsInstance(stopped.exception, act.Waiting)

    def test_a_preview_waits_while_testing_has_work_in_hand_and_nothing_to_copy(self) -> None:
        lanes = BedLanes(Mock(), Mock(), self.store)
        product = self.proof.product
        switching = LaneReading(product, "testing", LaneRoute(LoadedRoute("gone", RouteStatus.ENABLED), None))
        asked = Asked(product=product, lane="testing", build=BUILD, work=Work.MOVE)
        row = records(self.env, MoveRequest).browse(self.store.admit(asked, self.env.uid, "busy").id)

        def ends_meanwhile(_scope: act.Scope) -> Mock:
            row.write({"stands": Stands.DONE})
            self.env.flush_all()
            return Mock(lane=Mock(return_value=switching))

        with (
            patch("odoo.addons.launchplane.hosts.lane_host", return_value=None),
            patch.object(lanes, "read", side_effect=ends_meanwhile),
        ):
            # Odoo's own version would undo the end of the request.
            with TestCase.assertRaises(self, RefreshWaiting):
                lanes.preview_source(product)
            with cast(TestCase, self).assertRaises(Stopped) as stopped:
                lanes.preview_source(product)
        self.assertNotIsInstance(stopped.exception, act.Waiting)

    def test_preview_holds_testing_only_while_copying_its_files(self) -> None:
        host = Mock()
        lanes = BedLanes(host, Mock(), self.store)
        target = LaneBuild(product=self.proof.product, lane="preview-42", build=BUILD)
        source = self.snapshot
        restore = RestoreDataSet(source, target.product, target.lane, "preview-copy", "generation")
        busy = False

        @contextmanager
        def turn(_product: str, _lane: str) -> Generator[Held]:
            nonlocal busy
            busy = True
            try:
                yield lambda: busy
            finally:
                busy = False

        def exercise(_read: object, _judge: object, _decide: object, take: Take, _witness: Witness) -> Mock:
            take(PrepareBuild(target), NOBODY)
            take(restore, NOBODY)
            take(Switch("site", "candidate", "generation", 1), NOBODY)
            return Mock()

        outside: list[bool] = []
        copied: list[bool] = []

        def restoring(_action: RestoreDataSet) -> None:
            copied.append(busy)

        def taking(*_args: object) -> None:
            outside.append(busy)

        host.restore_data_set.side_effect = restoring
        with (
            patch.object(self.store, "turn", turn),
            patch.object(lanes, "operation_product", return_value=Mock(settings_revision="revision")),
            patch.object(lanes, "preview_source", return_value=source) as read_source,
            patch.object(lanes, "check_deployment_room"),
            patch.object(self.store, "take_testing_sign_in", side_effect=[False, True]) as sign_in,
            patch.object(lanes, "take", side_effect=taking),
            patch.object(self_move, "settle", exercise),
        ):
            lanes.new_preview(target, "generation", 1, NOBODY)
            self.assertEqual(outside, [False, False])
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                lanes.new_preview(target, "generation", 2, NOBODY)
            self.assertEqual(sign_in.call_count, 2)
            read_source.side_effect = [source, replace(source, guid="new")]
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                lanes.new_preview(target, "generation", 3, NOBODY)
        self.assertEqual(copied, [True])

    def test_cancelled_registered_preview_keeps_only_data_that_was_not_discarded(self) -> None:
        host = Mock()

        def discard(_product: str, _lane: str, _generation: str, *, on_result: Callable[[str, str | None], None]) -> set[str]:
            on_result("previous", "The storage refused deletion.")
            on_result("private-restore", None)
            return {"private-restore"}

        host.discard_restores.side_effect = discard
        lanes = BedLanes(host, Mock(), self.store)
        target = LaneBuild(product=self.proof.product, lane="preview-42", build=BUILD)
        told = Mock()
        witness = replace(NOBODY, cancel_asked=lambda: True, tell=told)
        cancelled = Cancelled(PutBack(data_sets_kept=["private-restore", "previous"]))
        gate = Mock(verdict=Mock(return_value=Mock(verdict=Verdict.ABANDONED)))
        gate.abandon.return_value.verdict = Verdict.ABANDONED

        with (
            patch.object(lanes, "operation_product", return_value=ProductDescription()),
            patch.object(self.store, "check_writer_host"),
            patch.object(lanes, "gate", return_value=gate),
            patch.object(Lanes, "move_with_backup", side_effect=cancelled),
            cast(TestCase, self).assertRaises(Cancelled) as answer,
        ):
            lanes.move(target, "generation", 1, witness)

        host.discard_restores.assert_called_once_with(target.product, target.lane, "generation", on_result=ANY)
        self.assertEqual(answer.exception.put_back.data_sets_kept, ["previous"])
        self.assertTrue(any("refused deletion" in str(call.args) for call in told.call_args_list))
        events = [Mock(did=call.args[0], error=call.args[1], command=None) for call in told.call_args_list]
        self.assertEqual(put_back_told(Mock(events=events)), ["delete restored data set private-restore"])

    def test_fenced_failed_preview_discards_its_restore_but_keeps_a_committed_one(self) -> None:
        host = Mock()
        host.discard_restores.return_value = {"private-restore"}
        lanes = BedLanes(host, Mock(), self.store)
        gate = Mock(verdict=Mock())
        preview = (self.proof.product, "preview-42", "generation")
        with patch.object(lanes, "gate", return_value=gate), patch.object(Lanes, "clean_up", return_value=[]):
            gate.verdict.return_value = Mock(verdict=Verdict.COMMITTED)
            lanes.clean_up(*preview, 1, logins=True)
            host.discard_restores.assert_not_called()
            gate.verdict.side_effect = ContainerHostError("The preview gate could not be read.")
            with cast(TestCase, self).assertRaises(ContainerHostError):
                lanes.clean_up(*preview, 1, logins=True)
            host.discard_restores.assert_not_called()
            gate.verdict.side_effect = None
            gate.verdict.return_value = Mock(verdict=Verdict.NONE)
            lanes.clean_up(*preview, 1, logins=True)
            host.discard_restores.assert_called_once_with(*preview, on_result=ANY)

    def test_a_registered_preview_waiting_for_put_back_keeps_its_restore(self) -> None:
        host, proxy = Mock(), Mock()
        lanes = BedLanes(host, proxy, self.store)
        target = LaneBuild(product=self.proof.product, lane="preview-42", build=BUILD)
        witness = replace(NOBODY, cancel_asked=lambda: True)
        proxy.gate.abandon.return_value.verdict = Verdict.ABANDONED
        with (
            patch.object(lanes, "operation_product", return_value=ProductDescription()),
            patch.object(self.store, "check_writer_host") as check,
            patch.object(Lanes, "move_with_backup", side_effect=act.Waiting("Route reload pending")),
            cast(TestCase, self).assertRaises(act.Waiting),
        ):
            lanes.move(target, "generation", 1, witness)
        check.assert_called_once_with(target.product)
        host.discard_restores.assert_not_called()

    def test_failed_preview_cancellation_still_discards_its_unused_restore(self) -> None:
        host = Mock()
        host.discard_restores.return_value = {"private-restore"}
        lanes = BedLanes(host, Mock(), self.store)
        target = LaneBuild(product=self.proof.product, lane="preview-42", build=BUILD)
        witness = replace(NOBODY, cancel_asked=lambda: True)
        gate = Mock(verdict=Mock(return_value=Mock(verdict=Verdict.ABANDONED)))
        gate.abandon.return_value.verdict = Verdict.ABANDONED

        with (
            patch.object(lanes, "operation_product", return_value=ProductDescription()),
            patch.object(self.store, "check_writer_host"),
            patch.object(lanes, "gate", return_value=gate),
            patch.object(Lanes, "move_with_backup", side_effect=CouldNotPutBack("Another part is still present.")),
            cast(TestCase, self).assertRaises(CouldNotPutBack),
        ):
            lanes.move(target, "generation", 1, witness)

        host.discard_restores.assert_called_once_with(target.product, target.lane, "generation", on_result=ANY)

    def test_refresh_switch_holds_the_production_turn_without_locking_the_testing_row_across_host_calls(self) -> None:
        request = self.store.admit(Asked(product=self.proof.product, lane="testing", work=Work.REFRESH), self.env.uid, "overlap")
        action = Switch("testing.fixture.test", "candidate", request.generation, 1)
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        source = self.production_source.model_copy(update={"data_set": "new-production"})
        held = False
        row_locked = False
        testing_held = False
        lose_turn = False
        settings: dict[str, object] = {}

        @contextmanager
        def turn(_product: str, _lane: str) -> Generator[Held]:
            nonlocal held
            held = True
            try:
                yield lambda: held
            finally:
                held = False

        def current(_product: str) -> RunningInstance:
            self.assertTrue(held)
            self.assertFalse(row_locked)
            return source

        def switching(_action: Switch, _witness: Witness) -> Switched:
            self.assertTrue(held)
            self.assertFalse(row_locked)
            return Switched("candidate", True)

        def read(_scope: object) -> Mock:
            self.assertFalse(row_locked)
            return Mock(lane=Mock(return_value=Mock(active=Mock(data_set="old-testing"))))

        def bind(_request: object, _settings: object, _displaced: object) -> None:
            nonlocal held
            self.assertTrue(row_locked)
            if lose_turn:
                held = False

        @contextmanager
        def before_switch(_lane: int | None) -> Generator[tuple[bool, dict[str, object]]]:
            nonlocal row_locked
            row_locked = True
            try:
                yield testing_held, settings
            finally:
                row_locked = False

        with (
            patch.object(self.store, "turn", side_effect=turn),
            patch.object(self.store, "before_refresh_switch", side_effect=before_switch),
            patch.object(self.store, "bind_refresh_settings", side_effect=bind) as bind_settings,
            patch.object(lanes, "read", side_effect=read),
            patch.object(lanes, "production_for_testing", side_effect=current),
            patch.object(lanes, "take") as switch,
        ):
            with cast(TestCase, self).assertRaises(RefreshWaiting) as waiting:
                lanes.switch_refresh(request, self.snapshot, settings, action, NOBODY)
            switch.assert_not_called()
            self.assertFalse(held)
            self.assertIn("Testing needs a fresh copy", str(waiting.exception))
            source = self.production_source
            with patch.object(lanes, "read") as missing, cast(TestCase, self).assertRaises(Stopped) as lost:
                missing.return_value.lane.return_value.active = None
                lanes.switch_refresh(request, self.snapshot, settings, action, NOBODY)
            self.assertNotIsInstance(lost.exception, act.Waiting)
            testing_held = True
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                lanes.switch_refresh(request, self.snapshot, settings, action, NOBODY)
            bind_settings.assert_not_called()
            switch.assert_not_called()
            testing_held = False
            lose_turn = True
            with cast(TestCase, self).assertRaises(Interrupted):
                lanes.switch_refresh(request, self.snapshot, settings, action, NOBODY)
            switch.assert_not_called()
            lose_turn = False
            switch.side_effect = switching
            self.assertEqual(lanes.switch_refresh(request, self.snapshot, settings, action, NOBODY), Switched("candidate", True))
            self.assertFalse(held)

    def test_a_restored_release_can_be_reviewed_only_while_the_host_confirms_it(self) -> None:
        fixture = self._rollback_fixture()
        original = fixture.target
        restored = self.production_source.model_copy(update={"generation": original.generation, "build": original.build})
        proof = self._rollback_proof(restored, BASELINE, "restored")
        testing = self._testing_request(BASELINE, requested=False)
        testing.stands = Stands.DONE
        written = WrittenRoute(restored.container, datetime.now(UTC), "", str(restored.generation))
        route = LaneRoute(LoadedRoute(restored.container, RouteStatus.ENABLED), written)
        lane = LaneReading(restored.product, "production", route, instances=(restored,))
        attached = Mock(address="tcp://scratch.example", id=0, is_default=True)
        attached.connect.return_value.secrets_seen.return_value = frozenset()
        source = Mock()
        source.open.return_value = nullcontext(Mock())
        observed = Mock()
        observed.testing_for_invitation.return_value.active = fixture.active.model_copy(update={"generation": testing.generation})
        observed.tested_proof.return_value = proof
        with (
            patch.object(self.env.cr, "rollback"),
            patch.object(release_reviews, "lane_host", return_value=attached),
            patch.object(ProductionStorage, "for_product", return_value=source),
            patch.object(release_reviews, "BedLanes", return_value=observed),
            patch.object(release_reviews, "Lanes") as production,
        ):
            production.return_value.read.return_value.lane.return_value = lane
            reading = release_reviews.observe(self.env, self.product, BASELINE)
        review = release_reviews.publish_review(self.env, self.product, reading, "Repair after restore")
        self.assertEqual(review["baseline_id"], original)
        replacement = self._checked_release(review, proof, "replacement")
        with cast(TestCase, self).assertRaises(ReviewNotReady) as stale:
            release_reviews.publish_review(self.env, self.product, reading, "Stale observation")
        self.assertEqual(stale.exception.actor, "Release requester")
        original.record_end(Stands.DONE)
        fixture.original.record_end(Stands.DONE)
        self.env.flush_all()
        older = snapshot_retention.older_releases(replacement, fixture.original | original)
        self.assertNotIn(original.generation, older)
        self.assertNotIn(fixture.original.generation, older)

    def test_review_publication_rechecks_after_production_changes_and_sends_no_notice(self) -> None:
        row = self._testing_request(BUILD)
        self._checked_release(records(self.env, ReleaseReview).browse(self.number), self.proof, "new-production")
        with patch.object(release_reviews, "notify_client") as notice:
            self._finish_testing(row, self.reading)
        notice.assert_not_called()
        self.assertEqual(row["answer"]["release_review"]["next_actor"], "Release requester")
        self.assertEqual(records(self.env, ReleaseReview).search([("product_id", "=", self.product.id)]).ids, [self.number])

    def test_release_backup_and_switch_leave_the_review_transaction_free(self) -> None:
        self.product.with_user(self._director()).write({"production_use": PRELAUNCH})
        release = self._queue_prelaunch_release()
        lanes = BedLanes(Mock(), Mock(), self.store)
        _, writes = self.store.release_recovery(str(release.generation))
        active = False

        @contextmanager
        def observed() -> Generator[api.Environment]:
            nonlocal active
            with transaction(self.store) as env:
                active = True
                yield env
            active = False

        def check() -> None:
            self.assertFalse(active)
            self.product.write({"releases_held": True})

        with (
            patch.object(self.store, "transaction", observed),
            patch.object(lanes, "take") as switch,
            cast(TestCase, self).assertRaises(RefreshWaiting),
        ):
            lanes.switch_with_write_position(
                Switch("fixture", "candidate", str(release.generation), 1, empty_data=True),
                Witness(generation=str(release.generation), attempt=1),
                writes,
                forward=partial(self.store.release_permission, str(release.generation)),
                check_host_backup=check,
            )
        switch.assert_not_called()

    def test_review_transaction_turn_conflicts_with_worker_production_turn(self) -> None:
        product = f"{self.proof.product}-overlap"
        with self.store.turn(product, "production") as held:
            self.assertIsNotNone(held)
            self.assertFalse(try_lane_turn(self.env, product, "production"))
        deadline = monotonic() + 2
        while not try_lane_turn(self.env, product, "production"):
            if monotonic() >= deadline:
                self.fail("PostgreSQL did not release the worker turn after disconnect.")
            sleep(0.01)

    def test_a_reassigned_client_refuses_the_release_and_restarts_its_stopped_production_bot(self) -> None:
        host, heartbeat, record = self._refuse_bot()
        host.start_part.assert_called_once()
        heartbeat.assert_called_once()
        self.assertEqual(record.end.call_args.args[1], Stands.FAILED)
        self.assertIn("Client no longer authorizes", record.end.call_args.args[3])

    def test_a_refused_release_checks_the_original_bot_after_a_lost_restart_reply(self) -> None:
        host, heartbeat, record = self._refuse_bot(restart_sent=True)
        host.start_part.assert_not_called()
        heartbeat.assert_called_once()
        self.assertEqual(record.end.call_args.args[1], Stands.FAILED)

    def test_a_refused_release_does_not_repeat_a_restart_that_failed_its_heartbeat(self) -> None:
        from launchplane.proxy import CheckFailed

        host, _, record = self._refuse_bot(check_error=CheckFailed("The fixture heartbeat failed."))
        host.start_part.assert_called_once()
        host.stop_part.assert_called_once()
        record.leave_open.assert_not_called()
        self.assertEqual(record.end.call_args.args[1], Stands.FAILED)
        self.assertIn("The fixture heartbeat failed", record.end.call_args.args[3])

    def test_cleanup_does_not_restart_the_bot_after_the_move_already_refused_its_heartbeat(self) -> None:
        host, heartbeat, record = self._refuse_bot(already_failed=True)
        host.start_part.assert_not_called()
        heartbeat.assert_not_called()
        self.assertEqual(record.end.call_args.args[1], Stands.FAILED)
        self.assertIn("couldn't restart", record.end.call_args.args[3])

    def _refuse_bot(
        self, *, restart_sent: bool = False, already_failed: bool = False, check_error: Exception | None = None
    ) -> tuple[Mock, Mock, Mock]:
        from launchplane.act import Lanes
        from launchplane.gate import Answer
        from launchplane.instance import OnHost, ProxySeen, Reading
        from launchplane.proxy import TraefikProxy
        from launchplane.record import Event as RequestEvent
        from launchplane.record import Kept
        from launchplane.record import Reply as CommandReply
        from launchplane.steps import Command
        from launchplane.telling import BOT_RESTART_REFUSED

        row = self._accept_release()
        generation = str(row.generation)
        description = ProductDescription(single_instance=True, health_path="/health")
        row.write(
            {
                "accepted_description": description.model_dump(mode="json"),
                "accepted_backup_id": False,
                "accepted_testing_settings": False,
            }
        )
        records(self.env, ReleaseReview).browse(self.number)["backup_id"] = False
        self.product["client_id"] = self.other["partner_id"]
        original = self.production_source.model_copy(
            update={
                "state": InstanceState.RUNNING if restart_sent else InstanceState.STOPPED,
                "data_set": None,
                "settings_revision": description.settings_revision,
            }
        )
        self.store.release_recovery(generation, original.container)
        address = instance.web_address_of(self.proof.product, "production")
        written = WrittenRoute(original.container, datetime.now(UTC), private=True)
        loaded = LoadedRoute(original.container, RouteStatus.ENABLED, private=True)
        seen = ProxySeen(True, True, {address: written}, {address: loaded})
        parts = OnHost([original], [], [])
        reading = Reading(datetime.now(UTC), seen, parts)
        host = Mock(address="tcp://scratch.example", read_for_move=Mock(return_value=parts))
        proxy = TraefikProxy(host)
        gate = Mock()
        gate.verdict.return_value = Answer(Verdict.NONE)
        gate.fence.return_value = Answer(Verdict.NONE)
        connection = Mock(spec=ProductionStorage)
        connection.open.return_value = nullcontext(host)
        connection.proxy.return_value = proxy
        lanes = BedLanes(host, proxy, self.store)
        request = requests.as_request(row)
        command = Command(verb="stop", container=original.container)
        stop = RequestEvent(
            id=1,
            at=datetime.now(UTC),
            attempt=2,
            did=command.line,
            error=None,
            command=command,
            outcome=CommandReply(made=True),
        )
        events = [stop]
        if restart_sent:
            start = Command(verb="start", container=original.container)
            events.append(stop.model_copy(update={"id": 2, "did": start.line, "command": start, "outcome": None}))
        if already_failed:
            events.append(
                RequestEvent(
                    id=3,
                    at=datetime.now(UTC),
                    attempt=2,
                    did=f"{BOT_RESTART_REFUSED}{original.container}",
                    error="The fixture bot failed its recovery heartbeat.",
                )
            )
        kept = Kept(**request.model_dump(), attempts=[], events=events)
        record = Mock(read=Mock(return_value=kept))
        worker = Worker(record, lanes, host)
        by = Witness(generation=generation, attempt=2)
        heartbeat = Mock(side_effect=check_error)
        with (
            patch.object(ProductionStorage, "for_product", return_value=connection),
            patch.object(TraefikProxy, "gate", new_callable=PropertyMock, return_value=gate),
            patch.object(TraefikProxy, "heartbeat", heartbeat),
            patch.object(Lanes, "read", return_value=reading),
            patch.object(Lanes, "clean_up", return_value=[]),
            patch.object(self.store, "released_product", return_value=description),
        ):
            self.assertTrue(worker.ended_or_left_open(request, 2, by, again=True))
        return host, heartbeat, record

    def test_initial_release_refuses_a_checked_copy_of_displaced_production_data(self) -> None:
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        accepted = AcceptedRelease(self.proof, self.store.description(self.product), BASELINE, False)
        newer = self.production_source.model_copy(update={"data_set": "new-production"})
        with (
            patch.object(self.store, "release_permission", return_value=None),
            patch.object(lanes, "require_tested_release", return_value=self.proof),
            cast(TestCase, self).assertRaises(Stopped) as stopped,
        ):
            lanes.require_release_start(accepted, newer, "request", Mock())
        self.assertIn("Production changed after", str(stopped.exception))

    def test_a_stale_review_records_no_answer_and_an_expired_one_offers_none(self) -> None:
        self._sign_in(self.client)
        review = records(self.env, ReleaseReview).browse(self.number)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=replace(self.reading, baseline=BUILD)),
        ):
            reply = self._post("accept")
            self.assertEqual(reply.json()["next_actor"], "Release requester")
            self.assertIn("error", self._send(self._window("accept")))
        self.assertFalse(review.decision)
        self._age_review(review)
        expired = self._record()
        self.assertEqual(expired["state"], "Expired")
        self.assertFalse(expired["can_agree"])

    def test_client_acceptance_binds_one_request_even_after_a_lost_reply(self) -> None:
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading) as observe,
        ):
            first = self._post("accept")
            repeated = self._post("accept")
        self.assertEqual(first.status_code, 202, first.text)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(first.json()["request"], repeated.json()["request"])
        observe.assert_called_once()
        row = records(self.env, MoveRequest).browse(first.json()["request"])
        self.assertEqual((row.build, row["release_review_id"].id, row["asked_by_id"]), (BUILD, self.number, self.client))
        accepted = self.store.accepted_release(str(row.generation))
        if accepted is None:
            raise AssertionError("Acceptance did not produce a release.")
        self.assertEqual(accepted.invitation.build, BUILD)

    def test_a_release_opens_only_for_the_build_that_passed_on_testing_and_never_moves_it(self) -> None:
        name = str(self.product.name)
        active = self.production_source.model_copy(
            update={"lane": "testing", "container": "tested", "generation": self.reading.testing, "build": BUILD}
        )
        host = Mock()
        lanes = BedLanes(host, Mock(), self.store)
        worker = Worker(self.store, lanes, host)

        def release(serving: RunningInstance, wrong: str = "") -> tuple[MoveRequest, Mock]:
            request_row = self._testing_request(BUILD)
            route = LaneRoute(LoadedRoute(serving.container, RouteStatus.ENABLED), None)
            reading = Mock(lane=Mock(return_value=LaneReading(name, "testing", route, instances=(serving,))))
            taken = self.store.take_up(request_row.ids[0])
            if taken is None:
                self.fail("The release request was not taken up.")
            with (
                patch.object(lanes, "read", return_value=reading),
                patch.object(self_move, "unfit_to_serve", return_value=[wrong] if wrong else []),
                patch.object(lanes, "fence", return_value=Mock(verdict=Verdict.NONE)),
                patch.object(lanes, "clean_up", return_value=[]),
                patch.object(lanes, "move_with_backup", side_effect=Stopped("Testing was asked to move.")) as move,
                patch.object(release_reviews, "observe", return_value=self.reading),
            ):
                witness = Witness(generation=str(request_row.generation), attempt=taken.attempt)
                self.assertTrue(worker.ended_or_left_open(requests.as_request(request_row), taken.attempt, witness, taken.again))
            request_row.invalidate_recordset()
            request_row.flush_recordset()
            return request_row, move

        row, moved = release(active)
        moved.assert_not_called()
        answer = cast(dict[str, Any], row["saved_answer"])
        self.assertEqual((row.stands, answer["outcome"]), (Stands.DONE, Outcome.UNCHANGED))
        self.assertTrue(answer["release_review"]["review"])
        failed = self._testing_request(BUILD, requested=False)
        failed.record_end(Stands.FAILED)
        failed.flush_recordset()
        for refused, fault in (
            (active.model_copy(update={"build": BASELINE}), ""),
            (active.model_copy(update={"generation": str(failed.generation)}), ""),
            (active, "The background service is stopped"),
        ):
            with self.subTest(refused=refused, fault=fault):
                row, moved = release(refused, fault)
                moved.assert_not_called()
                self.assertEqual(row.stands, Stands.FAILED)
                self.assertNotIn("release_review", cast(dict[str, Any], row["saved_answer"] or {}))

    def test_same_build_from_another_testing_move_needs_a_new_review(self) -> None:
        newer = self._testing_request(BUILD, requested=False)
        self._finish_testing(newer, self.reading)
        reading = replace(self.reading, testing=str(newer.generation))
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=reading),
        ):
            refused = self._post("accept")
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("check on fresh data changed", refused.json()["error"])
            replacement = release_reviews.prepare_review(self.env, self.product, BUILD, "Updated testing restore")
            repeated = release_reviews.prepare_review(self.env, self.product, BUILD, "Updated testing restore")
        self.assertNotEqual(replacement, self.number)
        self.assertEqual(replacement, repeated)

    def test_same_testing_move_with_another_backup_needs_a_new_review(self) -> None:
        snapshot = replace(self.snapshot, guid="another")
        self._passed(records(self.env, Backup).create(receipt(self.product.ids[0], snapshot)))
        reading = replace(self.reading, proof=replace(self.proof, snapshot=snapshot))
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=reading),
        ):
            refused = self._post("accept")
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("check on fresh data changed", refused.json()["error"])
            replacement = release_reviews.prepare_review(self.env, self.product, BUILD, "Updated testing restore")
        self.assertNotEqual(replacement, self.number)

    def test_initial_release_cannot_substitute_a_different_backup_after_acceptance(self) -> None:
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            answer = self._post("accept")
        self.assertEqual(answer.status_code, 202, answer.text)
        row = records(self.env, MoveRequest).browse(answer.json()["request"])
        replacement = self.env["launchplane.backup"].create(receipt(self.product.ids[0], replace(self.snapshot, guid="another")))
        row.write({"accepted_backup_id": replacement.id})
        with cast(TestCase, self).assertRaises(Refused):
            self.store.accepted_release(str(row.generation))

    def test_website_promote_requires_its_public_origin_before_checking_the_backup(self) -> None:
        description = ODOO_DESCRIPTION | {"odoo": ODOO_DESCRIPTION["odoo"] | {"website_path": "/shop"}}
        self.product["description"] = description
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            answer = self._post("accept")
        self.assertEqual(answer.status_code, 202, answer.text)
        row = records(self.env, MoveRequest).browse(answer.json()["request"])
        generation = str(row.generation)
        accepted = self.store.accepted_release(generation)
        if accepted is None:
            raise AssertionError("Acceptance did not produce a release.")
        lanes = BedLanes(Mock(), Mock(), self.store)
        backup = Mock(side_effect=RefreshWaiting("Waiting for the backup.", "Launchplane"))
        with cast(TestCase, self).assertRaises(Stopped):
            lanes.require_release_start(accepted, self.production_source, generation, backup)
        backup.assert_not_called()

        expected = "https://example.test"
        self.product["public_address"] = expected
        accepted = self.store.accepted_release(generation)
        if accepted is None:
            raise AssertionError("Acceptance did not produce a release.")
        self.assertEqual(accepted.public_address, expected)
        with cast(TestCase, self).assertRaises(RefreshWaiting):
            lanes.require_release_start(accepted, self.production_source, generation, backup)
        backup.assert_called_once()

    def test_pending_pbs_backup_leaves_the_accepted_release_waiting(self) -> None:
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
            raise AssertionError("Acceptance did not produce a release.")
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        check = Mock(side_effect=RefreshWaiting("Waiting for its checked PBS backup.", "Launchplane"))
        with (
            patch.object(lanes, "require_invitation_backup") as tested,
            patch.object(lanes, "testing_for_invitation", side_effect=Stopped("Testing now serves the newer build.")) as testing,
        ):
            with cast(TestCase, self).assertRaises(RefreshWaiting) as wait:
                lanes.require_release_start(accepted, self.production_source, str(row.generation), check)
            self.assertEqual(wait.exception.actor, "Launchplane")
            tested.assert_not_called()
            newer = f"fixture@sha256:{'c' * 64}"
            self._passed(self.backup, newer)
            with patch.object(
                release_reviews, "observe", return_value=replace(self.reading, proof=replace(self.proof, build=newer))
            ):
                release_reviews.prepare_review(self.env, self.product, newer, "Newer unanswered review")
            check.side_effect = None
            check.reset_mock()
            self.assertEqual(lanes.require_release_start(accepted, self.production_source, str(row.generation), check), self.proof)
            lanes.verify_release_copy(Mock(switching=True, facts=self.snapshot.facts), self.proof, check)
            tested.assert_called_with(self.proof)
            testing.assert_not_called()

    def test_pbs_failure_defers_an_in_window_release_and_invalid_tasks_stop_before_close(self) -> None:
        waiting = Mock()
        verify = Mock(side_effect=RefreshWaiting("PBS could not answer.", "Storage operator"))
        check = release_backup_check(verify, waiting)
        with cast(TestCase, self).assertRaises(RefreshWaiting):
            check(before_close=True)
        waiting.assert_not_called()
        with cast(TestCase, self).assertRaises(HostBackupWaiting):
            check()
        waiting.assert_called_once_with(BackupRefusal.UNREAD)
        verify.side_effect = GuestBackupTaskFailed("Start a new request after a failed PBS task.")
        with cast(TestCase, self).assertRaisesRegex(Stopped, "new request"):
            check(before_close=True)
        verify.side_effect = None
        check(before_close=True)
        calls = verify.call_count
        check()
        self.assertEqual(verify.call_count, calls)

    def test_accepted_retry_with_unavailable_proof_waits_even_if_testing_has_moved(self) -> None:
        lanes = object.__new__(BedLanes)
        with (
            patch.object(lanes, "require_invitation_backup", side_effect=RefreshWaiting("Proof unavailable.", "Storage operator")),
            patch.object(lanes, "testing_for_invitation", side_effect=Stopped("A newer build serves testing.")),
            cast(TestCase, self).assertRaises(RefreshWaiting) as waiting,
        ):
            lanes.require_tested_release(self.proof, retry_generation="retry")
        self.assertEqual(waiting.exception.actor, "Storage operator")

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
                raise AssertionError("The worker did not take the release.")
            generation = str(original.generation)
            self.store.record_release_backup_task(taken.attempt, "UPID:before-reopen")
            self.store.record_release_backup_wait(taken.attempt, BackupRefusal.UNREAD, discard_capture=True)
            self.assertEqual(self.store.release_backup_wait(generation), (BackupRefusal.UNREAD, False))
            self.assertIsNone(self.store.release_backup_task(generation))
            capture = self.store.release_backup_capture(generation)
            self.assertTrue(capture)
            self.assertNotEqual(capture, generation)
            self._passed(self.backup, newer)
            observe.return_value = replace(self.reading, proof=replace(self.proof, build=newer))
            review = release_reviews.prepare_review(self.env, self.product, newer, "New tested build")
            self.assertIsNone(self.store.release_permission(str(original.generation)))
            self.assertEqual(self._post("accept", number=review).status_code, 409)
            self.store.record_release_backup_wait(taken.attempt, BackupRefusal.UNREAD, reopened=True)
            self.store.leave_open(taken.attempt, BackupRefusal.UNREAD.reason, waiting_for="Infrastructure operator")
            original.retry_at = False
            resumed = self.store.take_up(original.ids[0])
            if resumed is None:
                raise AssertionError("The waiting request did not resume.")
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
        self.assertIn("replaced", self.store.release_permission(str(original.generation)) or "")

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

    def test_host_failure_during_rejection_leaves_one_incident_on_director_home(self) -> None:
        director = self._director()
        director.write({"group_ids": [fields.Command.link(self.env.ref("launchplane.group_director").ids[0])]})
        note = "My unsaved rejection note"
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "decision_reason_store", side_effect=ContainerHostError("Private host detail")),
        ):
            for _ in range(2):
                reply = self._post("reject", reason=note)
                self.assertEqual(reply.status_code, 503)
                self.assertTrue(reply.json().get("incident_reported"))
                self.assertNotIn("Private host detail", reply.text)
        review = records(self.env, ReleaseReview).browse(self.number)
        self.assertFalse(review.decision)
        self.assertFalse(review.reason)

        self._sign_in(director)
        self.assertEqual(self._home_product()["incidents"], review["testing_id"].ids)
        self._check_rejection_hosts(ContainerHostError("Still unavailable"))
        self.assertEqual(self._home_product()["incidents"], review["testing_id"].ids)
        self._check_rejection_hosts(RecordError("Records unavailable during the host check"))
        self.assertEqual(self._home_product()["incidents"], review["testing_id"].ids)

        def reject_again(env: api.Environment, pending_review: ReleaseReview) -> RequestStore:
            self.assertTrue(release_reviews.record_rejection_incident(env(user=self.client.ids[0], su=False), pending_review.ids[0]))
            return self.store

        review.rejection_host_failed_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
        self._check_rejection_hosts(reject_again)
        self.assertEqual(self._home_product()["incidents"], review["testing_id"].ids)
        self._check_rejection_hosts(self.store)
        self.assertFalse(self._home_product()["incidents"])
        review.invalidate_recordset()
        self.assertFalse(review.decision)
        self.assertFalse(review.reason)
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            self.assertEqual(self._post("reject", reason=note).status_code, 200)
        self._sign_in(director)
        self.assertFalse(self._home_product()["incidents"])

    def _check_rejection_hosts(
        self, result: RequestStore | Exception | Callable[[api.Environment, ReleaseReview], RequestStore]
    ) -> None:
        stopped = Event()

        def stop_after_pass(_seconds: float) -> None:
            stopped.set()

        with (
            patch.object(preview_idle, "refresh_idle_previews"),
            patch.object(snapshot_retention, "prune_snapshots"),
            patch.object(stopped, "wait", side_effect=stop_after_pass),
            patch.object(release_reviews, "decision_reason_store", side_effect=result if callable(result) else [result]),
        ):
            event_intake.run_housekeeping(self.env.registry, stopped)

    def test_recovered_hosts_do_not_clear_an_unanswered_hotfix_rejection_alert(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        review.write({"temporary_hotfix": True, "rejection_host_failed_at": datetime.now(UTC).replace(tzinfo=None)})
        records(self.env, MoveRequest).create(
            {
                "product_id": self.product.id,
                "product": self.product.name,
                "lane": "production",
                "build": BUILD,
                "work": Work.MOVE,
                "stands": Stands.DONE,
                "release_verdict": Verdict.COMMITTED,
                "release_review_id": review.id,
            }
        )
        with patch.object(release_reviews, "decision_reason_store") as observe:
            release_reviews.clear_recovered_rejections(self.env.registry, Event())
        review.invalidate_recordset()
        self.assertTrue(review.rejection_host_failed_at)
        observe.assert_not_called()

    def _home_product(self) -> dict[str, Any]:
        dashboard = self.url_open(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            "/web/dataset/call_kw",
            json={"params": {"model": "launchplane.product", "method": "home_dashboard", "args": [], "kwargs": {}}},
        ).json()["result"]
        return next(row for row in dashboard["rows"] if row["id"] == self.product.id)

    def test_rejection_outage_links_to_the_reviewed_products_helpdesk_after_alerting(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        client = self.client["partner_id"]
        client["tz"] = "America/New_York"
        testing = review["testing_id"]
        testing["release_client_id"] = self.other["partner_id"].id
        self.assertFalse(testing.with_user(self.client).has_access("read"))
        other = records(self.env, Product).create(
            {"name": "another-product", "client_id": self.client["partner_id"].id, "responsible_id": self.env.uid}
        )
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", wraps=self._socket) as operation,
            patch.object(release_reviews, "decision_reason_store", side_effect=ContainerHostError("Host unavailable")),
        ):
            with patch.object(release_reviews, "record_rejection_incident", return_value=False):
                unconfirmed = self._send(self._window("reject"), "Keep this version")["error"]["data"]
            operation.reset_mock()
            reported = self._send(self._window("reject"), "Keep this version")["error"]["data"]
        operation.assert_called_once()
        self.assertIn(client_time(client, review["create_date"], compact=True), self._record()["details"])
        self.assertNotIn("RedirectWarning", unconfirmed["name"])
        self.assertIn("RedirectWarning", reported["name"])
        contact = reported["arguments"][1]["url"]
        form = self.url_open(contact)  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
        self.assertEqual(form.status_code, 200)
        page = document_fromstring(form.content)
        teams = [value for option in page.findall(".//select[@name='team']/option") if (value := option.get("value"))]
        self.assertEqual(teams, [str(self.product["team_id"].id)])
        filing = page.find(".//input[@name='filing_key']")
        if filing is None:
            raise AssertionError("The product contact link did not open a ticket form.")
        refused = self.url_open(  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
            "/submitted/ticket",
            data={
                "csrf_token": self.csrf_token(),
                "filing_key": filing.get("value"),
                "product": self.product.id,
                "team": other["team_id"].id,
                "subject": "Could not reject a release",
                "description": "The site did not answer.",
            },
        )
        self.assertEqual(refused.status_code, 400)

    def test_standing_product_is_absent_from_review_page_and_refuses_decision(self) -> None:
        self._sign_in(self.client)
        self.assertIn("New invoice layout", self._record()["told"])
        director = self._director()
        self.product.write({"client_id": director["partner_id"].id})
        records(self.env, ReleaseReview).browse(self.number).write({"client_id": director["partner_id"].id})
        self._sign_in(director)
        self.assertIn("error", self._call("launchplane.client.question", "read", [2 * self.number + 1], ["told"]))
        with patch.object(release_reviews, "call_operation", self._socket):
            self.assertEqual(self._post("accept").status_code, 404)

    def _backup_that_aged_since_the_invitation(self) -> ReleaseReading:
        invited = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=30)
        snapshot = replace(self.snapshot, created=invited - FRESHNESS + timedelta(minutes=1))
        review = records(self.env, ReleaseReview).browse(self.number)
        review["invited_at"] = invited.replace(tzinfo=None)
        self._set_review_sent(review, invited)
        self.backup["captured_at"] = snapshot.created.replace(tzinfo=None)
        return replace(self.reading, proof=replace(self.proof, snapshot=snapshot, invited_at=invited))

    def test_client_can_accept_after_the_backup_ages_during_the_review(self) -> None:
        reading = self._backup_that_aged_since_the_invitation()
        source = self.production_source
        candidate = source.model_copy(update={"lane": "testing", "generation": reading.testing, "build": BUILD})
        route = LaneRoute(
            LoadedRoute(source.container, RouteStatus.ENABLED),
            WrittenRoute(source.container, datetime.now(UTC), "", str(source.generation)),
        )
        production = LaneReading(source.product, "production", route, instances=(source,))
        testing = Mock(product=source.product, active=candidate)
        attached = Mock(id=0, is_default=True)
        scratch = attached.connect.return_value
        scratch.secrets_seen.return_value = frozenset()
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        lanes.scratch = scratch
        proof = reading.proof
        if not isinstance(proof, InvitationBackup):
            raise AssertionError("The review needs a verified backup fixture.")
        self._passed(self.backup)["passed_settings"] = self.store.description(self.product).settings_revision_for("testing")
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(self.env.cr, "rollback"),
            patch.object(release_reviews, "lane_host", return_value=attached),
            patch.object(
                release_reviews.ProductionStorage, "for_product", return_value=Mock(open=Mock(return_value=nullcontext(Mock())))
            ),
            patch.object(release_reviews, "BedLanes", return_value=lanes),
            patch.object(
                release_reviews, "Lanes", return_value=Mock(read=Mock(return_value=Mock(lane=Mock(return_value=production))))
            ),
            patch.object(release_reviews, "TraefikProxy"),
            patch.object(lanes, "testing_for_invitation", return_value=testing),
            patch.object(self_move, "serving_data_set", return_value="testing"),
        ):
            response = self._post("accept")
        self.assertEqual(response.status_code, 202, response.text)
        row = records(self.env, MoveRequest).browse(response.json()["request"])
        self.assertEqual(row["accepted_backup_id"], self.backup)
        self.assertEqual(row.invited_at, proof.invited_at.replace(tzinfo=None))

    def test_accepting_after_a_rejection_can_use_the_same_backup_proven_at_invitation(self) -> None:
        reading = self._backup_that_aged_since_the_invitation()
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=reading),
        ):
            self.assertEqual(self._post("reject", reason="Keep the current build.").status_code, 200)
            accepted = self._post(release_reviews.AFTER_ALL)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        row = records(self.env, MoveRequest).browse(accepted.json()["request"])
        self.assertEqual(row["accepted_backup_id"], self.backup)

    def test_a_version_rejected_days_ago_is_checked_again_and_then_asked_about_once_more(self) -> None:
        intent = self._testing_request(BUILD)
        self._finish_testing(intent, self.reading)
        review = records(self.env, ReleaseReview).browse(intent["saved_answer"]["release_review"]["review"])
        self._sign_in(self.client)
        stale = release_reviews.ReviewOutdated("This version needs a new check on fresh data.", "Release requester")
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", side_effect=stale) as observe,
        ):
            self.assertEqual(self._post("reject", number=review.ids[0], reason="Keep the current build.").status_code, 200)
            self._age_review(review)
            self.assertEqual(
                self._post(release_reviews.AFTER_ALL, number=review.ids[0]).json()["error"], release_reviews.ASKED_AGAIN
            )
            self.assertFalse(review["reopened_review_id"], "Their no stands until the version has passed again.")
            self.assertIn(release_reviews.ASKED_AGAIN, self._record(review.ids[0])["details"])
            observe.side_effect = self._needs_check()
            release_reviews.retry_due_opening(self.store)
            check = records(self.env, MoveRequest).browse(intent["saved_answer"]["release_review"]["check"])
            self.assertEqual((check.work, check.build), (Work.CHECK, BUILD))
            self.assertIn(release_reviews.ASKED_AGAIN, self._record(review.ids[0])["details"])
            with self.env.cr.savepoint() as point:
                check.record_end(Stands.FAILED)
                failed = self._record(review.ids[0])
                self.assertIn(release_reviews.CHECK_FAILED, failed["details"])
                self.assertTrue(failed["can_agree"], "They can ask for it once more.")
                point.rollback()
            # Another version can be asked about meanwhile. It must not keep this one rejected.
            other = review.copy({"build": f"fixture@sha256:{'d' * 64}", "decision": False, "decided_by_id": False})
            self.assertEqual(current_review(review, self.product, self.client["partner_id"]), other)
            other.unlink()
        fresh = replace(self.snapshot, name="production@again", created=datetime.now(UTC).replace(microsecond=0))
        self._passed(records(self.env, Backup).create(receipt(self.product.ids[0], fresh)))
        proof = replace(self.proof, snapshot=fresh, invited_at=datetime.now(UTC))
        self._finish_testing(check, replace(self.reading, proof=proof, testing=str(intent.generation)))
        asked = records(self.env, ReleaseReview).browse(intent["saved_answer"]["release_review"]["review"])
        self.assertFalse(asked.decision)
        self.assertEqual(review["reopened_review_id"], asked)
        self.assertTrue(asked["notice_id"])

    def test_a_confirmed_abandoned_switch_no_longer_blocks_rejection(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        attempt = records(self.env, MoveRequest).create(
            {
                "product": self.product.name,
                "product_id": self.product.id,
                "lane": "production",
                "build": BUILD,
                "stands": Stands.WORKING,
                "work": "moving",
                "release_review_id": review.id,
                "release_switch_sent": True,
            }
        )
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            busy = self._post("reject", reason="Keep the current build.")
            self.assertEqual(busy.status_code, 409, busy.text)
            attempt.write({"stands": Stands.FAILED, "release_verdict": Verdict.ABANDONED})
            rejected = self._post("reject", reason="Keep the current build.")
            self.assertEqual(rejected.status_code, 200, rejected.text)

    def test_a_backup_already_stale_at_invitation_refuses_acceptance(self) -> None:
        stale = replace(self.snapshot, created=self.proof.invited_at - FRESHNESS - timedelta(seconds=1))
        reading = replace(self.reading, proof=replace(self.proof, snapshot=stale))
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=reading),
        ):
            answer = self._post("accept")
        self.assertEqual(answer.status_code, 409)
        self.assertIn("tested backup is too old", answer.json()["error"])

    def test_interrupted_refresh_does_not_restore_its_expired_copy(self) -> None:
        request = self.store.admit(Asked(product=str(self.product.name), lane="testing", work=Work.REFRESH), self.env.uid, "expired")
        stale = replace(
            self.snapshot,
            created=datetime.now(UTC) - FRESHNESS - timedelta(seconds=1),
            facts=self.snapshot.facts.model_copy(update={"generation": request.generation}),
        )
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        lanes.scratch = Mock()
        guest = Mock()
        guest.restorable_archives.return_value = [stale]
        with (
            patch.object(lanes, "production_pbs", return_value=nullcontext(guest)),
            patch.object(lanes, "production_for_testing", return_value=self.production_source),
        ):
            with cast(TestCase, self).assertRaises(Stopped) as stopped:
                lanes.backup_for_refresh(request, NOBODY)
            self.assertNotIsInstance(stopped.exception, act.Waiting)
            guest.restorable_archives.return_value = [stale, self.snapshot]
            self.assertEqual(lanes.backup_for_refresh(request, NOBODY), self.snapshot)
            guest.start_backup.assert_not_called()

    def test_an_accepted_release_uses_the_checked_restore_after_its_pbs_archive_is_pruned(self) -> None:
        invited = datetime.now(UTC) - FRESHNESS - timedelta(days=1)
        snapshot = replace(self.snapshot, created=invited - timedelta(hours=1))
        proof = replace(self.proof, snapshot=snapshot, invited_at=invited)
        self.backup["captured_at"] = snapshot.created.replace(tzinfo=None)
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        guest = Mock()
        guest.restorable_archives.return_value = []
        with patch.object(lanes, "production_pbs", return_value=nullcontext(guest)):
            lanes.require_invitation_backup(proof)
            self.backup["replica_problem"] = "The testing restore failed its data check."
            with cast(TestCase, self).assertRaises(RefreshWaiting):
                lanes.require_invitation_backup(proof)
        self.assertTrue(snapshot.needs_refresh_at(datetime.now(UTC)))

    def test_decision_socket_requires_credentials(self) -> None:
        actor = self.client.ids[0]
        call = Call(operation="release_decision", user=actor, context={}, arguments={"number": self.number, "decision": "accept"})
        with patch.object(release_reviews, "decide_from_session") as decide:
            self.assertEqual(perform_for_actor(self.env(user=actor), call).status, 401)
        decide.assert_not_called()

    def test_withdrawing_a_rejection_does_not_resume_the_earlier_accepted_build(self) -> None:
        source = "https://github.com/fixture/site/pull/7"
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            accepted = self._post("accept")
            self.assertEqual(accepted.status_code, 202, accepted.text)
            another = release_reviews.prepare_review(self.env, self.product, BUILD, "Another invitation")
            records(self.env, ReleaseReview).browse(another).source_link = source
            refused = self._post("accept", number=another)
            self.assertEqual(self._post("reject", number=another, reason="Keep the current build").status_code, 200)
        self.assertEqual(refused.status_code, 409, refused.text)
        row = records(self.env, MoveRequest).browse(accepted.json()["request"])
        self.assertEqual(row.stands, "waiting")
        self.product.write({"releases_held": True})
        self.assertEqual(self.store.release_permission(str(row.generation)), RELEASE_REJECTED)
        self.product.write({"releases_held": False})
        self.assertEqual(self.store.release_permission(str(row.generation)), RELEASE_REJECTED)

        row.write({"stands": Stands.WORKING})
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            busy = self._post(release_reviews.AFTER_ALL, number=another)
            self.assertEqual(busy.status_code, 409, busy.text)

            def retry_before_lock(rows: models.BaseModel) -> None:
                if row.id in rows.ids and not row["replaced_by_id"]:
                    row.record_end(Stands.FAILED)
                    row.flush_recordset(["stands"])
                    self.store.replace_release(row)
                lock_requests(rows)

            with patch.object(release_reviews, "lock_requests", side_effect=retry_before_lock):
                rejected = records(self.env, ReleaseReview).browse(another)
                reopened = release_reviews.reopen_rejected(self.store, rejected, self.client.ids[0], datetime.now(UTC))
            self.assertEqual(self._post("reject", number=another, reason="Keep the current build").status_code, 409)
        row.invalidate_recordset()
        self.assertEqual(rejected.decision, "reject")
        self.assertFalse(reopened.decision)
        self.assertEqual((reopened.build, reopened["testing_id"]), (rejected.build, rejected["testing_id"]))
        self.assertEqual(row["replaced_by_id"]["stands"], Stands.CANCELLED)
        self.assertFalse(records(self.env, MoveRequest).search_count([("release_review_id", "=", reopened.id)]))
        intent = self._testing_request(BUILD)
        intent.write(
            {
                "stands": Stands.DONE,
                "release_source": source,
                "answer": {"release_review": {"review": another, "decision": "reject"}},
            }
        )
        self.assertEqual(release_reviews.request_review(self.env(user=self.client.ids[0], su=False), intent.ids[0]), reopened)
        published = release_reviews.publish_review(self.env, self.product, self.reading, "New invoice layout", intent=intent)
        self.assertEqual(published, reopened)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(release_reviews, "observe", return_value=self.reading),
        ):
            self.assertEqual(self._post("accept", number=reopened.ids[0]).status_code, 202)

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
            lanes = BedLanes(Mock(), Mock(), self.store)
            generation = str(row.generation)
            switch = Switch("fixture", "candidate", generation, 1, empty_data=True)
            with (
                patch.object(lanes, "take", side_effect=ContainerHostError("Lost the reply")),
                TestCase.assertRaises(cast(TestCase, self), ContainerHostError),
            ):
                lanes.switch_with_write_position(switch, NOBODY, writes, forward=partial(self.store.release_permission, generation))
            refused = self._post("reject", number=another, reason="Keep the current build")
        self.assertEqual(refused.status_code, 409)
        record = self._record(another)
        self.assertNotEqual(record["state"], "Asked")
        self.assertFalse(record["can_refuse"])

    def test_another_client_cannot_read_or_answer_a_release_and_lands_at_home(self) -> None:
        self._sign_in(self.other)
        page = self.url_open(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            f"/release-reviews/{self.number}", headers={"Accept": "text/html"}, allow_redirects=False
        )
        self.assertEqual(page.headers["Location"], "/odoo/launchplane-products")
        self.assertIn("error", self._press("action_agree"))
        self.assertIn("error", self._call("launchplane.client.question", "read", [2 * self.number + 1], ["told"]))
        with patch.object(release_reviews, "call_operation", self._socket):
            response = self._post("accept")
        self.assertEqual(response.status_code, 404)
        self.assertIn("error", response.json())

    def test_linked_release_uses_the_live_name_or_falls_back_to_its_own_note(self) -> None:
        self.product.description = ODOO_DESCRIPTION
        source = self.store.description(self.product).publishing_source
        if source is None:
            raise AssertionError("The release fixture has no publishing repository.")
        review = records(self.env, ReleaseReview).browse(self.number)
        change = SimpleNamespace(number=37, base=SimpleNamespace(repo=SimpleNamespace(full_name=source.repository)), body=None)
        review.source_link = f"https://github.com/{source.repository}/pull/{change.number}"
        client = Mock()
        reader = Mock(return_value=nullcontext(client))
        client.rest.pulls.get.return_value.parsed_data = change
        self._sign_in(self.client)
        with patch.object(git_host, "reader", reader), patch.object(release_reviews, "call_operation", self._socket):
            title = "Order totals now include shipping"
            change.body = f"Private heading\n## Client test notes\n{title}\nOur idea"
            told = self._record()["told"]
            self.assertIn(f"• {title}\n", told)
            self.assertTrue(all(line in told for line in str(review.changes).splitlines()))
            client.rest.pulls.get.assert_called_once_with(*source.repository.split("/"), change.number)
            self.assertNotIn(str(self.number), told)

            updated_title = "Order totals now include taxes and shipping"
            updated_summary = "The checkout recap shows each charge."
            review.changes = f"{updated_title}\n{updated_summary}"
            for noted in (updated_title, f"[{updated_title}](/odoo/repairs)"):
                change.body = f"## Client test notes\n{noted}\nOur idea"
                self.assertEqual(self._record()["told"], f"• {updated_title}\n• {updated_summary}")

            stored_title = "The repair form adds a pickup field."
            review.changes = stored_title
            change.body = "## Engineering\nPrivate heading"
            self.assertEqual(self._record()["told"], f"• {stored_title}")
            client.rest.pulls.get.side_effect = PayloadError.from_exception_data("Unreadable change response", [])
            unavailable = self._record()
            self.assertEqual((unavailable["told"], unavailable["can_agree"]), (f"• {stored_title}", True))

            reader.reset_mock()
            review.source_link = "https://github.com/other/site/pull/37"
            self._record()
            reader.assert_not_called()

    def test_release_summary_omits_the_first_line_used_as_its_heading(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        review.source_link = "https://github.com/owner/site/issues/41"
        title = "The repair form shows a pickup date"
        summary = "This also updates the printout."
        review.changes = f"{title}\n{summary}"
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            self.assertEqual(self._record()["told"], f"• {title}\n• {summary}")

    def test_release_card_shows_the_opener_and_times_in_the_client_contact_zone(self) -> None:
        reviews = records(self.env, ReleaseReview)
        reviews.browse(self.number).unlink()
        opener = self.env.ref("base.user_admin")
        with (
            patch.object(release_reviews, "observe", return_value=self.reading),
            patch.object(release_reviews, "try_lane_turn", return_value=True),
        ):
            number = release_reviews.prepare_review(opener.env(user=opener, su=False), self.product, BUILD, "New layout")
        review = reviews.browse(number)
        sent = datetime(2026, 12, 15, 6, 33, 47, 123456, tzinfo=UTC)
        self._set_review_sent(review, sent)
        contact = self.client["partner_id"]
        contact.tz = "America/New_York"
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(fields.Datetime, "now", return_value=sent.replace(tzinfo=None)),
        ):
            details = self._record(number)["details"]
            self.assertIn(opener["name"], details)
            self.assertIn("Dec 15, 1:33", " ".join(details.split()))

            contact.tz = "America/Los_Angeles"
            # noinspection PyUnnecessaryCast
            agent = cast(models.BaseModel, new_test_user(self.env, login="release-card-agent", groups="launchplane.group_agent"))  # pyright: ignore[reportUnknownArgumentType]
            for actor in (self.env.ref("base.user_root"), agent):
                review.write({"asked_by_id": actor.id, "relayed_by_id": actor.id})
                details = self._record(number)["details"]
                self.assertNotIn(actor["name"], details)
                self.assertIn("Dec 14, 10:33", " ".join(details.split()))

        contact.tz = False
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(fields.Datetime, "now", return_value=sent.replace(year=2027, tzinfo=None)),
        ):
            details = self._record(number)["details"]
        self.assertIn("Dec 15, 2026, 1:33 AM EST", " ".join(details.split()))

    def test_a_new_build_replaces_the_only_open_invitation(self) -> None:
        newer = f"fixture@sha256:{'c' * 64}"
        self._passed(self.backup, newer)
        reading = replace(self.reading, proof=replace(self.proof, build=newer))
        with patch.object(release_reviews, "observe", return_value=reading):
            replacement = release_reviews.prepare_review(self.env, self.product, newer, "Replaces the old invitation")
        self._sign_in(self.client)
        self.assertTrue(self._record(replacement)["can_agree"])
        old = self._record()
        self.assertEqual(old["state"], "Replaced")
        self.assertFalse(old["can_agree"] or old["can_refuse"])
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
        lanes = BedLanes(Mock(), Mock(), self.store)
        with cast(TestCase, self).assertRaises(Stopped):
            lanes.move(LaneBuild(product=str(self.product.name), lane="production", build=BUILD), str(row.generation), 1)

    def _attached_product_host(self, prepared: Mock) -> models.BaseModel:
        attached = prepared.return_value
        attached.name = "bot-fixture"
        attached.address = "tcp://bot.example:2376"
        host = self.env["launchplane.host"].create({"name": attached.name})
        self.product.write({"host_id": host.id})
        return host

    def test_first_bot_release_uses_the_products_host_without_a_hand_seeded_production_lane(self) -> None:
        self.product["description"] = {"single_instance": True, "health_path": "/health", "port": 8787}
        with patch.object(Host, "prepared") as prepared:
            host = self._attached_product_host(prepared)
            storage = ProductionStorage.for_product(self.store, str(self.product.name))
            self.assertEqual(cast(ProductionStorage, storage).address, prepared.return_value.address)
            review = records(self.env, ReleaseReview).browse(self.number)
            proof = FirstProductionInvitation(self.proof.registration, self.proof.product, BUILD, self.proof.invited_at)
            row = self.store.keep_accepted(review, proof, self.client.ids[0])
            self.assertEqual(row["lane_id"]["host_id"], host)

    def test_a_database_product_never_takes_its_testing_host_as_production(self) -> None:
        with patch.object(Host, "prepared") as prepared:
            self._attached_product_host(prepared)
            self.assertIsNone(ProductionStorage.for_product(self.store, str(self.product.name)))
            review = records(self.env, ReleaseReview).browse(self.number)
            row = self.store.keep_accepted(review, self.proof, self.client.ids[0])
            self.assertFalse(row["lane_id"]["host_id"])

    def test_a_registered_production_lane_keeps_its_own_host_assignment(self) -> None:
        self.product["description"] = {"single_instance": True, "health_path": "/health", "port": 8787}
        self.env["launchplane.lane.registration"].create({"product_id": self.product.id, "name": "production"})
        with patch.object(Host, "prepared") as prepared:
            self._attached_product_host(prepared)
            self.assertIsNone(ProductionStorage.for_product(self.store, str(self.product.name)))

    def _checked_release(self, review: ReleaseReview, proof: ReleaseInvitation, data_set: str | None) -> MoveRequest:
        review.write({"decision": "accept", "decided_by_id": self.client.id, "decided_at": proof.invited_at.replace(tzinfo=None)})
        row = self.store.keep_accepted(review, proof, self.client.ids[0])
        row.write(
            {
                "stands": Stands.DONE,
                "release_verdict": Verdict.COMMITTED,
                "answer": {"outcome": Outcome.SWITCHED, "build": proof.build, "data_set": data_set},
            }
        )
        return row

    def _rollback_proof(self, source: RunningInstance, build: str, name: str) -> InvitationBackup:
        facts = self.snapshot.facts.model_copy(
            update={
                "build": source.build,
                "data_set": source.data_set,
                "generation": source.generation,
            }
        )
        snapshot = replace(self.snapshot, facts=facts, name=f"production@{name}", guid=name)
        proof = replace(self.proof, build=build, snapshot=snapshot)
        self._passed(records(self.env, Backup).create(receipt(self.product.ids[0], snapshot)), build)
        return proof

    def _rollback_fixture(self) -> RollbackFixture:
        first = records(self.env, ReleaseReview).browse(self.number)
        target = self._checked_release(first, self.proof, "production")
        source = self.production_source.model_copy(update={"build": BUILD, "generation": target.generation})
        proof = self._rollback_proof(source, BASELINE, "next")
        testing = self._testing_request(BASELINE, requested=False)
        testing.stands = Stands.DONE
        reading = replace(
            self.reading, proof=proof, testing=str(testing.generation), baseline=BUILD, original=str(target.generation)
        )
        second = release_reviews.publish_review(self.env, self.product, reading, "Second build")
        original = self._checked_release(second, proof, "changed-data")
        active = source.model_copy(
            update={
                "build": BASELINE,
                "generation": original.generation,
                "data_set": "changed-data",
            }
        )
        return RollbackFixture(original, target, replace(reading, baseline=BASELINE, original=str(original.generation)), active)

    def test_address_only_release_retains_the_earlier_accepted_build_for_rollback(self) -> None:
        fixture = self._rollback_fixture()
        address = "https://new-shop.example.com"
        self.product.public_address = address
        proof = self._rollback_proof(fixture.active, BASELINE, "new-hostname")
        reading = replace(fixture.reading, proof=proof, addresses=ReleaseAddresses(url=address, previous_host=None))
        review = release_reviews.publish_review(self.env, self.product, reading, "Change the production address")
        self.assertIn(address, release_reviews.release_note(review).summary)
        release = self._checked_release(review, proof, "changed-data")
        self.assertEqual(self.store.rollback_target(release), fixture.target)
        accepted = self.store.accepted_release(str(release.generation))
        self.assertEqual(accepted and accepted.public_address, address)
        self.product.public_address = "https://later-shop.example.com"
        accepted = self.store.accepted_release(str(release.generation))
        self.assertEqual(accepted and accepted.public_address, address)
        self.assertIn("address changed", self.store.release_permission(str(release.generation)) or "")

    def test_editing_the_alias_does_not_rewrite_an_accepted_release(self) -> None:
        fixture = self._rollback_fixture()
        url, alias = "https://shop.example.org", "staff.example.net"
        description = self.product["description"] | {"production_alias": alias}
        self.product.write({"public_address": url, "description": description})
        proof = self._rollback_proof(fixture.active, BASELINE, "new-alias")
        addresses = ReleaseAddresses(url=url, previous_host="shop.example.org", alias=alias)
        reading = replace(fixture.reading, proof=proof, addresses=addresses)
        review = release_reviews.publish_review(self.env, self.product, reading, "Change the staff entrance")
        note = release_reviews.release_note(review)
        self.assertIn(f"https://{alias}", note.summary)
        self.assertNotIn(url, note.summary)
        release = self._checked_release(review, proof, "changed-data")
        self.assertEqual(self.store.rollback_target(release), fixture.target)
        self.product.description = description | {"production_alias": "another.example.net"}
        accepted = self.store.accepted_release(str(release.generation))
        self.assertEqual(accepted and accepted.addresses, addresses)
        self.assertIn("address changed", self.store.release_permission(str(release.generation)) or "")

    def test_a_promoted_second_address_stays_while_the_old_primary_goes_away(self) -> None:
        review = records(self.env, ReleaseReview).browse(self.number)
        promoted, removed = "staff.example.net", "shop.example.org"
        addresses = ReleaseAddresses(url=f"https://{promoted}", previous_host=removed, previous_alias=promoted)
        review.addresses = addresses.model_dump(mode="json")
        summary = release_reviews.release_note(review).summary
        self.assertEqual(summary.count(promoted), 1)
        self.assertIn(removed, summary)
        promoted_line = next(line for line in summary.splitlines() if promoted in line)
        review.addresses = addresses.model_copy(update={"previous_alias": None}).model_dump(mode="json")
        added = release_reviews.release_note(review).summary
        added_line = next(line for line in added.splitlines() if promoted in line)
        self.assertNotEqual(promoted_line, added_line)

    def test_old_images_keep_the_build_a_site_can_go_back_to(self) -> None:
        older = f"fixture@sha256:{'c' * 64}"
        for lane in ("testing", "production"):
            self._testing_request(older, requested=False, lane=lane).stands = Stands.DONE
        fixture = self._rollback_fixture()
        self.assertEqual(self.store.rollback_target(fixture.original).build, BUILD)
        self.assertEqual(image_retention.needed_builds(self.env, self.product.ids[0]), {BUILD, BASELINE})
        with patch.object(RequestStore, "rollback_target", side_effect=NoEarlierAcceptance("None.")):
            self.assertNotIn(BUILD, image_retention.needed_builds(self.env, self.product.ids[0]))
        with patch.object(RequestStore, "rollback_target", side_effect=Refused("The records do not match.")):
            self.assertIn(BUILD, image_retention.needed_builds(self.env, self.product.ids[0]), "A way back in doubt must stay.")

    def test_old_images_keep_the_way_back_of_the_build_a_failed_release_returned_to(self) -> None:
        fixture = self._rollback_fixture()
        fixture.original.record_end(Stands.DONE)
        failed = f"fixture@sha256:{'d' * 64}"
        proof = self._rollback_proof(fixture.active, failed, "third")
        self._testing_request(failed, requested=False).stands = Stands.DONE
        review = release_reviews.publish_review(self.env, self.product, replace(fixture.reading, proof=proof), "Third build")
        self._checked_release(review, proof, "changed-data").record_end(
            Stands.FAILED, {"answer": {"outcome": Outcome.PUBLIC_CHECK_FAILED}}
        )
        self.assertEqual(image_retention.needed_builds(self.env, self.product.ids[0]), {BUILD, BASELINE, failed})

    def test_old_images_stay_when_the_records_cannot_be_read(self) -> None:
        self._rollback_fixture()
        for unread in (ProductError("Unreadable description."), ValueError("Unreadable address.")):
            with patch.object(RequestStore, "rollback_target", side_effect=unread):
                self.assertLessEqual({BUILD, BASELINE}, image_retention.needed_builds(self.env, self.product.ids[0]))

    def test_old_images_stay_while_live_data_is_copied_and_for_an_archived_site(self) -> None:
        writer = f"fixture@sha256:{'9' * 64}"
        self.product.description = self.product["description"] | {
            "publisher": {"repository": "example/shop", "workflow": ".github/workflows/build.yml", "image": "fixture"}
        }

        def is_needed(build: str) -> bool:
            self.env.flush_all()
            return image_retention.is_needed(self.env.registry, build)

        self.assertFalse(is_needed(writer))
        copy = self._testing_request(BUILD, refresh=True)
        for work in (Work.REFRESH, Work.CHECK):
            copy.write({"work": work, "stands": Stands.WORKING})
            self.assertTrue(is_needed(writer))
        copy.stands = Stands.DONE
        self.assertFalse(is_needed(writer))
        preview = self._testing_request(BUILD, requested=False, lane="preview-7")
        preview.stands = Stands.WORKING
        self.assertTrue(is_needed(writer), "A new preview first runs the build that wrote its data.")
        preview.stands = Stands.DONE
        self.assertFalse(is_needed(writer))
        self.product.active = False
        self.assertTrue(is_needed(BUILD))

    def test_old_images_keep_what_a_move_in_progress_needs(self) -> None:
        running, asked = (f"fixture@sha256:{letter * 64}" for letter in "de")
        self._testing_request(running, requested=False, lane="preview-7").stands = Stands.DONE
        self.assertNotIn(running, image_retention.needed_builds(self.env, self.product.ids[0]))
        move = self._testing_request(asked, requested=False, lane="preview-7")
        for stands in (Stands.WAITING, Stands.WORKING):
            move.stands = stands
            self.assertLessEqual({running, asked}, image_retention.needed_builds(self.env, self.product.ids[0]))
        move.stands = Stands.FAILED
        self.assertFalse({running, asked} & image_retention.needed_builds(self.env, self.product.ids[0]))

    def test_old_images_go_only_after_the_records_are_read_again(self) -> None:
        self.product.description = self.product["description"] | {
            "publisher": {"repository": "example/shop", "workflow": ".github/workflows/build.yml", "image": "fixture"}
        }
        old, failing = (f"fixture@sha256:{letter * 64}" for letter in "cf")
        target = Mock()
        target.name = "images-fixture"
        images = target.connect.return_value.images
        connection = target.connect.return_value.client.api
        connection.timeout = 5
        waits: list[int] = []

        def unused(_repositories: object) -> list[str]:
            waits.append(connection.timeout)
            return [failing, BUILD, old]

        images.unused.side_effect = unused
        said: dict[str, bool] = {}

        def remove(build: str, is_needed: Callable[[], bool]) -> bool:
            if build == failing:
                reason = "Docker keeps it."
                raise ContainerHostRefused(reason)
            said[build] = is_needed()
            return not said[build]

        images.remove.side_effect = remove
        with patch.object(image_retention, "discover_hosts", return_value=[target]):
            with patch.dict(os.environ, {"LAUNCHPLANE_PRIVATE_WORKER_CHECK": "1"}):
                image_retention.remove_old_images(self.env.registry, Event())
            images.unused.assert_not_called()
            self.env.flush_all()
            image_retention.remove_old_images(self.env.registry, Event())
            self.assertIn("fixture", images.unused.call_args.args[0])
            self.assertEqual(said, {BUILD: True, old: False})
            images.remove.side_effect = ContainerHostError("No answer.")
            images.remove.reset_mock()
            with self.assertLogs(image_retention.__name__, "WARNING") as told:
                image_retention.remove_old_images(self.env.registry, Event())
            self.assertIn("images-fixture stay", told.output[0])
            self.assertIn("No answer.", told.output[0])
        images.remove.assert_called_once()
        self.assertEqual(set(waits), {image_retention.LIST_SECONDS}, "A long list needs more time than one container.")
        self.assertEqual(connection.timeout, 5, "A move can wait for a removal, so that keeps its short limit.")

    def test_failed_switch_cannot_unpin_the_accepted_snapshot_or_prune_during_rollback(self) -> None:
        fixture = self._rollback_fixture()
        failed = fixture.original
        failed.record_end(Stands.FAILED, {"answer": {"outcome": Outcome.PUBLIC_CHECK_FAILED}})
        fixture.target.record_end(Stands.DONE)
        self.env.flush_all()
        RequestStore.replace_release(failed)
        retry: MoveRequest = failed["replaced_by_id"]
        with patch.object(Host, "prepared") as prepared:
            target = prepared.return_value
            target.name = "snapshot-fixture"
            target.address = "tcp://fixture.example:2376"
            host = self.env["launchplane.host"].create({"name": target.name})
            retry["lane_id"].write({"host_id": host.id})
            guest = target.connect.return_value.open_guest_backup.return_value
            finished: dict[int, str] = {}

            def sweep() -> None:
                self.env.flush_all()
                prune_snapshots(self.env.registry, Event(), finished)

            sweep()
            target.connect.assert_not_called()
            retry.record_end(
                Stands.DONE,
                {
                    "answer": {"outcome": Outcome.SWITCHED, "build": retry.build, "data_set": "changed-data"},
                    "release_verdict": Verdict.COMMITTED,
                },
            )
            review = retry["release_review_id"]
            review.write({"temporary_hotfix": True, "decision": False})
            sweep()
            target.connect.assert_not_called()
            review.write({"decision": "accept"})
            guest.prune_snapshots.side_effect = [GuestBackupError("offline"), True]
            sweep()
            sweep()
            self.assertEqual(guest.prune_snapshots.call_count, 2)
            product, registration, generation, older = guest.prune_snapshots.call_args.args
            self.assertEqual((product, registration, generation), (self.product.name, self.product.id, retry.generation))
            self.assertEqual(set(older), {failed.generation})
            sweep()
            self.assertEqual(guest.prune_snapshots.call_count, 2)
            records(self.env, MoveRequest).create(
                {
                    "product": product,
                    "product_id": registration,
                    "lane": "production",
                    "lane_id": retry["lane_id"].id,
                    "work": Work.MOVE,
                    "rollback_of_id": retry.id,
                    "rollback_to_id": fixture.target.id,
                    "build": fixture.target.build,
                    "stands": Stands.WORKING,
                }
            )
            finished.clear()
            target.connect.reset_mock()
            sweep()
            target.connect.assert_not_called()

    def test_new_acceptance_uses_the_bundle_identified_by_the_production_backup(self) -> None:
        fixture = self._rollback_fixture()
        proof = fixture.reading.proof
        if not isinstance(proof, InvitationBackup) or proof.snapshot is None:
            raise AssertionError("The fixture needs a production-backed invitation.")
        description = ProductDescription.model_validate(
            ODOO_DESCRIPTION | {"odoo": ODOO_DESCRIPTION["odoo"] | {"production_secrets": ["account"]}}
        )
        selected = description.model_copy(update={"odoo_bundle": "current"})
        fixture.original.write(
            {
                "accepted_description": selected.model_dump(mode="json"),
                "stands": Stands.FAILED,
            }
        )
        fixture.original["lane_id"]["settings"] = {"odoo_bundle": "previous"}
        snapshot = replace(proof.snapshot, facts=proof.snapshot.facts.model_copy(update={"generation": "refresh"}))
        proof = replace(proof, snapshot=snapshot)
        backup = records(self.env, Backup).search([("guid", "=", snapshot.guid)], limit=1)
        backup["facts"] = snapshot.facts.model_dump(mode="json")
        accepted = self.store.accepted_values(self.env, proof, description, serving=fixture.original)
        self.assertEqual(ProductDescription.model_validate(accepted["accepted_description"]).odoo_bundle, "current")

        without_fields = ProductDescription.model_validate(ODOO_DESCRIPTION)
        accepted = self.store.accepted_values(self.env, proof, without_fields, serving=fixture.original)
        across_app_only = ProductDescription.model_validate(accepted["accepted_description"])
        self.assertFalse(across_app_only.run.odoo_secret_names)
        self.assertEqual(self.store.previous_private_settings(across_app_only, description, "odoo_bundle"), "current")
        fixture.original["accepted_description"] = across_app_only.model_dump(mode="json")
        accepted = self.store.accepted_values(self.env, proof, description, serving=fixture.original)
        self.assertEqual(ProductDescription.model_validate(accepted["accepted_description"]).odoo_bundle, "current")
        active = fixture.active.model_copy(update={"settings_revision": across_app_only.settings_revision})
        released = RequestStore.released_description(self.env, active, self.product.ids[0])
        self.assertEqual(released.odoo_bundle, "current")

    def _director(self) -> models.BaseModel:
        # noinspection PyUnnecessaryCast
        director = cast(models.BaseModel, new_test_user(self.env, login="rollback-director", groups="base.group_system"))
        params = self.env["ir.config_parameter"]
        params.search([("key", "=", "launchplane.production_admin")]).unlink()
        params.create({"key": "launchplane.production_admin", "value": str(director.ids[0])})
        return director

    def _rollback_args(self, original: MoveRequest) -> dict[str, JsonValue]:
        return {"product": str(self.product.name), "number": original.ids[0], "key": "undo-B"}

    def _post_rollback(self, original: MoveRequest) -> Response:
        def forward(env: api.Environment, operation: Operation, arguments: dict[str, JsonValue]) -> http.Response:
            reply = self._socket(env, operation, arguments, seconds=45)
            return rollback.json_response(reply.body, HTTPStatus(reply.status))

        values = self._rollback_args(original)
        with patch.object(rollback, "forward_operation", side_effect=forward):
            return self.url_open(  # pyright: ignore[reportUnknownMemberType]
                f"/lanes/{values['product']}/production/rollback",
                data={"number": str(values["number"]), "csrf_token": self.csrf_token()},
                headers={"Idempotency-Key": str(values["key"])},
            )

    def _website_candidate(self) -> tuple[MoveRequest, ReleaseReading]:
        self.product["description"] = {}
        baseline = self.production_source.model_copy(update={"data_set": None})
        proof = WebsiteInvitation(self.product.ids[0], baseline.product, BUILD, self.proof.invited_at)
        first = release_reviews.publish_review(self.env, self.product, replace(self.reading, proof=proof), "First website build")
        target = self._checked_release(first, proof, None)
        testing = self._testing_request(BASELINE, requested=False)
        testing.stands = Stands.DONE
        second_proof = replace(proof, build=BASELINE)
        second_reading = replace(
            self.reading, proof=second_proof, testing=str(testing.generation), baseline=BUILD, original=str(target.generation)
        )
        return target, second_reading

    def _active_website(self, serving: MoveRequest, data_set: str | None) -> RunningInstance:
        revision = ProductDescription.model_validate(serving["accepted_description"]).settings_revision
        update = {"data_set": data_set, "build": BUILD, "generation": serving.generation, "settings_revision": revision}
        return self.production_source.model_copy(update=update)

    # Saves values on Keys when there are any, or else restores the previous ones, and runs the release to its end.
    def _change_keys(
        self, env: api.Environment, root: Path, serving: MoveRequest, data_set: str | None, **values: str
    ) -> tuple[MoveRequest, Path]:
        active = self._active_website(serving, data_set)
        asked: dict[str, JsonValue] = {"product": str(self.product.name), "baseline": serving.ids[0]}
        folder = root / "versions" / str(self.product.name)
        with (
            patch.dict(os.environ, {"LAUNCHPLANE_PRODUCTION_SETTINGS_DIR": str(root / "operator")}),
            patch.object(production_secrets, "odoo_bundle_root", return_value=root / "versions"),
            patch.object(production_secrets, "read_production", return_value=rollback.ProductionReading(active, True, 0)),
            patch.object(production_secrets, "lane_host", return_value=Mock(id=False, is_default=True)),
        ):
            action: dict[str, JsonValue] = {"action": "previous"}
            if values:
                saved = production_secrets.save_from_session(env, {**asked, "action": "save", "values": dict(values)})
                self.assertEqual(saved.status, 200, saved.body)
                waiting = production_secrets.Waiting.model_validate_json((folder / production_secrets.WAITING).read_bytes())
                action = {"action": "apply", "expected": waiting.version}
            applied = production_secrets.save_from_session(env, asked | action)
            self.assertEqual(applied.status, 200, applied.body)
        request = records(self.env, MoveRequest).search([("settings_source_id", "=", serving.id)]).ensure_one()
        release = self.store.accepted_release(str(request.generation))
        if release is None:
            self.fail("The saved values did not reach the release worker.")
        released = ProductDescription.model_validate(serving["accepted_description"])
        version = str(release.description.odoo_bundle)
        self.assertEqual(release.description, released.model_copy(update={"odoo_bundle": version}))
        lanes, check = BedLanes(Mock(), Mock(), self.store), Mock()
        lanes.require_release_start(release, active, str(request.generation), check)
        check.assert_called_once()
        if data_set:
            verified = Mock(switching=True, facts=self.snapshot.facts)
            lanes.verify_release_copy(verified, release.invitation, check, settings_only=release.settings_on_copy)
        self._finish_production(request, data_set=data_set)
        return request, folder / version

    def test_a_website_with_a_database_changes_and_restores_the_keys_of_both_its_parts_on_its_own_data(self) -> None:
        self.product["description"] = {
            "database": {"image": "postgres:18"},
            "production_settings": {"KEY": "site"},
            "background_service": {"command": ["work"], "production_settings": {"KEY": "job"}},
        }
        serving = self._checked_release(records(self.env, ReleaseReview).browse(self.number), self.proof, "production")
        env = self.env(user=self._director().ids[0], su=False)
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            files = root / "operator" / str(self.product.name) / "production"
            files.mkdir(parents=True)
            for name in ("site", "job"):
                (files / name).write_text(f"first-{name}")
            changed, version = self._change_keys(env, root, serving, "production", job="invented")
            self.assertNotIn("invented", str(changed.read()))
            self.assertEqual([(version / name).read_text() for name in ("site", "job")], ["first-site", "invented"])
            _, version = self._change_keys(env, root, changed, "production")
            self.assertEqual([(version / name).read_text() for name in ("site", "job")], ["first-site", "first-job"])

    def test_a_plain_websites_saved_values_reach_production_through_its_own_settings_release(self) -> None:
        serving, _ = self._website_candidate()
        self.product["description"] = {"production_settings": {"MAIL_KEY": "mail"}}
        env = self.env(user=self._director().ids[0], su=False)
        with TemporaryDirectory() as directory:
            request, folder = self._change_keys(env, Path(directory).resolve(), serving, None, mail="invented")
        version = folder.name
        self.assertNotIn("invented", str(request.read()))
        proof = WebsiteInvitation(self.product.ids[0], str(self.product.name), BASELINE, self.proof.invited_at)
        declared = self.store.description(self.product)
        kept = self.store.accepted_values(self.env, proof, declared)
        self.assertEqual(ProductDescription.model_validate(kept["accepted_description"]).odoo_bundle, version)

    def test_website_hotfix_keeps_the_accepted_fallback_without_a_database_restore(self) -> None:
        target, reading = self._website_candidate()
        serving = self.production_source.model_copy(update={"data_set": None, "build": BUILD, "generation": target.generation})
        actor = self.env(user=self._director().ids[0], su=False)
        with patch.object(release_reviews, "current_production", return_value=serving):
            opened = hotfix.keep_hotfix(reading, "Checkout is down", "website-hotfix", actor.uid)
        self.assertEqual(opened.status, 202)
        row = records(self.env, MoveRequest).search(
            [("release_review_id.temporary_hotfix", "=", True), ("product_id", "=", self.product.id)]
        )
        accepted = self.store.accepted_release(str(row.generation))
        if accepted is None:
            raise AssertionError("The website hotfix did not reach the worker.")
        lanes = object.__new__(BedLanes)
        lanes.store = self.store
        backup = Mock()
        self.assertEqual(lanes.require_release_start(accepted, serving, str(row.generation), backup), reading.proof)
        backup.assert_called_once()
        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The worker could not take the website hotfix.")
        self.store.end(taken.attempt, Stands.DONE, {"outcome": Outcome.SWITCHED, "build": BASELINE}, None, decided=Verdict.COMMITTED)
        live = serving.model_copy(update={"build": BASELINE, "generation": row.generation})
        undo = self._reject_hotfix(row["release_review_id"], live)
        self.assertEqual(undo["rollback_to_id"], target)
        fallback = self.store.accepted_release(str(undo.generation))
        if fallback is None:
            raise AssertionError("The worker could not read the rejected website hotfix's fallback.")
        check = Mock()
        self.assertEqual(lanes.require_release_start(fallback, live, str(undo.generation), check).build, target.build)
        check.assert_called_once()

    def test_stateless_rollback_needs_a_checked_production_backup(self) -> None:
        target, second_reading = self._website_candidate()
        baseline = self.production_source.model_copy(update={"data_set": None})
        serving = baseline.model_copy(update={"build": BUILD, "generation": target.generation})
        second_proof = second_reading.proof
        with patch.object(release_reviews, "current_production", return_value=serving):
            second = release_reviews.publish_review(self.env, self.product, second_reading, "Second website build")
        original = self._checked_release(second, second_proof, None)

        self._sign_in(self._director())
        live = baseline.model_copy(update={"generation": original.generation})
        with patch.object(rollback, "read_production", return_value=rollback.ProductionReading(live, True)) as production:
            opened = self._post_rollback(original)
            self.assertEqual(opened.status_code, 202, opened.text)
            request = records(self.env, MoveRequest).browse(opened.json()["request"])
            accepted = self.store.accepted_release(str(request.generation))
            if accepted is None:
                raise AssertionError("The release worker could not resolve the website rollback.")
            self.assertIsInstance(accepted.invitation, RollbackProof)
            self.assertFalse(request["accepted_backup_id"])
            self.assertEqual(request["rollback_to_id"], target)

            lanes = object.__new__(BedLanes)
            lanes.store = self.store
            source = Mock()
            guest = source.open_guest_backup.return_value
            guest.start_backup.return_value = self.snapshot
            guest.storage_busy.return_value = False
            guest.snapshot.return_value = None
            guest.check_snapshot.side_effect = GuestBackupError("The production snapshot has not been checked.")
            candidate = LaneBuild(product=live.product, lane="production", build=BUILD, settings_revision=live.settings_revision)
            lane = LaneReading(live.product, "production", LaneRoute(None, None))
            witness = Mock(generation=request.generation)
            backup = partial(lanes.check_release_backup, source, candidate, lane, live, accepted.invitation, witness)
            with TestCase.assertRaises(cast(TestCase, self), RefreshWaiting):
                lanes.require_release_start(accepted, live, str(request.generation), backup)
            guest.start_backup.assert_called_once()
            guest.check_snapshot.assert_called_once()
            guest.check_snapshot.side_effect = None
            self.assertEqual(lanes.require_release_start(accepted, live, str(request.generation), backup), accepted.invitation)

            taken = self.store.take_up(request.ids[0])
            if taken is None:
                raise AssertionError("The release worker could not take the website rollback.")
            self.store.end(
                taken.attempt, Stands.DONE, {"outcome": Outcome.SWITCHED, "build": BUILD}, None, decided=Verdict.COMMITTED
            )
            self.assertEqual(self._post_rollback(original).status_code, 409)
            production.return_value = rollback.ProductionReading(
                live.model_copy(update={"build": BUILD, "generation": request.generation}), True
            )
            replay = self._post_rollback(original)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()["request"], request.id)

    def _tested_hotfix(self, first: ReleaseReview) -> tuple[RunningInstance, ReleaseReading]:
        target = self._checked_release(first, self.proof, "production")
        source = self.production_source.model_copy(update={"build": BUILD, "generation": target.generation})
        proof = self._rollback_proof(source, BASELINE, "hotfix")
        testing = self._testing_request(BASELINE, requested=False)
        testing.stands = Stands.DONE
        reading = replace(
            self.reading, proof=proof, testing=str(testing.generation), baseline=BUILD, original=str(target.generation)
        )
        return source, reading

    def _check_what_may_still_run(self, lane: LaneReading, pair: DataSet, origin: tuple[RunningInstance, object], fix: str) -> None:
        def running(found: DataSet) -> DataSet:
            servers = tuple(server.model_copy(update={"state": InstanceState.RUNNING}) for server in found.databases)
            return found.model_copy(update={"databases": servers})

        # The earlier version's own database may still run.
        known = replace(lane, data_sets=(running(pair),))
        self.assertEqual(release_reviews.release_origin(self.product, known, fix, hotfix=True), origin)
        # Any other running part could still write, so it is never taken for that database.
        other = running(pair.model_copy(update={"data_set": "another-data-set"}))
        web = origin[0].model_copy(update={"state": InstanceState.RUNNING})
        initializing = running(pair).model_copy(update={"initializer": "first-start"})
        for refused in (
            replace(lane, data_sets=(pair, other)),
            replace(known, instances=(web,)),
            replace(lane, data_sets=(initializing,)),
        ):
            with cast(TestCase, self).assertRaisesRegex(NeedsOperator, "production writers stopped"):
                release_reviews.release_origin(self.product, refused, fix, hotfix=True)
        unread = pair.model_copy(update={"storage_ready": False, "storage_error": "Read timed out."})
        with cast(TestCase, self).assertRaisesRegex(RefreshWaiting, "Couldn't read the site's storage"):
            release_reviews.release_origin(self.product, replace(lane, data_sets=(unread,)), fix, hotfix=True)

    def _closed_by_an_accepted_release(self) -> tuple[ReleaseReview, MoveRequest, release_reviews.ReleaseReading]:
        _, reading = self._tested_hotfix(records(self.env, ReleaseReview).browse(self.number))
        review = release_reviews.publish_review(self.env, self.product, reading, "A new checkout")
        yesterday = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=1)
        review.write({"decision": "accept", "decided_by_id": self.client.id, "decided_at": yesterday, "reason": "Looks good."})
        failed = self.store.keep_accepted(review, reading.proof, self.client.ids[0])
        self._try_and_end(failed, Stands.FAILED)
        return review, failed, replace(reading, closed_generation=str(failed.generation))

    def _try_and_end(self, row: MoveRequest, stands: Stands) -> None:
        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The release did not start.")
        live = stands == Stands.DONE
        answer: dict[str, JsonValue] = {"outcome": Outcome.SWITCHED, "build": str(row.build), "data_set": "today"} if live else {}
        self.store.end(taken.attempt, stands, answer, None, decided=Verdict.COMMITTED if live else Verdict.ABANDONED)

    def _try_again(self, reading: release_reviews.ReleaseReading, key: str, director: int) -> MoveRequest:
        values: dict[str, JsonValue] = {
            "product": str(self.product.name),
            "build": reading.proof.build,
            "reason": "A new checkout",
            "key": key,
        }
        with (
            patch.object(hotfix, "observe", return_value=reading),
            patch.object(hotfix, "end_closed_failure", return_value="closed-site"),
        ):
            opened = hotfix.hotfix_from_session(self.env(user=director, su=False), values)
        self.assertEqual(opened.status, 202, opened.body)
        return records(self.env, MoveRequest).browse(cast(int, cast(dict[str, JsonValue], opened.body)["request"]))

    def test_a_second_try_keeps_the_clients_first_yes_and_its_date(self) -> None:
        first, failed, reading = self._closed_by_an_accepted_release()
        self.assertEqual(reviews.standing_yes(failed), first)
        director = self._director().ids[0]
        with patch.object(release_reviews, "notify_client") as notice:
            again = self._try_again(reading, "second", director)
            self.assertFalse(again["release_review_id"].decision)
            self._try_and_end(again, Stands.FAILED)
            self.assertFalse(again["release_review_id"].decision)
            third = self._try_again(replace(reading, closed_generation=str(again.generation)), "third", director)
            self._try_and_end(third, Stands.DONE)
            notice.assert_not_called()
        kept: ReleaseReview = third["release_review_id"]
        self.assertEqual(kept["first_review_id"], first)
        for name in ("decision", "decided_by_id", "decided_at", "reason"):
            self.assertEqual(kept[name], first[name], name)
        self.assertEqual(client_questions.sort_releases(first | kept), ([], [2 * kept.ids[0] + 1]))
        question = records(self.env, client_questions.ClientQuestion).browse(2 * kept.ids[0] + 1)
        self.assertEqual(question.kind, "release")
        label = client_questions.release_label(kept, third)
        kept.temporary_hotfix = False
        self.assertEqual(client_questions.release_label(kept, third), label)
        kept.temporary_hotfix = True
        back = self._testing_request(BASELINE, requested=False)
        back.write({"rollback_of_id": third.id, "release_verdict": Verdict.COMMITTED, "stands": Stands.DONE})
        self.assertEqual(client_questions.release_label(kept, third), client_questions.STATES[release_state.Stage.UNDONE])
        told = site_history.tell_who(third)
        self.assertIn(f"{self.client['name']} accepted it on the first try, ", told)
        self.assertIn(site_history.eastern(first["decided_at"], show_date=True), told)

    def test_a_second_try_asks_the_client_unless_their_first_yes_still_holds(self) -> None:
        def undo(first: ReleaseReview) -> None:
            back = self._testing_request(BASELINE, requested=False)
            back.write({"rollback_of_id": first._request().id, "release_verdict": Verdict.COMMITTED, "stands": Stands.DONE})  # pyright: ignore[reportPrivateUsage]

        def reject_and_undo(first: ReleaseReview) -> None:
            rejected = release_reviews.copy_review(first, {"decision": "reject"})
            rejected["reopened_review_id"] = release_reviews.copy_review(first, {"decision": False})

        def try_another_build(first: ReleaseReview) -> None:
            for row in (first, first._request()):  # pyright: ignore[reportPrivateUsage]
                row.write({"build": f"fixture@sha256:{'d' * 64}"})

        earlier = self.env["res.partner"].create({"name": "Earlier Client"})
        changes: dict[str, Callable[[ReleaseReview], object]] = {
            "never answered": lambda first: first.write({"decision": False}),
            "accepted before it was live": lambda first: first.write({"production_use": PRELAUNCH}),
            "taken back": lambda first: first.write({"decision": "reject"}),
            "rejected when asked again": lambda first: release_reviews.copy_review(first, {"decision": "reject"}),
            "a later rejection undone": reject_and_undo,
            "undone": undo,
            "another Client": lambda first: first.write({"client_id": earlier.id}),
            "another build": try_another_build,
        }
        director = self._director().ids[0]
        for name, change in changes.items():
            for while_it_ran in (False, True):
                with (
                    self.subTest(name, while_it_ran=while_it_ran),
                    self.env.cr.savepoint() as point,
                    patch.object(release_reviews, "notify_client", wraps=release_reviews.notify_client) as notice,
                ):
                    first, _, reading = self._closed_by_an_accepted_release()
                    if not while_it_ran:
                        change(first)
                    again = self._try_again(reading, f"{name}-{while_it_ran}", director)
                    if while_it_ran:
                        change(first)
                    self._try_and_end(again, Stands.DONE)
                    asked: ReleaseReview = again["release_review_id"]
                    notice.assert_called_once()
                    self.assertFalse(asked.decision)
                    self.assertFalse(asked["first_review_id"])
                    self.assertTrue(client_questions.is_waiting(asked))
                    point.rollback()  # pyright: ignore[reportUnknownMemberType]

    def test_a_second_hotfix_takes_the_failed_turn_only_after_the_writers_are_stopped(self) -> None:
        original, reading = self._tested_hotfix(records(self.env, ReleaseReview).browse(self.number))
        actor = self.env(user=self._director().ids[0], su=False)
        values: dict[str, JsonValue] = {
            "product": str(self.product.name),
            "build": BASELINE,
            "reason": "Fix the checkout.",
            "key": "first-hotfix",
        }
        with patch.object(hotfix, "observe", return_value=reading):
            first = hotfix.hotfix_from_session(actor, values)
        self.assertEqual(first.status, 202, first.body)
        pending = records(self.env, MoveRequest).browse(cast(int, cast(dict[str, JsonValue], first.body)["request"]))
        taken = self.store.take_up(pending.ids[0])
        if taken is None:
            raise AssertionError("The first hotfix did not start.")
        self.store.release_recovery(str(pending.generation), original.container)
        pending.write({"release_switch_sent": True, "release_rollback_verified": True})
        self.store.leave_open(taken.attempt, FAILED_TO_REOPEN, needs_operator=True)
        pending.retry_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        self.assertNotIn(pending.id, [row.id for row in self.store.next_up()])
        self.assertIsNone(self.store.take_up(pending.ids[0]))

        fix = f"fixture@sha256:{'c' * 64}"
        testing = self._testing_request(fix, requested=False)
        testing.stands = Stands.DONE
        proof = InvitationBackup(self.product.ids[0], original.product, fix, "tested-fix", None, reading.proof.invited_at)
        observed = replace(reading, proof=proof, testing=str(testing.generation), closed_generation=str(pending.generation))
        ordinary_proof = self._rollback_proof(original, fix, "ordinary")
        ordinary_reading = replace(observed, proof=ordinary_proof, closed_generation="")
        review = release_reviews.publish_review(self.env, self.product, ordinary_reading, "Ordinary release")
        review.write(
            {"decision": "accept", "decided_by_id": self.client.id, "decided_at": ordinary_proof.invited_at.replace(tzinfo=None)}
        )
        parked = self.store.keep_accepted(review, ordinary_proof, self.client.ids[0])
        self.assertEqual(parked.stands, Stands.WAITING)

        data = DataSet(
            product=original.product,
            lane="production",
            data_set=str(original.data_set),
            networks=(instance.HostNetwork(name="production", is_quiet=False),),
            volumes=("production",),
            databases=(instance.DataSetDatabase(container="postgres", state=InstanceState.STOPPED, networks=("production",)),),
            storage_ready=True,
        )
        route = LaneRoute(
            LoadedRoute(instance.BACK_SOON, RouteStatus.ENABLED),
            WrittenRoute(instance.BACK_SOON, datetime.now(UTC), by=f"{pending.generation} {taken.attempt}"),
        )
        stopped = original.model_copy(update={"state": InstanceState.STOPPED})
        lane = LaneReading(original.product, "production", route, instances=(stopped,), data_sets=(data,))
        storage = Mock()
        values |= {"build": fix, "reason": "Try the tested checkout fix.", "key": "second-hotfix"}
        with (
            patch.object(hotfix, "observe", return_value=observed),
            patch.object(ProductionStorage, "for_registration", return_value=storage),
            patch.object(hotfix, "Lanes") as lanes,
        ):
            production = lanes.return_value
            production.read.return_value.lane.return_value = lane
            production.fence.return_value.verdict = Verdict.COMMITTED
            blocked = hotfix.hotfix_from_session(actor, values)
            self.assertEqual(blocked.status, 409)
            self.assertIn("production writers stopped", str(blocked.body))
            self.assertEqual(pending.stands, Stands.WORKING)
            production.fence.assert_not_called()

            quiet = data.model_copy(update={"networks": (instance.HostNetwork(name="production", is_quiet=True),)})
            lane = replace(lane, data_sets=(quiet,))
            self.assertEqual(release_reviews.release_origin(self.product, lane, fix, hotfix=True), (stopped, pending.generation))
            self._check_what_may_still_run(lane, quiet, (stopped, pending.generation), fix)
            production.read.return_value.lane.return_value = lane
            pending.release_verdict = Verdict.COMMITTED
            self.assertEqual(release_reviews.review_baseline(self.env, self.product, observed, True).build, observed.baseline)
            with cast(TestCase, self).assertRaises(ReviewNotReady):
                release_reviews.release_origin(self.product, lane, str(pending.build), hotfix=True)
            pending.write({"release_verdict": Verdict.ABANDONED, "release_rollback_verified": False})
            pending.record_end(Stands.FAILED, {"error": "Unexpected host error"})
            self.assertEqual(release_reviews.release_origin(self.product, lane, fix, hotfix=True), (stopped, pending.generation))
            self.assertEqual(
                release_reviews.release_origin(self.product, lane, str(pending.build), hotfix=True), (stopped, pending.generation)
            )
            pending.write({"release_verdict": False, "release_rollback_verified": True})
            opened = hotfix.hotfix_from_session(actor, values)
            self.assertEqual(opened.status, 202, opened.body)
            production.fence.assert_called_once_with(original.product, "production", pending.generation, taken.attempt)

        retry = records(self.env, MoveRequest).browse(cast(int, cast(dict[str, JsonValue], opened.body)["request"]))
        self.assertEqual(pending.stands, Stands.FAILED)
        self.assertEqual(parked.stands, Stands.REPLACED)
        self.assertEqual(parked["replaced_by_id"], retry)
        self.assertEqual(retry["release_review_id"]["testing_id"], testing)
        self.assertEqual(retry.build, fix)
        accepted = self.store.accepted_release(str(retry.generation))
        if accepted is None:
            raise AssertionError("The second hotfix is missing its tested build.")
        worker = object.__new__(BedLanes)
        worker.store = self.store
        source, _, previous = worker.release_source(
            accepted, lane, Verdict.NONE, Witness(generation=str(retry.generation), attempt=2)
        )
        self.assertEqual((source, previous), (stopped, pending.generation))

    def test_a_hotfix_replaces_a_switched_release_on_the_database_that_took_its_writes(self) -> None:
        parked = self._accept_release()
        taken = self.store.take_up(parked.ids[0])
        if taken is None:
            raise AssertionError("The accepted release did not start.")
        parked.write(
            {"release_switch_sent": True, "release_verdict": Verdict.COMMITTED, "release_write_position": "postgres 7|1.5|10"}
        )
        self.store.leave_open(taken.attempt, "The public page is wrong.", needs_operator=True, park_committed=True)
        self.assertTrue(holds_current_data(parked))

        name = str(self.product.name)
        fix = f"fixture@sha256:{'c' * 64}"
        testing = self._testing_request(fix, requested=False)
        testing.stands = Stands.DONE
        proof = InvitationBackup(self.product.ids[0], name, fix, "tested-fix", None, self.reading.proof.invited_at)
        observed = replace(
            self.reading,
            proof=proof,
            testing=str(testing.generation),
            baseline=str(parked.build),
            original=str(parked.generation),
            closed_generation=str(parked.generation),
            observed_after=parked.ids[0],
        )
        earlier = self.production_source.model_copy(update={"state": InstanceState.STOPPED})
        winner = earlier.model_copy(update={"container": "winner", "build": parked.build, "generation": parked.generation})
        data = DataSet(
            product=name,
            lane="production",
            data_set=str(winner.data_set),
            networks=(instance.HostNetwork(name="production", is_quiet=True),),
            volumes=("production",),
            databases=(instance.DataSetDatabase(container="postgres", state=InstanceState.RUNNING, networks=("production",)),),
            storage_ready=True,
        )
        route = LaneRoute(
            LoadedRoute(instance.BACK_SOON, RouteStatus.ENABLED),
            WrittenRoute(instance.BACK_SOON, datetime.now(UTC), by=f"{parked.generation} {taken.attempt}"),
        )
        lane = LaneReading(name, "production", route, instances=(earlier, winner), data_sets=(data,))
        actor = self.env(user=self._director().ids[0], su=False)
        values: dict[str, JsonValue] = {"product": name, "build": fix, "reason": "Replace the wrong page.", "key": "replace-parked"}
        storage = Mock()
        source = storage.attached.connect.return_value
        with (
            patch.object(hotfix, "observe", return_value=observed),
            patch.object(ProductionStorage, "for_registration", return_value=storage),
            patch.object(hotfix, "Lanes") as lanes,
        ):
            production = lanes.return_value
            production.read.return_value.lane.return_value = lane
            production.fence.return_value.verdict = Verdict.COMMITTED
            source.database_write_position.return_value = "postgres 9|1.5|12"
            refused = hotfix.hotfix_from_session(actor, values)
            self.assertEqual(refused.status, 409)
            self.assertIn("database that took production writes", str(refused.body))
            self.assertEqual(parked.stands, Stands.WORKING)

            source.database_write_position.return_value = "postgres 7|1.5|12"
            opened = hotfix.hotfix_from_session(actor, values)
            self.assertEqual(opened.status, 202, opened.body)
            self.assertEqual(hotfix.hotfix_from_session(actor, values | {"key": "pressed-again"}).status, 409)

        replacement = records(self.env, MoveRequest).browse(cast(int, cast(dict[str, JsonValue], opened.body)["request"]))
        self.assertEqual(maintenance_request(parked, parked), replacement)
        self.assertFalse(can_park_held_release(replacement))
        self.product.sudo().releases_held = True
        generation = str(replacement.generation)
        self.assertEqual(self.store.release_permission(generation), self.store.release_permission(generation, starting=False))
        self.assertFalse(self.store.wait_for_release_hold(replacement, datetime.now(UTC).replace(tzinfo=None)))
        self.product.sudo().releases_held = False
        self.assertEqual(parked.stands, Stands.REPLACED)
        self.assertEqual(parked["replaced_by_id"], replacement)
        self.assertEqual(replacement["release_review_id"]["baseline_id"], parked)
        self.assertEqual(replacement.release_original, winner.container)
        accepted = self.store.accepted_release(str(replacement.generation))
        if accepted is None:
            raise AssertionError("The replacement is missing its tested build.")
        worker = object.__new__(BedLanes)
        worker.store = self.store
        witness = Witness(generation=str(replacement.generation), attempt=1)
        self.assertTrue(accepted.owns_closed_site)
        copied_from, _, closed = worker.release_source(accepted, lane, Verdict.NONE, witness)
        self.assertEqual((copied_from, closed), (winner, parked.generation))
        self.assertFalse(self.store.replaced_an_accepted_release(replacement))
        replacement.write({"release_switch_sent": True, "release_verdict": Verdict.ABANDONED})
        self.assertTrue(never_switched(replacement))
        replacement.release_verdict = False
        self.assertFalse(never_switched(replacement))
        replacement.write({"release_switch_sent": True, "release_verdict": Verdict.COMMITTED})
        replacement.record_end(Stands.REPLACED)
        self.assertTrue(self.store.replaced_an_accepted_release(replacement))

    def test_a_queued_testing_move_does_not_displace_or_block_the_tested_hotfix(self) -> None:
        _, reading = self._tested_hotfix(records(self.env, ReleaseReview).browse(self.number))
        actor = self.env(user=self._director().ids[0], su=False)
        asked = Asked(product=str(self.product.name), lane="testing", work=Work.MOVE, build=BUILD)
        queued = records(self.env, MoveRequest).browse(self.store.admit(asked, self.env.uid, "queued", agent=True).id)
        with patch.object(hotfix, "observe", autospec=True, return_value=reading) as observed:
            reply = hotfix.hotfix_from_session(
                actor, {"product": str(self.product.name), "build": BASELINE, "reason": "Checkout unavailable", "key": "repair"}
            )
        observed.assert_called_once_with(ANY, self.product, BASELINE, hotfix=True)
        self.assertEqual(reply.status, 202, reply.body)
        if not isinstance(reply.body, dict):
            raise AssertionError("No hotfix receipt.")
        self.assertEqual(reply.body["build"], reading.proof.build)
        self.assertEqual(queued.stands, Stands.WAITING)
        self.assertFalse(queued["replaced_by_id"])

    def test_a_hotfix_waits_for_a_testing_refresh_that_has_started(self) -> None:
        _, reading = self._tested_hotfix(records(self.env, ReleaseReview).browse(self.number))
        actor = self.env(user=self._director().ids[0], su=False)
        refresh = self._testing_request(BASELINE, refresh=True)
        attempt = self.store.take_up(refresh.ids[0])
        if attempt is None:
            raise AssertionError("The refresh did not start.")
        self.store.leave_open(attempt.attempt, "Waiting for storage", waiting_for="Storage operator")
        self.assertEqual(refresh.stands, Stands.WAITING)
        with patch.object(hotfix, "observe", return_value=reading):
            reply = hotfix.hotfix_from_session(
                actor, {"product": str(self.product.name), "build": BASELINE, "reason": "Checkout unavailable", "key": "repair"}
            )
        self.assertEqual(reply.status, 409, reply.body)
        self.assertEqual(refresh.stands, Stands.WAITING)

    def test_director_as_client_can_still_review_a_temporary_hotfix(self) -> None:
        director = self._director()
        self.product.write({"client_id": director["partner_id"].id})
        first = records(self.env, ReleaseReview).browse(self.number)
        first.write({"client_id": director["partner_id"].id})
        self.client = director
        source, reading = self._tested_hotfix(first)
        with patch.object(release_reviews, "current_production", return_value=source):
            review = release_reviews.publish_review(self.env, self.product, reading, "Repair", hotfix_actor=director.ids[0])
        self.assertEqual(release_reviews.review_for(self.env(user=director), review.ids[0]), review)

    def test_director_hotfix_bypasses_hours_and_waits_to_ask_the_client_until_it_ships(self) -> None:
        first = records(self.env, ReleaseReview).browse(self.number)
        source, reading = self._tested_hotfix(first)
        director = self._director()
        actor = self.env(user=director.ids[0], su=False)
        values: dict[str, JsonValue] = {
            "product": str(self.product.name),
            "build": BASELINE,
            "reason": "The checkout page is down.",
            "key": "ship-temporary",
        }
        with (
            patch.object(hotfix, "observe", return_value=replace(reading, proof=replace(self.proof, build=BASELINE, snapshot=None))),
            patch.object(release_reviews, "notify_client", wraps=release_reviews.notify_client) as notice,
        ):
            accepted = release_reviews.publish_review(self.env, self.product, reading, "Planned update")
            accepted._save_decision(self.client.ids[0], "accept", "")  # pyright: ignore[reportPrivateUsage]
            scheduled_at = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=2)
            scheduled = self.store.keep_accepted(accepted, reading.proof, self.client.ids[0], release_at=scheduled_at)
            self.assertIsNone(self.store.take_up(scheduled.ids[0]))
            self.assertEqual(scheduled.retry_at, scheduled_at)
            self.assertEqual(hotfix.hotfix_from_session(self.env(user=self.client.ids[0], su=False), values).status, 403)
            self.product.write({"releases_held": True})
            self.assertEqual(hotfix.hotfix_from_session(actor, values).status, 409)
            self.product.write({"releases_held": False})
            check = self._running_check(BASELINE)
            opened = hotfix.hotfix_from_session(actor, values)
            self.assertEqual(check.stands, Stands.WORKING)
            self.assertEqual(opened.status, 202, opened.body)
            if not isinstance(opened.body, dict):
                raise AssertionError("No hotfix receipt.")
            number, review_number = opened.body["request"], opened.body["review"]
            if type(number) is not int or type(review_number) is not int:
                raise AssertionError("The hotfix receipt must name the request and review.")
            row = records(self.env, MoveRequest).browse(number)
            review = records(self.env, ReleaseReview).browse(review_number)
            self.assertEqual((review["asked_by_id"], review.changes), (director, values["reason"]))
            self.assertFalse(review.decision)
            self.assertEqual(scheduled["replaced_by_id"], row)
            self.assertEqual(hotfix.hotfix_from_session(actor, values).body, opened.body)
            self.assertEqual(hotfix.hotfix_from_session(actor, values | {"reason": "Different reason"}).status, 409)
            self.assertIsNone(self.store.release_permission(str(row.generation)))
            accepted_hotfix = self.store.accepted_release(str(row.generation))
            self.assertIsNotNone(accepted_hotfix)
            self.assertTrue(accepted_hotfix and accepted_hotfix.temporary_hotfix)
            self.assertFalse(row.release_at)
            notice.assert_not_called()
            self._sign_in(self.client)
            with patch.object(release_reviews, "call_operation", side_effect=self._socket):
                self.assertEqual(self._post("accept", number=review_number).status_code, 409)
                taken = self.store.take_up(number)
                if taken is None:
                    raise AssertionError("The worker did not take the hotfix.")
                self.store.end(
                    taken.attempt,
                    Stands.DONE,
                    {"outcome": Outcome.SWITCHED, "build": BASELINE, "data_set": "hotfix-data"},
                    None,
                    decided=Verdict.COMMITTED,
                )
                notice.assert_called_once()
                self.assertIn(f"• {values['reason']}", self._record(review_number)["told"])
                active = source.model_copy(update={"build": BASELINE, "generation": row.generation, "data_set": "hotfix-data"})

                def confirm(_env: api.Environment, _product: Product) -> rollback.ProductionReading:
                    self.assertFalse(locked.called)
                    return rollback.ProductionReading(active, True)

                with (
                    patch.object(hotfix, "review_lock", wraps=hotfix.review_lock) as locked,
                    patch.object(rollback, "read_production", side_effect=confirm) as read,
                    patch.object(rollback, "decision_reason_store", return_value=self.store),
                ):
                    with patch.object(release_reviews, "last_switch", return_value=number + 1):
                        stale = self._post("accept", number=review_number)
                    self.assertEqual(stale.status_code, 409, stale.text)
                    self.assertEqual(stale.json()["next_actor"], "Client")
                    self.assertFalse(review.decision)
                    locked.reset_mock()
                    read.reset_mock()
                    self.assertEqual(self._post("accept", number=review_number).status_code, 200)
                    read.assert_called_once()
            self.assertEqual(review["decided_by_id"], self.client)
            self.assertEqual(row.search_count([("release_review_id", "=", review_number)]), 1)

    def test_hotfix_target_keeps_the_tested_build_and_version_after_refresh(self) -> None:
        title = "Restore checkout"
        deployed = self._testing_request(BASELINE)
        deployed.write({"stands": Stands.DONE, "release_changes": title})
        for requested_build in ("", BASELINE):
            with self.subTest(requested_build=requested_build):
                refreshed = self._testing_request(requested_build, refresh=True)
                refreshed.stands = Stands.DONE
                active = self.production_source.model_copy(
                    update={"lane": "testing", "build": deployed.build, "generation": refreshed.generation}
                )
                observed = Mock(active=active, serving=True)
                self.assertEqual(
                    hotfix_target(refreshed, self.product, observed), HotfixTarget(BASELINE, recovery.version(deployed))
                )

    def test_held_hotfix_keeps_the_waiting_release_held(self) -> None:
        first = records(self.env, ReleaseReview).browse(self.number)
        source, reading = self._tested_hotfix(first)
        director = self._director()
        actor = self.env(user=director.ids[0], su=False)
        planned_build = f"fixture@sha256:{'d' * 64}"
        tested = self._testing_request(planned_build, requested=False)
        tested.stands = Stands.DONE
        proof = self._rollback_proof(source, planned_build, "planned")
        planned = replace(reading, proof=proof, testing=str(tested.generation))
        accepted = release_reviews.publish_review(self.env, self.product, planned, "Planned update")
        accepted._save_decision(self.client.ids[0], "accept", "")  # pyright: ignore[reportPrivateUsage]
        scheduled = self.store.keep_accepted(accepted, proof, self.client.ids[0])
        picked = self.store.take_up(scheduled.ids[0])
        if picked is None:
            raise AssertionError("The worker did not pick up the planned release.")
        self.store.release_recovery(str(scheduled.generation), source.container)
        self.product.write({"releases_held": True})
        self.assertEqual(self.store.release_permission(str(scheduled.generation)), RELEASE_HELD)
        self.store.leave_open(picked.attempt, RELEASE_HELD, waiting_for="Control administrator")
        check = self._running_check(planned_build)
        consent = hotfix.release_hold_revision(self.product)
        values: dict[str, JsonValue] = {
            "product": str(self.product.name),
            "build": BASELINE,
            "reason": "The checkout page is down.",
            "key": "held-hotfix",
        }
        with patch.object(hotfix, "observe", return_value=reading) as observe:
            self.assertEqual(hotfix.hotfix_from_session(actor, values).status, 409)
            self.assertEqual(hotfix.hotfix_from_session(actor, values | {"hold_revision": "earlier hold"}).status, 409)
            client = self.env(user=self.client.ids[0], su=False)
            confirmed = values | {"hold_revision": consent}
            self.assertEqual(hotfix.hotfix_from_session(client, confirmed).status, 403)
            observe.assert_not_called()

            opened = hotfix.hotfix_from_session(actor, confirmed)
            self.assertEqual(opened.status, 202, opened.body)
            self.assertEqual(hotfix.hotfix_from_session(actor, confirmed).body, opened.body)
            self.assertEqual(hotfix.hotfix_from_session(actor, values).status, 409)
            self.assertEqual(hotfix.hotfix_from_session(actor, confirmed | {"key": "second hotfix"}).status, 409)

        number = cast(int, cast(dict[str, JsonValue], opened.body)["request"])
        emergency = records(self.env, MoveRequest).browse(number)
        self.assertTrue(self.product.releases_held)
        self.assertEqual(scheduled.stands, Stands.WAITING)
        self.assertEqual(check.stands, Stands.WORKING)
        self.assertFalse(scheduled["replaced_by_id"])
        self.assertFalse(scheduled.release_original)
        self.assertEqual(self.store.release_permission(str(scheduled.generation)), RELEASE_HELD)
        self.assertIn(number, [row.id for row in self.store.next_up()])
        scheduled.retry_at = False
        self.assertIsNone(self.store.take_up(scheduled.ids[0]))
        hotfix_attempt = self.store.take_up(number)
        if hotfix_attempt is None:
            raise AssertionError("The worker did not pick up the hotfix.")
        self.product.write({"label": "Checkout renamed", "releases_held": True})
        self.assertIsNone(self.store.release_permission(str(emergency.generation)))
        self.store.end(
            hotfix_attempt.attempt,
            Stands.DONE,
            {"outcome": Outcome.SWITCHED, "build": BASELINE, "data_set": "hotfix-data"},
            None,
            decided=Verdict.COMMITTED,
        )
        scheduled.retry_at = False
        self.assertIsNone(self.store.take_up(scheduled.ids[0]))
        self.assertEqual(scheduled.stands, Stands.WAITING)
        self.assertEqual(scheduled.error, RELEASE_HELD)
        self.product.write({"releases_held": False})
        self.product.write({"releases_held": True})
        self.assertEqual(self.store.release_permission(str(emergency.generation)), RELEASE_HOLD_CHANGED)
        self.assertEqual(self.store.release_permission(str(scheduled.generation)), RELEASE_HELD)

        live = source.model_copy(update={"build": BASELINE, "generation": emergency.generation, "data_set": "hotfix-data"})
        undo = self._reject_hotfix(emergency["release_review_id"], live)
        self.assertEqual(undo["rollback_of_id"], emergency)
        self.assertEqual(self.store.release_permission(str(undo.generation)), RELEASE_HELD)
        self.assertEqual(scheduled.stands, Stands.WAITING)
        self.assertIn(undo.id, [row.id for row in self.store.next_up()])
        self.assertIsNone(self.store.take_up(undo.ids[0]))
        self.assertEqual(undo.stands, Stands.WAITING)

    def test_a_rollback_counts_zero_false_and_blank_as_saved_but_allows_a_column_full_of_nulls_to_disappear(self) -> None:
        self.env.cr.execute(  # pyright: ignore[reportUnknownMemberType]
            "CREATE TABLE sample_quote AS SELECT 0 AS amount, false AS paid, '' AS note, NULL::text AS unused"
        )
        for before in (True, False):
            query = act.STORED_FIELDS.partition("\\gexec")[0].replace(":before", "TRUE" if before else "FALSE")
            self.env.cr.execute(query)  # pyright: ignore[reportUnknownMemberType]
            statements = [row[0] for row in self.env.cr.fetchall()]
            [sample] = [statement for statement in statements if "sample_quote" in statement]
            self.env.cr.execute(sample)  # pyright: ignore[reportUnknownMemberType]
            [result] = self.env.cr.fetchall()
            table = result[0] if before else json.loads(result[0])
            expected = {"amount", "paid", "note"} if before else {"amount", "paid", "note", "unused"}
            self.assertEqual(set(table[2]), expected)

    def test_recovery_failures_show_only_the_reason_the_worker_established(self) -> None:
        from launchplane.record import Reply as CommandReply
        from launchplane.steps import PREVIOUS_CHECK_PROBLEM, Command

        from ..models import latest_moves

        fixture = self._rollback_fixture()
        active = fixture.original
        model = records(self.env, MoveRequest)
        rollback = model.create(
            {
                "product": self.product.name,
                "product_id": self.product.id,
                "lane": "production",
                "work": Work.MOVE,
                "stands": Stands.FAILED,
                "build": fixture.target.build,
                "rollback_of_id": active.id,
                "rollback_to_id": fixture.target.id,
                "accepted_description": active["accepted_description"],
            }
        )
        review = active["release_review_id"]
        review.temporary_hotfix = True
        private_error = "Could not reach private-postgres.example for Customer Blue. Password: fixture-only."
        now = datetime.now(UTC)
        for failed in (rollback, active):
            for maintenance in (False, True):
                with self.subTest(rollback=failed == rollback, maintenance=maintenance):
                    failed.write({"stands": Stands.FAILED, "error": private_error, "answer": False})
                    line = progress(failed, active, now, maintenance)
                    self.assertIn("Reason unknown.", line)
                    if failed == rollback and not maintenance:
                        self.assertIn(f"Reason unknown. The {recovery.version(active)} is still live.", line)
                    self.assertNotIn("private-postgres", line)
                    self.assertNotIn("Customer Blue", line)
                    failed.write({"answer": {"outcome": Outcome.PUBLIC_CHECK_FAILED, "error": private_error}})
                    line = progress(failed, active, now, maintenance)
                    self.assertIn("failed the public check.", line)
                    self.assertIn(recovery.version(failed), line)
                    if failed == rollback and not maintenance:
                        self.assertTrue(line.endswith(f"{recovery.version(active)} is still live."))
                    self.assertNotIn("fixture-only", line)

        for failed in (rollback, active):
            failed.write({"error": FAILED_TO_REOPEN, "needs_operator": True, "answer": False})
            self.assertIn(
                f"{recovery.version(fixture.original if failed == rollback else fixture.target)} couldn't run on today's data.",
                progress(failed, active, None, True),
            )

        attempted = Asked(
            product=fixture.active.product, lane="production", work=Work.MOVE, build=str(fixture.target.build)
        ).attempted()
        rollback.error = (
            f"{attempted} stopped: The earlier build is missing installed addons: private_addon. "
            "Production was left as it was. Test and release a hotfix that keeps those addons' code."
        )
        line = progress(rollback, active, now, False)
        self.assertIn(f"{recovery.version(rollback)} is missing an installed add-on.", line)
        self.assertNotIn("private_addon", line)

        rollback.stands = Stands.WORKING
        attempt = records(self.env, AttemptRecord).create({"request_id": rollback.id})
        stop = Command(verb="stop", container="earlier-attempt-web")
        sent = self.store.about_to(attempt.ids[0], stop.line, stop)
        self.store.complete(attempt.ids[0], sent, CommandReply(made=True))
        kept = self.store.read(rollback.ids[0])
        if kept is None or not (history := kept.commands_said()):
            raise AssertionError("The resumed rollback needs its earlier command history.")
        rollback.write({"stands": Stands.FAILED, "error": str(rollback.error) + history})
        self.assertEqual(progress(rollback, active, now, False), line)

        rollback.write(
            {
                "answer": {"outcome": Outcome.NOT_UPDATED, "reopened_with_previous_problem": True},
                "error": private_error,
            }
        )
        line = progress(rollback, active, now, False)
        self.assertIn("earlier problem", line)
        self.assertNotIn("private-postgres", line)

        problem = PREVIOUS_CHECK_PROBLEM + private_error
        rollback.write({"stands": Stands.CANCELLED, "answer": {"earlier_problem": problem}, "error": problem})
        latest = latest_moves(self.env, self.product.ids, ["production"], outcomes_only=True)
        product_lane = (self.product.ids[0], "production")
        self.assertEqual(latest[product_lane], rollback)
        line = progress(rollback, active, now, False)
        self.assertIn("earlier problem", line)
        self.assertNotIn("private-postgres", line)

        director = self._director()
        actor = self.env(user=director.ids[0], su=False)
        with patch.object(moves, "request_host", return_value=None):
            visible = latest_moves(actor, self.product.ids, ["production"], outcomes_only=True)[product_lane]
            self.assertEqual(visible, rollback)
            self.assertFalse(visible["answer"])
            surface = request_problem("Check problem", visible)
            self.assertIn("earlier problem", surface.reason)
            self.assertNotIn("private-postgres", surface.reason)

        rollback.write(
            {
                "stands": Stands.WORKING,
                "needs_operator": True,
                "error": PREVIOUS_RESTART_EXHAUSTED,
                "cancel_asked_at": now.replace(tzinfo=None) - timedelta(seconds=5),
                "accepted_description": {"single_instance": True, "health_path": "/heartbeat"},
            }
        )
        records(self.env, AttemptRecord).create(
            {
                "request_id": rollback.id,
                "ended": "unfinished",
                "ended_at": now.replace(tzinfo=None),
            }
        )
        line = progress(rollback, active, None, True)
        self.assertTrue(line.endswith(f"{recovery.version(active)} couldn't restart."), line)
        self.assertNotIn("Trying", line)

        loss = "Version 42 would erase Quantity on Order records."
        records(self.env, EventRecord).create({"attempt_id": attempt.id, "did": CHECK_SAVED_FIELDS, "error": loss})
        rollback.write({"stands": Stands.FAILED, "error": private_error, "answer": {"outcome": Outcome.NOT_UPDATED}})
        line = progress(rollback, active, now, maintenance=False)
        self.assertIn(loss, line)
        self.assertNotIn("private-postgres", line)

    def test_refusing_a_hotfix_that_would_erase_data_keeps_start_hotfix_on_an_open_or_closed_site(self) -> None:
        original, reading = self._tested_hotfix(records(self.env, ReleaseReview).browse(self.number))
        actor = self.env(user=self._director().ids[0], su=False)
        name = str(self.product.name)
        values: dict[str, JsonValue] = {"product": name, "build": BASELINE, "reason": "Fix checkout.", "key": "restore"}
        with patch.object(hotfix, "observe", return_value=reading):
            reply = hotfix.hotfix_from_session(actor, values)
        self.assertEqual(reply.status, 202, reply.body)
        number = cast(int, cast(dict[str, JsonValue], reply.body)["request"])
        taken = self.store.take_up(number)
        if taken is None:
            self.fail("The hotfix did not start.")
        failed = records(self.env, MoveRequest).browse(number)
        self.store.release_recovery(str(failed.generation), original.container)
        problem = "Version 41 would erase Amount on Order records."
        self.store.note(taken.attempt, CHECK_SAVED_FIELDS, problem)
        self.store.end(taken.attempt, Stands.FAILED, {"outcome": Outcome.NOT_UPDATED}, problem, decided=Verdict.NONE)
        failed.invalidate_recordset()
        lane = cast(
            LaneRecovery, self.env["launchplane.lane"].new({"product_id": self.product.id, "product": name, "lane": "production"})
        )
        site = instance.web_address_of(name, "production")
        live = InstanceAnswer.model_validate(original.model_dump() | {"receives_visitors_for": site})
        tested = HotfixTarget(str(failed.build), "Restore checkout")
        for closed in (False, True):
            address = WebAddressJudged(
                web_address=site,
                product=name,
                lane="production",
                sends_to_container=instance.BACK_SOON if closed else original.container,
                answers=not closed,
                shows_back_soon_page=closed,
                maintenance_generation=str(failed.generation) if closed else None,
                error=None,
                says="",
                standing=Standing.ON_PURPOSE if closed else Standing.GOOD,
            )
            screen = self._production_recovery(lane, address, None if closed else live, tested=tested)
            self.assertEqual(screen.hotfix, tested)
            self.assertIn(problem, progress(screen.latest, screen.live, screen.confirmed, screen.maintenance))
            if closed:
                failed.write({"stands": Stands.WORKING, "error": FAILED_TO_REOPEN, "needs_operator": True, "answer": False})
                waiting = self._production_recovery(lane, address, tested=tested)
                self.assertEqual(waiting.hotfix, tested)
                self.assertIn(problem, progress(waiting.latest, waiting.live, waiting.confirmed, waiting.maintenance))

    def test_every_offline_recovery_failure_offers_an_action_or_a_next_step(self) -> None:
        fixture = self._rollback_fixture()
        model = records(self.env, MoveRequest)
        lane = cast(
            LaneRecovery,
            self.env["launchplane.lane"].new(
                {
                    "product_id": self.product.id,
                    "product": self.product.name,
                    "lane": "production",
                }
            ),
        )
        base = {
            "product_id": self.product.id,
            "product": self.product.name,
            "lane": "production",
            "work": Work.MOVE,
            "stands": Stands.FAILED,
            "accepted_description": fixture.original["accepted_description"],
        }
        rollback = model.create(
            base
            | {
                "build": fixture.target.build,
                "rollback_of_id": fixture.original.id,
                "rollback_to_id": fixture.target.id,
            }
        )
        review = fixture.original["release_review_id"]
        release = model.create(base | {"build": fixture.original.build, "release_review_id": review.id})
        now = datetime.now(UTC)
        for row in (rollback, release):
            records(self.env, AttemptRecord).create({"request_id": row.id, "ended": "failed", "ended_at": now.replace(tzinfo=None)})

        fix = HotfixTarget("fixture@sha256:" + "c" * 64, "Restore checkout")
        cases = (
            (Stands.FAILED, FAILED_TO_REOPEN, True, False),
            (Stands.FAILED, "Unexpected host error", True, False),
            (Stands.FAILED, "Unexpected host error", True, True),
            (Stands.FAILED, "Unexpected host error", False, False),
            (Stands.WORKING, FAILED_TO_REOPEN, True, False),
            (Stands.WORKING, "An earlier write could not be checked.", True, True),
        )
        for failed, temporary in ((rollback, False), (release, False), (release, True)):
            review.temporary_hotfix = temporary
            other = release if failed == rollback else rollback
            other.stands = Stands.REPLACED
            for stands, recorded, source, unverified_switch in cases:
                for has_route in (False, True):
                    for tested in (fix, HotfixTarget(str(failed.build), "Retry checkout"), None):
                        with self.subTest(
                            rollback=failed == rollback,
                            temporary=temporary,
                            recorded=recorded,
                            source=source,
                            tested=tested,
                            route=has_route,
                        ):
                            failed.write(
                                {
                                    "stands": stands,
                                    "release_original": "production" if source else False,
                                    "error": recorded,
                                    "release_verdict": Verdict.COMMITTED if unverified_switch else Verdict.NONE,
                                    "needs_operator": stands == Stands.WORKING,
                                    "waiting_for": "Director",
                                }
                            )
                            key = str(self.product.name), "production"
                            address = WebAddressJudged(
                                web_address=instance.web_address_of(*key),
                                product=key[0],
                                lane=key[1],
                                sends_to_container=instance.BACK_SOON,
                                answers=False,
                                shows_back_soon_page=True,
                                maintenance_generation=str(failed.generation) if has_route else None,
                                error=None,
                                says="",
                                standing=Standing.ON_PURPOSE,
                            )
                            screen = self._production_recovery(lane, address, tested=tested)
                            way_on = sites.recovery_values(screen)
                            self.assertTrue(screen.hotfix or screen.retry_label or way_on["site_details"] or way_on["site_requests"])
                            eligible = (
                                has_route
                                and source
                                and not unverified_switch
                                and (stands == Stands.FAILED or recorded == FAILED_TO_REOPEN)
                            )
                            self.assertEqual(screen.hotfix, tested if eligible else None)
                            if not screen.hotfix and not screen.retry_label:
                                if eligible and not tested:
                                    self.assertTrue(screen.open_testing)
                                    self.assertTrue(screen.maintenance_next_step)
                                else:
                                    self.assertEqual(bool(way_on["site_details"]), has_route)
                                    self.assertEqual(bool(way_on["site_requests"]), not has_route)

    def test_a_closed_site_offers_its_own_update_again_and_knows_if_it_was_approved(self) -> None:
        failed = self._rollback_fixture().original
        self.product.production_use = LIVE
        failed.write({"release_original": "source", "release_verdict": Verdict.NONE, "release_switch_sent": False})
        failed.record_end(Stands.FAILED, {"error": "The storage could not be read."})
        records(self.env, AttemptRecord).create({"request_id": failed.id, "ended": "failed", "ended_at": failed.ended_at})
        values = {"product_id": self.product.id, "product": self.product.name, "lane": "production"}
        lane = cast(LaneRecovery, self.env["launchplane.lane"].new(values))
        key = str(self.product.name), "production"
        address = WebAddressJudged(
            web_address=instance.web_address_of(*key),
            product=key[0],
            lane=key[1],
            sends_to_container=instance.BACK_SOON,
            answers=False,
            shows_back_soon_page=True,
            maintenance_generation=str(failed.generation),
            error=None,
            says="",
            standing=Standing.ON_PURPOSE,
        )
        same, other = HotfixTarget(str(failed.build), "update"), HotfixTarget(f"fixture@sha256:{'d' * 64}", "fix")
        review = failed["release_review_id"]
        for tested, buttons in ((same, (False, True)), (other, (True, False)), (None, (False, False))):
            for temporary, decision in ((False, "accept"), (False, "reject"), (True, False)):
                with self.subTest(tested=tested, temporary=temporary, decision=decision):
                    review.write({"temporary_hotfix": temporary, "decision": decision})
                    reading = self._production_recovery(lane, address, tested=tested)
                    shown = sites.recovery_values(reading)
                    self.assertEqual((shown["site_hotfix"], shown["site_hotfix_again"]), buttons)
                    self.assertEqual(reading.again, review.changes if tested == same else "")
                    self.assertEqual(reading.approved, decision == "accept")

    def test_a_queued_hotfix_supersedes_the_closed_lanes_old_action(self) -> None:
        fixture = self._rollback_fixture()
        failed, queued = fixture.target, fixture.original
        failed.write({"stands": Stands.FAILED, "release_original": "source", "release_verdict": Verdict.NONE})
        queued["release_review_id"].temporary_hotfix = True
        queued.write({"stands": Stands.WAITING, "release_original": failed.release_original, "release_verdict": False})
        self.assertEqual(maintenance_request(failed, queued), queued)
        self.assertFalse(can_park_held_release(queued))

    def test_offline_lane_follows_its_current_request_and_shows_a_next_step(self) -> None:
        fixture = self._rollback_fixture()
        model = records(self.env, MoveRequest)
        lane = cast(
            LaneRecovery,
            self.env["launchplane.lane"].new({"product_id": self.product.id, "product": self.product.name, "lane": "production"}),
        )
        base = {"product_id": self.product.id, "product": self.product.name, "lane": "production", "work": Work.MOVE}
        old = model.create(
            base
            | {
                "stands": Stands.FAILED,
                "build": fixture.target.build,
                "rollback_to_id": fixture.target.id,
                "rollback_of_id": fixture.original.id,
            }
        )
        ordinary = model.create(base | {"stands": Stands.WORKING, "build": fixture.original.build})
        now = datetime.now(UTC)

        def screen(owner: MoveRequest, route_known: bool = True) -> recovery.Recovery:
            key = str(self.product.name), "production"
            address = WebAddressJudged(
                web_address=instance.web_address_of(*key),
                product=key[0],
                lane=key[1],
                sends_to_container=instance.BACK_SOON,
                answers=False,
                shows_back_soon_page=True,
                maintenance_generation=str(owner.generation) if route_known else None,
                error=None,
                says="",
                standing=Standing.ON_PURPOSE,
            )
            return self._production_recovery(lane, address)

        ordinary_progress = screen(ordinary)
        self.assertEqual(ordinary_progress.latest, ordinary)
        self.assertNotIn("Rollback", progress(ordinary_progress.latest, ordinary_progress.live, None, True))
        old.stands = Stands.REPLACED
        ordinary.write(
            {
                "stands": Stands.WORKING,
                "error": FAILED_TO_REOPEN,
                "needs_operator": True,
                "cancel_asked_at": now.replace(tzinfo=None),
            }
        )
        self.assertEqual(sites.recovery_values(screen(ordinary))["site_details"], ordinary.id)
        unknown_owner = screen(ordinary, route_known=False)
        self.assertTrue(sites.recovery_values(unknown_owner)["site_requests"])
        self.assertTrue(unknown_owner.should_refresh)
        review = fixture.original["release_review_id"]
        review.temporary_hotfix = True
        ordinary.write({"stands": Stands.WORKING, "release_review_id": review.id, "error": RELEASE_HELD, "needs_operator": False})
        self.assertEqual(sites.recovery_values(screen(ordinary))["site_details"], ordinary.id)

    def _production_recovery(
        self,
        lane: LaneRecovery,
        address: WebAddressJudged,
        routed: InstanceAnswer | None = None,
        *,
        tested: HotfixTarget | None = None,
    ) -> recovery.Recovery:
        check = LaneCheck(
            Mock(in_maintenance=address.shows_back_soon_page, findings=[]),
            address,
            routed,
            datetime.now(UTC),
            serving=False,
            paused=False,
        )
        with (
            patch.object(recovery.inventory, "read_snapshot", return_value=None),
            patch.object(recovery, "observe", return_value=Observed(checks={(self.product.ids[0], "production"): check})),
            patch.object(recovery, "hotfix_target", return_value=tested),
        ):
            return lane._recovery()  # pyright: ignore[reportPrivateUsage]

    def test_rollback_is_offered_for_a_routed_site_that_is_down_and_never_shown_live(self) -> None:
        fixture = self._rollback_fixture()
        lane = cast(
            LaneRecovery,
            self.env["launchplane.lane"].new({"product_id": self.product.id, "product": self.product.name, "lane": "production"}),
        )
        key = str(self.product.name), "production"
        site = instance.web_address_of(*key)

        def screen(routed: InstanceAnswer | None, *, answers: bool | None) -> recovery.Recovery:
            address = WebAddressJudged(
                web_address=site,
                product=key[0],
                lane=key[1],
                sends_to_container=routed.container if routed else None,
                answers=answers,
                shows_back_soon_page=False,
                error="Production is unavailable.",
                says="",
                standing=Standing.UNREAD if answers is None else Standing.WRONG,
            )
            return self._production_recovery(lane, address, routed)

        for outage, answered in ((InstanceState.RUNNING, False), (InstanceState.STOPPED, None), (InstanceState.RESTARTING, None)):
            with self.subTest(outage=outage):
                down = fixture.active.model_dump() | {"state": outage, "receives_visitors_for": site}
                offered = screen(InstanceAnswer.model_validate(down), answers=answered)
                self.assertEqual(offered.rollback, fixture.target)
                self.assertEqual(offered.down, answered is False)
                self.assertIsNone(offered.confirmed)
        unclear_route = screen(None, answers=False)
        self.assertFalse(unclear_route.rollback)
        self.assertIsNone(unclear_route.confirmed)

    def test_try_again_names_the_version_and_allows_another_checked_recovery(self) -> None:
        fixture = self._rollback_fixture()
        self._sign_in(self._director())
        with patch.object(rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)):
            opened = self._post_rollback(fixture.original)
        self.assertEqual(opened.status_code, 202, opened.text)
        number = opened.json()["request"]
        row = records(self.env, MoveRequest).browse(number)
        taken = self.store.take_up(number)
        if taken is None:
            raise AssertionError("The rollback did not start.")
        self.store.release_recovery(str(row.generation), fixture.active.container)
        self.store.leave_open(taken.attempt, FAILED_TO_REOPEN, needs_operator=True)
        self.assertEqual(row.waiting_for, "Director")
        self.assertFalse(row.retry_at)

        def forward(env: api.Environment, operation: Operation, arguments: dict[str, JsonValue]) -> http.Response:
            reply = self._socket(env, operation, arguments, seconds=45)
            return moves.json_response(reply.body, HTTPStatus(reply.status))

        lanes = Mock()
        lanes.abandon.return_value = "The switch already happened."
        lanes.gate.return_value.verdict.return_value.verdict = Verdict.COMMITTED
        route = LaneRoute(
            LoadedRoute(instance.BACK_SOON, RouteStatus.ENABLED),
            WrittenRoute(instance.BACK_SOON, datetime.now(UTC), by=f"{row.generation} {taken.attempt}"),
        )
        proxy = lanes.read.return_value.proxy
        proxy.route_of.return_value = LaneRoute(None, None)
        with (
            patch.object(moves, "forward_operation", side_effect=forward),
            patch.object(moves, "execution", return_value=nullcontext((Mock(), self.store, lanes))),
        ):
            rejected = self.url_open(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                f"/requests/{number}/rollback/retry", data={"csrf_token": self.csrf_token()}
            )
            self.assertEqual(rejected.status_code, 409)
            self.assertFalse(row.cancel_asked_at)
            lanes.abandon.assert_not_called()
            proxy.route_of.return_value = route
            for action in ("retry", "retry", "cancel"):
                response = self.url_open(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                    f"/requests/{number}/rollback/{action}", data={"csrf_token": self.csrf_token()}
                )
                if action == "retry":
                    self.assertEqual(response.status_code, 202, response.text)
                    self.assertIn(recovery.version(fixture.original), response.json()["message"])
                else:
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(response.json()["code"], "cancel_too_late")
                    self.assertIn(recovery.version(fixture.original), response.json()["error"])
                next_attempt = self.store.take_up(number)
                if next_attempt is None:
                    raise AssertionError("The Director could not ask Launchplane to reopen the previous version.")
                self.store.leave_open(next_attempt.attempt, FAILED_TO_REOPEN, needs_operator=True)
                self.assertIsNone(self.store.take_up(number))

    def test_rollback_cancel_refuses_an_ordinary_production_request(self) -> None:
        fixture = self._rollback_fixture()
        self._sign_in(self._director())
        with patch.object(moves, "forward_operation") as forward:
            response = self.url_open(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                f"/requests/{fixture.original.id}/rollback/cancel", data={"csrf_token": self.csrf_token()}
            )
        forward.assert_not_called()
        self.assertEqual(response.status_code, 422)

    def _reject_hotfix(self, review: ReleaseReview, live: RunningInstance, *, reason: str = "Orders still fail.") -> MoveRequest:
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", side_effect=self._socket),
            patch.object(rollback, "read_production", return_value=rollback.ProductionReading(live, True)),
        ):
            rejected = self._post("reject", number=review.ids[0], reason=reason)
            self.assertEqual(rejected.status_code, 202, rejected.text)
            self.assertEqual((review.decision, review.reason, review["decided_by_id"]), ("reject", reason, self.client))
        return records(self.env, MoveRequest).browse(rejected.json()["request"])

    def _hotfix_with_followup(self) -> tuple[RollbackFixture, ReleaseReview, InvitationBackup]:
        fixture = self._rollback_fixture()
        director = self._director()
        original = fixture.original
        review: ReleaseReview = original["release_review_id"]
        review.write(
            {
                "decision": False,
                "decided_by_id": False,
                "decided_at": False,
                "temporary_hotfix": True,
                "changes": "Checkout is down",
                "asked_by_id": director.id,
            }
        )
        original.write({"asked_by_id": director.id})
        third = f"fixture@sha256:{'c' * 64}"
        proof = self._rollback_proof(fixture.active, third, "followup")
        testing = self._testing_request(third)
        testing.stands = Stands.DONE
        reading = replace(fixture.reading, proof=proof, testing=str(testing.generation))
        followup = release_reviews.publish_review(self.env, self.product, reading, "Ordinary fix", testing)
        return fixture, followup, proof

    def test_a_followup_switch_ends_the_hotfix_decision(self) -> None:
        fixture, followup, proof = self._hotfix_with_followup()
        review: ReleaseReview = fixture.original["release_review_id"]
        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            self._checked_release(followup, proof, "new-production")
            self.assertEqual(self._post("accept", number=review.ids[0]).status_code, 409)
            self.assertEqual(self._post("reject", number=review.ids[0], reason="Too late").status_code, 409)
        self.assertFalse(review.decision)

    def test_client_rejecting_a_hotfix_queues_the_earlier_accepted_build_without_another_director_decision(self) -> None:
        fixture, followup, _proof = self._hotfix_with_followup()
        original = fixture.original
        review: ReleaseReview = original["release_review_id"]
        self._sign_in(self.client)
        for asked in (followup, review):
            self.assertIn(str(asked.changes), self._record(asked.ids[0])["told"])
        row = self._reject_hotfix(review, fixture.active)
        self.assertEqual((row.build, row["rollback_to_id"], row["rollback_of_id"]), (fixture.target.build, fixture.target, original))
        self.assertIsNone(self.store.release_permission(str(row.generation)))
        self.assertIsNotNone(self.store.release_permission(str(original.generation)))
        accepted = self.store.accepted_release(str(row.generation))
        if accepted is None or not isinstance(accepted.invitation, RollbackProof):
            raise AssertionError("The rollback did not retain the earlier production receipt.")
        lanes = BedLanes(Mock(), Mock(), self.store)
        with patch.object(lanes, "testing_for_invitation", side_effect=Stopped("Testing serves another build.")) as testing:
            backup = Mock()
            proof = lanes.require_release_start(accepted, fixture.active, str(row.generation), backup)
        self.assertEqual(proof.build, fixture.target.build)
        backup.assert_called_once()
        testing.assert_not_called()

        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The worker did not take the rollback.")
        reason = "The earlier build is missing installed addons: later_addon. Test and release a hotfix that keeps its code."
        self.store.end(taken.attempt, Stands.FAILED, None, reason, decided=Verdict.NONE)
        row.invalidate_recordset()
        review.invalidate_recordset()
        failed = cast(dict[str, JsonValue], rollback.rollback_reply(row).body)
        self.assertEqual((review.decision, failed["stands"], failed["next_actor"]), ("reject", Stands.FAILED, "Director"))
        self.assertIn("later_addon", str(failed["error"]))
        self.assertEqual(fixture.original.stands, Stands.DONE)

    def test_hotfix_rejection_is_saved_when_no_earlier_release_can_return(self) -> None:
        fixture, _followup, _proof = self._hotfix_with_followup()
        fixture.target.stands = Stands.REPLACED
        fixture.target["release_review_id"].write({"baseline_id": False})
        original = fixture.original
        review = original["release_review_id"]
        number = review.ids[0]
        self._sign_in(self.client)
        with (
            patch.object(release_reviews, "call_operation", side_effect=self._socket),
            patch.object(rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)),
        ):
            window = self._window("reject", number)
            reason = "Orders still fail."
            answer = self._post("reject", number=number, reason=reason)
            self.assertEqual(answer.status_code, 200, answer.text)
            self.assertEqual((review.decision, review.reason, review["decided_by_id"]), ("reject", reason, self.client))
            decided_at = review["decided_at"]
            self.assertTrue(decided_at)
            self.assertEqual((answer.json()["request"], answer.json()["next_actor"]), (None, "Director"))
            self.assertFalse(records(self.env, MoveRequest).search([("rollback_of_id", "=", original.id)]))
            self.assertEqual(original.stands, Stands.DONE)
            self.assertIn("stays live", window["means"])
            repeated = self._post("reject", number=number, reason=reason)
            self.assertEqual(repeated.status_code, 200, repeated.text)
            self.assertEqual(self._record(number)["said"], reason)
            self.assertEqual(review["decided_at"], decided_at)
            notices = self.env["mail.notification"].search(
                [
                    ("res_partner_id", "=", original["asked_by_id"]["partner_id"].id),
                    ("mail_message_id.model", "=", "launchplane.request"),
                    ("mail_message_id.res_id", "=", original.id),
                    ("notification_type", "=", "inbox"),
                ]
            )
            self.assertEqual(len(notices), 1)
            self.assertIn(reason, str(notices["mail_message_id"]["body"]))

    def test_client_can_repeat_the_same_hotfix_rejection_after_rollback_stopped_before_switching(self) -> None:
        fixture = self._rollback_fixture()
        director = self._director()
        review: ReleaseReview = fixture.original["release_review_id"]
        review.write({"decision": False, "temporary_hotfix": True, "asked_by_id": director.id})
        fixture.original.write({"asked_by_id": director.id})
        reason = ("Orders still fail.\nCheckout shows an error. " * release_reviews.REVIEW_LIMIT)[: release_reviews.REVIEW_LIMIT]
        first = self._reject_hotfix(review, fixture.active, reason=reason)
        decided_at = review["decided_at"]
        taken = self.store.take_up(first.ids[0])
        if taken is None:
            raise AssertionError("The rollback worker did not take the request.")
        self.store.end(taken.attempt, Stands.FAILED, None, "The PBS backup task failed.", decided=Verdict.NONE)
        records(self.env, MoveRequest).create(
            {
                "product": first.product,
                "product_id": self.product.id,
                "lane": "production",
                "work": Work.MOVE,
                "build": fixture.target.build,
                "rollback_of_id": fixture.original.id,
                "rollback_to_id": fixture.target.id,
                "asked_by_id": director.id,
                "stands": Stands.CANCELLED,
            }
        )
        self.assertTrue(self._record(review.ids[0])["can_retry"])
        with (
            patch.object(release_reviews, "call_operation", self._socket),
            patch.object(rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)),
        ):
            answer = self._post("reject", number=review.ids[0], reason=reason.replace("\n", "\r\n"))
            self.assertEqual(answer.status_code, 202, answer.text)
            second = records(self.env, MoveRequest).browse(answer.json()["request"])
            self.assertNotEqual(second, first)
            self.assertEqual((second["rollback_to_id"], second["rollback_of_id"]), (fixture.target, fixture.original))
            self.assertEqual((review.decision, review["decided_at"]), ("reject", decided_at))
            replay = self._post("reject", number=review.ids[0], reason=reason.replace("\n", "\r\n"))
            self.assertEqual(replay.json()["request"], second.id)
            self.assertEqual(review.reason, reason)
            second.write({"stands": Stands.CANCELLED, "release_verdict": Verdict.NONE})
            cancelled = self._post("reject", number=review.ids[0], reason=reason)
            self.assertEqual(cancelled.json()["request"], second.id)
            second.write(
                {"stands": Stands.FAILED, "release_verdict": Verdict.NONE, "cancel_asked_at": datetime.now(UTC).replace(tzinfo=None)}
            )
            self.assertFalse(rollback.can_retry_rejection(review, self.client.ids[0]))
            second.write({"cancel_asked_at": False, "release_switch_sent": True})
            after_switch = self._post("reject", number=review.ids[0], reason=reason.replace("\n", "\r\n"))
            self.assertEqual(after_switch.json()["request"], second.id)
        self.assertFalse(self._record(review.ids[0])["can_retry"])

    def test_second_hotfix_can_follow_an_unreviewed_one_and_keeps_the_accepted_fallback(self) -> None:
        fixture = self._rollback_fixture()
        director = self._director()
        first = fixture.original
        review: ReleaseReview = first["release_review_id"]
        review.write({"decision": False, "temporary_hotfix": True, "asked_by_id": director.id})
        first.write({"asked_by_id": director.id})
        third = f"fixture@sha256:{'c' * 64}"
        proof = self._rollback_proof(fixture.active, third, "second-hotfix")
        testing = self._testing_request(third, requested=False)
        testing.stands = Stands.DONE
        reading = replace(fixture.reading, proof=proof, testing=str(testing.generation))
        actor = self.env(user=director.ids[0], su=False)
        values: dict[str, JsonValue] = {
            "product": str(self.product.name),
            "build": third,
            "reason": "The first repair did not restore checkout.",
            "key": "second",
        }
        with (
            patch.object(hotfix, "observe", return_value=reading),
        ):
            opened = hotfix.hotfix_from_session(actor, values)
        self.assertEqual(opened.status, 202, opened.body)
        if not isinstance(opened.body, dict):
            raise AssertionError("No second hotfix receipt.")
        number = opened.body["request"]
        if type(number) is not int:
            raise AssertionError("The hotfix receipt must name the request.")
        row = records(self.env, MoveRequest).browse(number)
        row.write(
            {
                "stands": Stands.DONE,
                "release_verdict": Verdict.COMMITTED,
                "answer": {"outcome": Outcome.SWITCHED, "build": third, "data_set": "latest"},
            }
        )
        self.assertEqual(self.store.rollback_target(row), fixture.target)
        self.assertFalse(review._is_current())  # pyright: ignore[reportPrivateUsage]

    def test_a_rejected_hotfix_never_goes_back_to_a_build_its_replaced_request_failed_with(self) -> None:
        fixture = self._rollback_fixture()
        replaced = fixture.original
        replaced.stands = Stands.REPLACED
        self.assertEqual(self.store.checked_acceptance(replaced), fixture.target)
        earlier_build = str(fixture.target.build)
        with cast(TestCase, self).assertRaisesRegex(Refused, escape(KEEPS_HOTFIX)):
            self.store.checked_acceptance(replaced, missing_acceptance=KEEPS_HOTFIX, leaving=earlier_build)
        replaced.write({"build": earlier_build, "settings_source_id": fixture.target.id})
        with cast(TestCase, self).assertRaisesRegex(Refused, escape(KEEPS_HOTFIX)):
            self.store.checked_acceptance(replaced, missing_acceptance=KEEPS_HOTFIX, leaving="another build")

    def _first_live_rollback_fixture(self, director: models.BaseModel) -> RollbackFixture:
        fixture = self._rollback_fixture()
        fixture.target["release_review_id"].write({"production_use": PRELAUNCH, "decided_by_id": director.id})
        fixture.target.write({"asked_by_id": director.id})
        fixture.original["release_review_id"].write({"production_use": FIRST_LIVE_RELEASE})
        return fixture

    def test_rollback_refuses_prelaunch_standing_acceptance_outside_prelaunch(self) -> None:
        director = self._director()
        fixture = self._first_live_rollback_fixture(director)
        actor = self.env(user=director.ids[0], su=False)
        for production_use in (FIRST_LIVE_RELEASE, LIVE):
            self.product.sudo().write({"production_use": production_use})
            with patch.object(
                rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)
            ) as production:
                result = rollback.rollback_from_session(actor, self._rollback_args(fixture.original))
            self.assertEqual(result.status, 409, result.body)
            self.assertIn(NO_EARLIER_ACCEPTANCE, str(result.body))
            production.assert_not_called()
            self.assertFalse(records(self.env, MoveRequest).search([("rollback_of_id", "=", fixture.original.id)]))

    def _queue_prelaunch_rollback(self, fixture: RollbackFixture, actor: api.Environment) -> MoveRequest:
        self.product.sudo().write({"production_use": PRELAUNCH})
        fixture.original["release_review_id"].write({"production_use": PRELAUNCH, "decided_by_id": actor.uid})
        fixture.original.write({"asked_by_id": actor.uid})
        with patch.object(rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)):
            result = rollback.rollback_from_session(actor, self._rollback_args(fixture.original))
        self.assertEqual(result.status, 202, result.body)
        number = result.body.get("request") if isinstance(result.body, dict) else None
        if type(number) is not int:
            raise AssertionError("No rollback request was queued.")
        row = records(self.env, MoveRequest).browse(number)
        self.assertEqual(row["rollback_to_id"], fixture.target)
        self.assertIsNone(self.store.release_permission(str(row.generation)))
        return row

    def test_a_queued_prelaunch_fallback_loses_permission_when_the_product_is_live(self) -> None:
        director = self._director()
        fixture = self._first_live_rollback_fixture(director)
        row = self._queue_prelaunch_rollback(fixture, self.env(user=director.ids[0], su=False))
        self.product.sudo().write({"production_use": LIVE})
        self.assertEqual(self.store.release_permission(str(row.generation)), NO_EARLIER_ACCEPTANCE)
        self.assertIsNotNone(self.store.accepted_release(str(row.generation)))

    def test_hotfix_and_rollback_refuse_a_historical_prelaunch_fallback(self) -> None:
        director = self._director()
        fixture = self._first_live_rollback_fixture(director)
        actor = self.env(user=director.ids[0], su=False)
        row = self._queue_prelaunch_rollback(fixture, actor)
        self._finish_production(row, data_set="first-fallback")
        self.product.sudo().write({"production_use": LIVE})
        serving = fixture.active.model_copy(update={"build": row.build, "generation": row.generation, "data_set": "first-fallback"})
        proof = self._rollback_proof(serving, str(fixture.original.build), "second-live")
        testing = self._testing_request(proof.build, requested=False)
        testing.stands = Stands.DONE
        reading = replace(
            fixture.reading,
            proof=proof,
            testing=str(testing.generation),
            baseline=str(row.build),
            original=str(row.generation),
        )
        with (
            patch.object(hotfix, "observe", return_value=reading),
        ):
            refused = hotfix.hotfix_from_session(
                actor,
                {"product": str(self.product.name), "build": proof.build, "reason": "Restore search", "key": "prelaunch-fallback"},
            )
        self.assertEqual(refused.status, 409, refused.body)
        self.assertFalse(
            records(self.env, ReleaseReview).search([("product_id", "=", self.product.id), ("temporary_hotfix", "=", True)])
        )

        later = release_reviews.publish_review(self.env, self.product, reading, "Another live release")
        later_release = self._checked_release(later, proof, "second-live")
        with cast(TestCase, self).assertRaisesRegex(Refused, escape(NO_EARLIER_ACCEPTANCE)):
            self.store.rollback_target(later_release)

    def test_declining_go_live_does_not_reject_an_internal_prelaunch_release(self) -> None:
        self.product.sudo().write({"production_use": PRELAUNCH})
        self._director()
        records(self.env, ReleaseReview).browse(self.number).write({"production_use": FIRST_LIVE_RELEASE, "decision": "reject"})
        release = self._queue_prelaunch_release()
        self.assertIsNone(self.store.release_permission(str(release.generation)))

    def test_rollback_uses_the_historical_acceptance_and_supersedes_only_on_success(self) -> None:
        fixture = self._rollback_fixture()
        fixture.target["accepted_description"] = ODOO_DESCRIPTION | {"odoo": ODOO_DESCRIPTION["odoo"] | {"website_path": "/old"}}
        director = self._director()
        self._sign_in(director)

        displaced = fixture.active.model_copy(update={"generation": "displaced"})
        with patch.object(rollback, "read_production", return_value=rollback.ProductionReading(displaced, True)) as live:
            stale = self._post_rollback(fixture.original)
            self.assertEqual(stale.status_code, 409, stale.text)
            self.assertEqual(stale.json()["next_actor"], "Director")
            live.return_value = rollback.ProductionReading(fixture.active, True)
            result = self._post_rollback(fixture.original)
            self.assertEqual(result.status_code, 202, result.text)
            number = result.json()["request"]
            request = records(self.env, MoveRequest).browse(number)
            self.assertEqual(request["asked_by_id"], director)
            request.write({"asked_by_id": self.client.id})
            self.assertTrue(self.store.release_permission(str(request.generation)))
            request.write({"asked_by_id": director.id})
            director_setting = self.env["ir.config_parameter"].search([("key", "=", "launchplane.production_admin")])
            director_setting.write({"value": str(self.client.id)})
            self.assertIsNotNone(self.store.accepted_release(str(request.generation)))
            self.assertTrue(self.store.release_permission(str(request.generation)))
            director_setting.write({"value": str(director.id)})
            self.product.with_user(director).write({"production_use": FIRST_LIVE_RELEASE})
            self.assertTrue(self.store.release_permission(str(request.generation)))
            self.product.with_user(director).write({"production_use": LIVE})
            self.assertIsNone(self.store.release_permission(str(request.generation)))
            accepted = self.store.accepted_release(str(request.generation))
            if accepted is None:
                raise AssertionError("The worker cannot resolve the rollback.")
            self.assertIsInstance(accepted.invitation, RollbackProof)
            self.assertEqual(accepted.invitation.build, fixture.target.build)
            self.assertEqual(accepted.baseline_generation, fixture.original.generation)
            self.assertEqual(accepted.review_id, fixture.target["release_review_id"].id)
            lanes = object.__new__(BedLanes)
            lanes.store = self.store
            check = Mock()
            self.assertEqual(
                lanes.require_release_start(accepted, fixture.active, str(request.generation), check), accepted.invitation
            )
            check.assert_called_once()
            with cast(TestCase, self).assertRaises(Stopped):
                lanes.require_release_start(
                    accepted, fixture.active.model_copy(update={"generation": "another"}), str(request.generation), check
                )
            check.assert_called_once()
            self.assertEqual(request["release_client_id"], self.product["client_id"])
            request.with_user(self.client).check_access("read")
            self.assertIsNone(self.store.release_permission(str(request.generation)))
            actor = self.env(user=director.ids[0], su=False)
            args = self._rollback_args(fixture.original)
            replayed = rollback.rollback_from_session(actor, args)
            if not isinstance(replayed.body, dict):
                raise AssertionError(replayed.body)
            self.assertEqual(replayed.body.get("request"), number)
            self.assertTrue(cancellation_permission(actor, request))
            self.assertFalse(cancellation_permission(actor, request, director_session=True))
            cancel = Call(
                operation="cancel",
                user=director.ids[0],
                context={},
                arguments={"number": number},
                bearer=reader_key(self.env, director.ids[0]),
            )
            self.assertEqual(perform_for_actor(actor, cancel).status, 403)
            review: ReleaseReview = fixture.original["release_review_id"]
            self.assertFalse(review._superseded())  # pyright: ignore[reportPrivateUsage]
            taken = self.store.take_up(number)
            if taken is None:
                raise AssertionError("The worker could not take the rollback.")
            self.store.end(
                taken.attempt,
                Stands.DONE,
                {
                    "outcome": Outcome.SWITCHED,
                    "build": BUILD,
                    "data_set": fixture.active.data_set,
                },
                None,
                decided=Verdict.COMMITTED,
            )
            request.invalidate_recordset()
            self.assertTrue(review._superseded())  # pyright: ignore[reportPrivateUsage]
            self.assertIn("superseded", self.store.release_permission(str(fixture.original.generation)) or "")
            self.assertEqual(rollback.rollback_from_session(actor, args).status, 409)
            live.return_value = rollback.ProductionReading(
                fixture.active.model_copy(update={"generation": request.generation, "build": BUILD}), True
            )
            self.assertEqual(rollback.rollback_from_session(actor, args).status, 200)
            self.assertEqual(rollback.rollback_from_session(actor, args | {"key": "another-key"}).status, 200)
            live.return_value = rollback.ProductionReading(live.return_value.active, False)
            self.assertEqual(rollback.rollback_from_session(actor, args).status, 409)
            source = fixture.active.model_copy(update={"generation": request.generation, "build": BUILD})
            proof = self._rollback_proof(source, BASELINE, "re-request")
            intent = self._testing_request(BASELINE)
            intent.stands = Stands.DONE
            reading = replace(
                fixture.reading, proof=proof, testing=str(intent.generation), baseline=BUILD, original=str(request.generation)
            )
            new_review = release_reviews.publish_review(self.env, self.product, reading, "Request again", intent)
            self.assertNotEqual(new_review, review)
            self.assertFalse(new_review.decision)

        self._sign_in(self.client)
        with patch.object(release_reviews, "call_operation", self._socket):
            rejected = self._post("reject", number=new_review.ids[0], reason="Keep the restored build")
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(new_review.decision, "reject")
        self.assertEqual(review.decision, "accept")

    def _undo(self, fixture: RollbackFixture, serving: MoveRequest, director: models.BaseModel) -> MoveRequest:
        active = fixture.active.model_copy(update={"generation": serving.generation})
        with patch.object(rollback, "read_production", return_value=rollback.ProductionReading(active, checked=True)):
            admitted = rollback.rollback_from_session(self.env(user=director.ids[0], su=False), self._rollback_args(serving))
        self.assertEqual(admitted.status, 202, admitted.body)
        return records(self.env, MoveRequest).search([("rollback_of_id", "=", serving.id)]).ensure_one()

    def _check_new_review(self, fixture: RollbackFixture, undo: MoveRequest) -> None:
        fixture.original.ended_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        source = fixture.active.model_copy(update={"generation": undo.generation, "build": undo.build})
        proof = self._rollback_proof(source, BASELINE, "asked-again")
        again = self._testing_request(BASELINE)
        self._finish_testing(again, replace(fixture.reading, proof=proof, baseline=BUILD, original=str(undo.generation)))
        opened = records(self.env, ReleaseReview).browse(again["answer"]["release_review"]["review"])
        self.assertNotEqual(opened, fixture.original["release_review_id"])
        self.assertEqual((opened.build, opened.decision, opened["client_id"]), (BASELINE, False, self.product["client_id"]))
        self.assertIsNone(opened._refusal(accepting=True))  # pyright: ignore[reportPrivateUsage]

    def test_undoing_settings_changes_ends_the_acceptance_of_their_build(self) -> None:
        self.product["description"] = ODOO_DESCRIPTION | {"odoo": ODOO_DESCRIPTION["odoo"] | {"production_secrets": ["account"]}}
        fixture = self._rollback_fixture()
        review: ReleaseReview = fixture.original["release_review_id"]
        director = self._director()
        serving = fixture.original
        for version in ("first", "second"):
            changed = self.store.admit_private_settings(
                str(self.product.name), serving.ids[0], version, f"{version}-settings", director.ids[0], key="odoo_bundle"
            )
            serving = records(self.env, MoveRequest).browse(changed.id)
            self._finish_production(serving, data_set="changed-data")
        undo = self._undo(fixture, serving, director)
        self.assertFalse(review._superseded())  # pyright: ignore[reportPrivateUsage]
        self._finish_production(undo, data_set="changed-data")
        self.assertTrue(review._superseded())  # pyright: ignore[reportPrivateUsage]
        self._check_new_review(fixture, undo)

    def _fail_after_switching(self, undo: MoveRequest, outcome: Outcome) -> None:
        taken = self.store.take_up(undo.ids[0])
        if taken is None:
            self.fail("The rollback did not start.")
        answer = {"outcome": outcome, "build": undo.build, "data_set": "changed-data"}
        self.store.end(taken.attempt, Stands.FAILED, answer, "Stopped", decided=Verdict.COMMITTED)

    def test_an_undone_build_needs_a_new_decision_while_the_rollbacks_jobs_are_off(self) -> None:
        fixture = self._rollback_fixture()
        undo = self._undo(fixture, fixture.original, self._director())
        self._fail_after_switching(undo, Outcome.BACKGROUND_SERVICE_FAILED)
        self._check_new_review(fixture, undo)

    def test_a_rollback_that_failed_in_public_keeps_the_acceptance_of_the_build_put_back(self) -> None:
        fixture = self._rollback_fixture()
        self._fail_after_switching(self._undo(fixture, fixture.original, self._director()), Outcome.PUBLIC_CHECK_FAILED)
        self.assertFalse(fixture.original["release_review_id"]._superseded())

    def test_reassigned_client_blocks_a_rollback_but_not_its_cleanup(self) -> None:
        fixture = self._rollback_fixture()
        director = self._director()
        with patch.object(rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)):
            rollback.admit_rollback(self.env, str(self.product.name), fixture.original.ids[0], "repair", director.ids[0])
        row = records(self.env, MoveRequest).search([("rollback_of_id", "=", fixture.original.id)])
        taken = self.store.take_up(row.ids[0])
        if taken is None:
            raise AssertionError("The rollback worker did not take the request.")
        generation = str(row.generation)
        self.assertIsNone(self.store.release_permission(generation))
        self.product["client_id"] = self.other["partner_id"]
        self.assertEqual(self.store.release_permission(generation), NO_EARLIER_ACCEPTANCE)
        lanes = BedLanes(Mock(), Mock(), self.store)
        storage = Mock()
        storage.open.return_value = nullcontext(Mock())
        with (
            patch.object(ProductionStorage, "for_product", return_value=storage),
            patch.object(self_move.Lanes, "clean_up", return_value=[]) as cleanup,
        ):
            self.assertEqual(lanes.clean_up(str(self.product.name), "production", generation, taken.attempt, logins=True), [])
        cleanup.assert_called_once()

    def test_rollback_stops_and_names_the_director_when_the_earlier_build_fails_on_current_data(self) -> None:
        fixture = self._rollback_fixture()
        with cast(TestCase, self).assertRaisesRegex(Refused, escape(NO_EARLIER_ACCEPTANCE)):
            self.store.rollback_target(fixture.target)
        actor = self.env(user=self._director().ids[0], su=False)
        values = self._rollback_args(fixture.original)
        with patch.object(rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)) as live:
            admitted = rollback.rollback_from_session(actor, values)
            self.assertEqual(admitted.status, 202)
            number = cast(int, cast(dict[str, JsonValue], admitted.body)["request"])
            taken = self.store.take_up(number)
            if taken is None:
                raise AssertionError("The worker could not take the rollback.")
            current_container = fixture.active.container
            request = records(self.env, MoveRequest).browse(number)
            request.release_original = current_container
            self.store.end(
                taken.attempt,
                Stands.FAILED,
                {"outcome": Outcome.NOT_UPDATED, "container_receiving_visitors": current_container, "error": NOT_FINISHED},
                NOT_FINISHED,
                decided=Verdict.NONE,
            )
            request.invalidate_recordset()
            self.assertFalse(request.next_actor)
            replacement: MoveRequest = request["replaced_by_id"]
            pending = rollback.rollback_from_session(actor, values)
            self.assertEqual(pending.status, 202)
            self.assertEqual(cast(dict[str, JsonValue], pending.body).get("request"), replacement.id)
            self.assertNotEqual(cast(dict[str, JsonValue], pending.body).get("next_actor"), "Director")
            taken = self.store.take_up(replacement.ids[0])
            if taken is None:
                raise AssertionError("The worker could not retry the rollback.")
            error = "The earlier build failed its check on the current data."
            self.store.end(
                taken.attempt,
                Stands.FAILED,
                {"outcome": Outcome.CHECK_FAILED, "container_receiving_visitors": current_container},
                error,
                decided=Verdict.NONE,
            )
            reads = live.call_count
            failed = rollback.rollback_from_session(actor, values)
            self.assertEqual(failed.status, 200)
            body = cast(dict[str, JsonValue], failed.body)
            self.assertEqual(body.get("request"), replacement.id)
            self.assertEqual(body.get("stands"), Stands.FAILED)
            self.assertEqual(body.get("next_actor"), "Director")
            self.assertEqual(body.get("error"), error)
            self.assertEqual(live.call_count, reads)
            review: ReleaseReview = fixture.original["release_review_id"]
            self.assertFalse(review._superseded())  # pyright: ignore[reportPrivateUsage]

    def test_rollback_keeps_production_size_and_rebinds_old_waiting_requests(self) -> None:
        fixture = self._rollback_fixture()
        actor = self.env(user=self._director().ids[0], su=False)
        with patch.object(Host, "prepared") as prepared:
            prepared.return_value.name = "fixture-testing"
            prepared.return_value.address = "tcp://fixture-testing.example:2376"
            testing = self.env["launchplane.host"].create({"name": prepared.return_value.name})
            prepared.return_value.name = "fixture-production"
            prepared.return_value.address = "tcp://fixture-production.example:2376"
            production = self.env["launchplane.host"].create({"name": prepared.return_value.name})
        size = {"cpu_millis": 2000, "memory_mib": 4096}
        fixture.original["lane_id"].write({"host_id": production.id, "settings": {SIZE_SETTING: size}})
        reading = rollback.ProductionReading(fixture.active, True, production.ids[0])
        with patch.object(rollback, "read_production", return_value=reading):
            reply = rollback.rollback_from_session(actor, self._rollback_args(fixture.original))
        self.assertEqual(reply.status, 202, reply.body)
        row = records(self.env, MoveRequest).browse(cast(int, cast(dict[str, JsonValue], reply.body)["request"]))
        accepted = self.store.accepted_release(str(row.generation))
        if accepted is None or accepted.description.sizing is None:
            raise AssertionError("The rollback needs the current production lane size.")
        self.assertEqual(accepted.description.sizing.model_dump(), size)
        path = Path(__file__).resolve().parents[1] / "upgrades/20.0.1.34.0/post-rollback-hosts.py"
        migrate = run_path(str(path))["migrate"]
        row["host_id"] = testing
        row.flush_recordset()
        migrate(self.env.cr, "")
        row.invalidate_recordset()
        self.assertEqual(row["host_id"], production)
        row.write({"stands": Stands.WORKING, "host_id": testing.id})
        active_attempt = records(self.env, AttemptRecord).create({"request_id": row.id})
        active_attempt.flush_recordset()
        row.flush_recordset()
        migrate(self.env.cr, "")
        row.invalidate_recordset()
        self.assertEqual(row["host_id"], testing)

    def test_rollback_reads_the_production_attachment_directly(self) -> None:
        fixture = self._rollback_fixture()
        lane = LaneReading(
            str(self.product.name),
            "production",
            LaneRoute(
                LoadedRoute(fixture.active.container, RouteStatus.ENABLED),
                WrittenRoute(fixture.active.container, datetime.now(UTC)),
            ),
            instances=(fixture.active,),
        )
        source = Mock()
        source.attached.id = 42
        production = source.attached.connect.return_value
        read = Mock(web_address_failures={lane.web_address: None})
        read.lane.return_value = lane
        with (
            patch.object(ProductionStorage, "for_registration", return_value=source),
            patch.object(rollback.Lanes, "read", return_value=read) as observe,
        ):
            reading = rollback.read_production(self.env, self.product, public=True)
        self.assertEqual(reading.active, fixture.active)
        self.assertTrue(reading.checked)
        self.assertEqual(reading.host_id, source.attached.id)
        source.attached.connect.assert_called_once_with(process_secrets, reading=True)
        self.assertEqual(observe.call_args.args[0].lane, (self.product.name, "production"))
        production.read_secrets.assert_called_once()

    def test_rollback_ignores_testing_state_and_expired_publication(self) -> None:
        fixture = self._rollback_fixture()
        actor = self.env(user=self._director().ids[0], su=False)
        lane = self.env["launchplane.lane.registration"].create({"product_id": self.product.id, "name": "testing"})
        model = records(self.env, MoveRequest)
        fixture.target.run = "224"
        for state in ("stopped", "other build", "busy", "held", "expired manifest"):
            with self.subTest(state=state):
                testing = model.browse()
                if state == "busy":
                    testing = self._testing_request(BASELINE, refresh=True)
                    testing.stands = Stands.WORKING
                if state == "held":
                    lane.write({"hold_since": datetime.now(UTC).replace(tzinfo=None), "hold_by_id": actor.uid})
                with (
                    patch.object(rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)),
                    patch.object(BedLanes, "testing_for_invitation", side_effect=Stopped(f"Testing is {state}.")) as testing_check,
                    patch.object(git_host, "published_build", side_effect=git_host.GitHostError("The manifest expired.")) as publish,
                ):
                    reply = rollback.rollback_from_session(actor, self._rollback_args(fixture.original) | {"key": state})
                    self.assertEqual(reply.status, 202, reply.body)
                    body = cast(dict[str, JsonValue], reply.body)
                    row = model.browse(cast(int, body["request"]))
                    self.assertEqual(row["rollback_to_id"], fixture.target)
                    self.assertEqual(row.build, fixture.target.build)
                    proof = self.store.accepted_release(str(row.generation))
                    if proof is None:
                        raise AssertionError("The rollback did not reach the worker.")
                    backup = Mock()
                    worker = BedLanes(Mock(), Mock(), self.store)
                    self.assertEqual(
                        worker.require_release_start(proof, fixture.active, str(row.generation), backup), proof.invitation
                    )
                    backup.assert_called_once()
                    publish.assert_not_called()
                    testing_check.assert_not_called()
                row.record_end(Stands.CANCELLED)
                if testing:
                    testing.record_end(Stands.CANCELLED)
                if state == "held":
                    lane.write({"hold_since": False, "hold_by_id": False})

    def test_rollback_keeps_the_release_hold_and_production_lane_turn(self) -> None:
        fixture = self._rollback_fixture()
        actor = self.env(user=self._director().ids[0], su=False)
        values = self._rollback_args(fixture.original)
        with patch.object(rollback, "read_production", return_value=rollback.ProductionReading(fixture.active, True)):
            self.product.write({"releases_held": True})
            self.assertEqual(rollback.rollback_from_session(actor, values).status, 409)
            self.product.write({"releases_held": False})
            with patch.object(rollback, "try_lane_turn", return_value=False):
                self.assertEqual(rollback.rollback_from_session(actor, values).status, 409)
        self.assertFalse(records(self.env, MoveRequest).search([("rollback_of_id", "=", fixture.original.id)]))

    def test_rollback_refuses_non_directors_and_bearers(self) -> None:
        fixture = self._rollback_fixture()
        director = self._director()
        actor = self.env(user=director.ids[0], su=False)
        values = self._rollback_args(fixture.original)
        with patch.object(rollback, "read_production") as production:
            self.assertEqual(rollback.rollback_from_session(self.env(user=self.client.ids[0], su=False), values).status, 403)
            self.assertEqual(rollback.rollback_from_session(self.env, values).status, 403)
            call = Call(
                operation="rollback",
                user=director.ids[0],
                context={},
                arguments=values,
                bearer=reader_key(self.env, director.ids[0]),
            )
            self.assertEqual(perform_for_actor(actor, call).status, 403)
            self.product.sudo().write({"client_id": director["partner_id"].id})
            reassigned = rollback.rollback_from_session(actor, values)
            self.assertEqual(reassigned.status, 409, reassigned.body)
            self.assertIn(NO_EARLIER_ACCEPTANCE, str(reassigned.body))
            production.assert_not_called()
