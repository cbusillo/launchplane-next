from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.tests import HttpCase, TransactionCase, tagged  # pyright: ignore[reportUnknownVariableType]
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]

from launchplane.record import CarriesASecret, Gate, Reply
from launchplane.secret_boundary import SECRET_REMOVED

from .. import boundary
from .. import requests as request_model
from ..backup_work import ProductionStorage
from ..boundary import process_secrets
from ..executor import CRASH_LIMIT, CRASH_WINDOW_SECONDS, Crash, CrashWindow
from ..requests import EXPECTED_WORK_SETTING
from ..store import RequestStore

WITNESS = "invented-docker-credential-for-redaction-41"


class DetailedReply(Reply):
    detail: str


class TestSavedOutcome(TransactionCase):
    def test_the_request_store_cleans_a_host_reply_before_saving_it(self) -> None:
        process_secrets.note([WITNESS])
        request = self.env["launchplane.request"].create({"product": "example", "lane": "testing", "work": "moving"})
        attempt = self.env["launchplane.attempt"].create({"request_id": request.id})
        event = self.env["launchplane.event"].create({"attempt_id": attempt.id, "did": "host command"})
        store = RequestStore(self.env.registry, Gate(process_secrets))
        with patch.object(store, "open_attempt", return_value=nullcontext(attempt)):
            store.complete(attempt.ids[0], event.ids[0], DetailedReply(made=True, detail=WITNESS))
        self.assertEqual(event["outcome"], {"made": True, "detail": SECRET_REMOVED})

    def test_release_notes_also_check_secrets_on_the_separate_production_host(self) -> None:
        salt = "11" * 32
        target, production, source = Mock(), Mock(), Mock()
        production.read_secrets.return_value = ["invented production-only secret"]
        source.open.return_value = nullcontext(production)
        with (
            patch.object(boundary, "read_host_masks", return_value=frozenset()),
            patch.object(ProductionStorage, "for_product", return_value=source),
        ):
            masks = boundary.mask_answer(target, salt, 15, release=(self.env, "fixture"))
        gate = boundary.MaskedGate(boundary.MASK_LIST.validate_python(masks), salt)
        with cast(TestCase, self).assertRaises(CarriesASecret):
            gate.refuse("invented production-only secret")
        gate.refuse("ordinary release notes")

    def test_crashes_outside_the_window_expire_and_only_a_recurring_request_is_named(self) -> None:
        early = tuple(Crash(float(number), (7, 10 + number)) for number in range(CRASH_LIMIT - 1))
        expired = CrashWindow(running=True, crashes=early).restarting(CRASH_WINDOW_SECONDS + 100, lambda: (7,))
        self.assertTrue(expired.running)
        self.assertEqual(len(expired.crashes), 1)
        stopped = CrashWindow(running=True, crashes=early).restarting(CRASH_LIMIT + 1, lambda: (7, 111))
        self.assertTrue(stopped.stopped)
        self.assertEqual(stopped.request(), 7)
        restarted = stopped.restarting(CRASH_LIMIT + 1, lambda: ())
        self.assertTrue(restarted.running)
        self.assertFalse(restarted.crashes)

    def test_a_waiting_request_gets_the_normal_work_window_of_the_request_ahead(self) -> None:
        settings = self.env["ir.config_parameter"]
        settings.search([("key", "=", EXPECTED_WORK_SETTING)]).unlink()
        settings.create({"key": EXPECTED_WORK_SETTING, "value": "75"})
        origin = {"product": "deadline", "lane": "testing", "work": "moving"}
        active = self.env["launchplane.request"].create(origin | {"stands": "working"})
        waiting = self.env["launchplane.request"].create(origin)
        attempt = self.env["launchplane.attempt"].create({"request_id": active.id})
        # noinspection PyUnresolvedReferences
        with patch.object(request_model, "executor_running", return_value=True):
            self.assertEqual(waiting["blocked_by_id"], active)
            admitted, started = waiting["create_date"], attempt["create_date"]
            if not isinstance(admitted, datetime) or not isinstance(started, datetime):
                self.fail("Both requests must have dates before computing the deadline.")
            expected = max(admitted, started) + timedelta(seconds=75)
            self.assertEqual(waiting["expected_by"], expected)
            self.assertFalse(waiting["overdue"])


@tagged("post_install", "-at_install")  # pyright: ignore[reportUntypedClassDecorator]
class TestAnswerBoundary(HttpCase):
    def test_an_authorized_request_read_cleans_old_diagnostics_before_sending_them(self) -> None:
        process_secrets.note([WITNESS])
        request = self.env["launchplane.request"].create(
            {"product": "secret-fixture", "lane": "testing", "work": "moving", "stands": "failed", "error": WITNESS}
        )
        keys = self.env["res.users.apikeys"].with_user(self.env.ref("base.user_admin"))
        # noinspection PyProtectedMember,PyUnresolvedReferences
        key = keys._generate("launchplane", "answer fixture", datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
        reply = self.url_open(f"/requests/{request.id}", headers={"Authorization": f"Bearer {key}"})  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(reply.status_code, 200)
        self.assertNotIn(WITNESS, reply.text)
        self.assertEqual(reply.json()["error"], SECRET_REMOVED)

    def test_the_native_request_form_shows_a_saved_wait_while_scratch_is_unreachable(self) -> None:
        witness = WITNESS + "-form"
        process_secrets.note([witness])
        reason = f"Docker did not answer. {witness}"
        row = self.env["launchplane.request"].create(
            {"product": "secret-form", "lane": "testing", "work": "moving", "stands": "working"}
        )
        attempt = self.env["launchplane.attempt"].create({"request_id": row.id})
        store = RequestStore(self.env.registry, Gate(process_secrets))
        with patch.object(store, "open_attempt", return_value=nullcontext(attempt)):
            store.leave_open(attempt.ids[0], reason)
        new_test_user(self.env, login="boundary-staff", groups="launchplane.group_staff")  # pyright: ignore[reportUnknownVariableType]
        self.authenticate("boundary-staff", "boundary-staff")  # pyright: ignore[reportUnknownMemberType]
        payload: dict[str, object] = {
            "jsonrpc": "2.0",
            "params": {
                "model": "launchplane.request",
                "method": "web_read",
                "args": [row.ids, {"error": {}, "wait_reason": {}, "next_actor": {}}],
                "kwargs": {},
            },
        }
        # noinspection PyUnresolvedReferences
        with patch.object(request_model, "executor_running", return_value=True):
            response = self.url_open("/web/dataset/call_kw", json=payload)  # pyright: ignore[reportUnknownMemberType]
        self.assertNotIn(witness, response.text)
        self.assertEqual(response.json()["result"][0]["error"], f"Docker did not answer. {SECRET_REMOVED}")
        self.assertEqual(response.json()["result"][0]["wait_reason"], response.json()["result"][0]["error"])
        self.assertEqual(response.json()["result"][0]["next_actor"], "Lane worker")
