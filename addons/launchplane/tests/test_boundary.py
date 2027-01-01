import json
import logging
import os
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from functools import partial
from http.server import BaseHTTPRequestHandler
from io import BytesIO, StringIO
from logging.config import dictConfig
from pathlib import Path
from socketserver import UnixStreamServer
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from typing import cast, override
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from zipfile import ZipFile

from odoo import api, models
from odoo.exceptions import AccessError
from odoo.orm.models import get_public_method  # pyright: ignore[reportUnknownVariableType]
from odoo.tests import HttpCase, TransactionCase, tagged  # pyright: ignore[reportUnknownVariableType]
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]

from launchplane.container_host import ContainerHost
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.docker_answers import ContainerHostError
from launchplane.guest_backup import GuestBinding
from launchplane.instance import Verdict
from launchplane.odoo import LOG_LAYOUT
from launchplane.record import CarriesASecret, Gate, Reply, Request, Stands
from launchplane.secret_boundary import SECRET_REMOVED, JsonValue
from launchplane.slowness import Traffic
from launchplane.worker import Worker, went_unanswered

from .. import backups, boundary, executor, hosts, inventory, moves, operations, self_move
from .. import requests as request_model
from .. import store as store_module
from ..backup_work import ProductionStorage
from ..boundary import process_secrets
from ..cli import lane_worker
from ..operations import Call, Operation, perform_for_actor
from ..requests import EXPECTED_WORK_SETTING, as_request
from ..store import RequestStore

WITNESS = "invented-docker-credential-for-redaction-41"


def reader_key(env: api.Environment, actor: int, scope: str = "launchplane") -> str:
    keys = env["res.users.apikeys"].with_user(actor)
    return cast(str, keys._generate(scope, "reader fixture", datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)))  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]


class DetailedReply(Reply):
    detail: str


class TestSavedOutcome(TransactionCase):
    def test_reader_checks_its_own_credentials_before_inventory_backup_health_or_history(self) -> None:
        actor = self.env.ref("base.user_admin").ids[0]
        reader = self.env(user=actor, su=False)
        own_key = reader_key(self.env, actor)
        other_key = reader_key(self.env, self.env.ref("base.user_root").ids[0])
        with (
            patch.object(inventory, "read_for_actor", return_value=[]) as running,
            patch.object(backups, "backup_health_for_actor", return_value=[]) as health,
            patch.object(boundary, "history_masks_for", return_value=[]) as history,
        ):
            for operation, handler in (("inventory", running), ("backup_health", health), ("history", history)):
                call = Call(operation=cast(Operation, operation), user=actor, context={}, arguments={"host": 1, "data_sets": []})
                self.assertEqual(perform_for_actor(reader, call).status, 401)
                self.assertEqual(perform_for_actor(reader, call.model_copy(update={"bearer": other_key})).status, 401)
                handler.assert_not_called()
                self.assertEqual(perform_for_actor(reader, call.model_copy(update={"bearer": own_key})).status, 200)
                handler.assert_called_once()

    def test_the_request_store_cleans_a_host_reply_before_saving_it(self) -> None:
        process_secrets.note([WITNESS])
        request = self.env["launchplane.request"].create({"product": "example", "lane": "testing", "work": "moving"})
        attempt = self.env["launchplane.attempt"].create({"request_id": request.id})
        event = self.env["launchplane.event"].create({"attempt_id": attempt.id, "did": "host command"})
        store = RequestStore(self.env.registry, Gate(process_secrets))
        with patch.object(store, "open_attempt", return_value=nullcontext(attempt)):
            store.complete(attempt.ids[0], event.ids[0], DetailedReply(made=True, detail=WITNESS))
        self.assertEqual(event["outcome"], {"made": True, "detail": SECRET_REMOVED})

    def test_a_committed_request_and_its_attempt_end_together_after_cancellation_was_asked(self) -> None:
        ended = datetime(2026, 12, 9, 18, tzinfo=UTC)
        request = self.env["launchplane.request"].create(
            {
                "product": "example",
                "lane": "testing",
                "work": "moving",
                "stands": Stands.WORKING,
                "cancel_asked_at": ended.replace(tzinfo=None),
            }
        )
        attempt = self.env["launchplane.attempt"].create({"request_id": request.id})
        store = RequestStore(self.env.registry, Gate(process_secrets))
        answer = {"outcome": "fixture"}
        with (
            patch.object(store, "open_attempt", return_value=nullcontext(attempt)),
            patch.object(store_module, "datetime") as clock,
        ):
            self.assertFalse(store.end(attempt.ids[0], Stands.DONE, answer, None))
            self.assertFalse(request["ended_at"])
            self.assertFalse(attempt["ended_at"])
            clock.now.return_value = ended
            self.assertTrue(store.end(attempt.ids[0], Stands.DONE, answer, None, decided=Verdict.COMMITTED))
        self.assertEqual(request["stands"], Stands.DONE)
        self.assertEqual(request["answer"], answer)
        self.assertEqual(request["release_verdict"], Verdict.COMMITTED)
        self.assertEqual(request["ended_at"], ended.replace(tzinfo=None))
        self.assertEqual(attempt["ended_at"], request["ended_at"])

    def test_odoo_rpc_cannot_bypass_request_locks_and_verdict_checks(self) -> None:
        with cast(TestCase, self).assertRaises(AccessError):
            get_public_method(self.env["launchplane.request"], "record_end")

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

    def test_a_credential_rollover_reopens_inside_the_same_worker(self) -> None:
        cancelled = Event()

        observed: list[str] = []

        def serve_once(*_args: object, **_kwargs: object) -> bool:
            observed.append("connected")
            if len(observed) == 2:
                cancelled.set()
            return True

        with (
            patch.object(lane_worker.config, "parse_config"),
            patch.object(lane_worker, "load_server_wide_modules") as load_modules,
            patch.object(lane_worker, "stopping_requested", return_value=cancelled),
            patch.object(lane_worker.LaneWorker, "serve", side_effect=serve_once) as serve,
        ):
            lane_worker.LaneWorker.run([])
        self.assertEqual(serve.call_count, 2)
        load_modules.assert_called_once()

    def test_bound_guest_never_falls_back_to_the_control_token_and_sees_rotation(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            control = root / "proxmox.token"
            control.write_text("fixture-control-token")
            binding = GuestBinding(origin="https://pve.example.invalid", node="bed", storage="pbs", vmid=301, hostname="guest")
            target = hosts.Host(1, "guest", "fixture-host", root / "current", guest=binding)
            host = Mock(spec=ContainerHost)
            host.system_information.return_value = {"Name": binding.hostname}
            response = Mock(status_code=200, json=Mock(return_value={"data": {"hostname": binding.hostname}}))
            with (
                patch.dict(os.environ, {"LAUNCHPLANE_PROXMOX_TOKEN_FILE": str(control)}),
                patch.object(hosts, "GUEST_CREDENTIALS", root),
                patch("requests.Session.request", return_value=response) as request,
            ):
                with cast(TestCase, self).assertRaises(ContainerHostError):
                    target.guest_backup(host)
                request.assert_not_called()

                token = target.guest_token_file
                self.assertIn(token, target.credential_files)
                self.assertNotIn(control, target.credential_files)
                token.parent.mkdir(parents=True)
                token.symlink_to(control)
                with cast(TestCase, self).assertRaises(ContainerHostError):
                    target.guest_backup(host)
                request.assert_not_called()
                token.unlink()
                missing = lane_worker.credential_stamp(token)
                for value in ("fixture-guest-token", "rotated-fixture-guest-token"):
                    replacement = token.with_suffix(".new")
                    replacement.write_text(value)
                    replacement.replace(token)
                    current = lane_worker.credential_stamp(token)
                    self.assertNotEqual(current, missing)
                    missing = current
                    backup = target.guest_backup(host)
                    if backup is None:
                        self.fail("The attached guest could not open its own backup session.")
                    with backup.session:
                        self.assertIn(value, backup.session.headers["Authorization"])

    def test_renewed_host_credentials_close_the_old_worker_and_its_transports(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            current = root / "current"
            (root / "original").mkdir()
            (root / "renewed").mkdir()
            current.symlink_to("original")
            target = Mock(credential_files=(current,), id=1, is_default=True)
            host = ContainerHost(Mock(), "fixture-host")
            guest = Mock()
            host.guest_backup = guest
            target.connect.return_value = host
            other = Mock(credential_files=(root / "other",), id=2, is_default=False)
            threads = [Mock(), Mock()]
            cancelled = Mock()
            cancelled.is_set.return_value = False

            def poll(_seconds: float) -> None:
                self.assertEqual(current.readlink(), Path("original"), "Worker stayed on the old connection.")
                current.unlink()
                current.symlink_to("renewed")

            cancelled.wait.side_effect = poll
            with (
                patch.object(lane_worker, "Registry"),
                patch.object(lane_worker, "Thread", return_value=Mock(is_alive=Mock(return_value=True))),
                patch.object(lane_worker, "start_processors"),
                patch.object(executor, "running_executor", return_value=nullcontext()),
                patch.object(hosts, "discover_hosts", side_effect=[[target, other], []]),
                patch.object(self_move, "BedLanes"),
                patch.object(Worker, "start", side_effect=[[thread] for thread in threads]),
                patch.object(Worker, "stop") as stop,
            ):
                for thread in threads:
                    thread.join.side_effect = lambda: self.assertEqual(stop.call_count, len(threads))
                self.assertTrue(lane_worker.LaneWorker.serve("fixture", cancelled))
            for thread in threads:
                thread.join.assert_called_once()
            guest.session.close.assert_called_once()
            cast(Mock, host.client.close).assert_called_once()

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
    def test_a_logged_request_names_its_page_and_timing_but_no_token_key_or_session(self) -> None:
        # As the site starts: Odoo reads its log layout, then loads this module.
        dictConfig(json.loads(LOG_LAYOUT) | {"disable_existing_loggers": False})
        boundary.install()
        written = StringIO()
        handler = logging.StreamHandler(written)
        handler.setFormatter(logging.Formatter(" %(name)s: %(message)s"))
        key = reader_key(self.env, self.env.ref("base.user_admin").ids[0])
        logging.getLogger().addHandler(handler)
        try:
            self.url_open("/auth_oauth/signin?access_token=drill-token", allow_redirects=False)  # pyright: ignore[reportUnknownMemberType]
            self.url_open("/launchplane/seat", headers={"Authorization": f"Bearer {key}"})  # pyright: ignore[reportUnknownMemberType]
            # Odoo writes the line just after it answers.
            deadline = monotonic() + 5
            while written.getvalue().count(" odoo.http.server: ") < 2 and monotonic() < deadline:
                sleep(0.02)
        finally:
            logging.getLogger().removeHandler(handler)
        lines = [line for line in written.getvalue().splitlines() if " odoo.http.server: " in line]
        traffic = Traffic()
        for line in lines:
            traffic.count(line.encode())
        self.assertEqual((traffic.requests, traffic.unreadable), (len(lines), 0))
        for page in ("GET /auth_oauth/signin HTTP", "GET /launchplane/seat HTTP"):
            self.assertIn(page, "\n".join(lines))
        for private in ("drill-token", "access_token", key[:8], "S/", "B/"):
            self.assertNotIn(private, "\n".join(lines))

    def test_a_logged_page_hides_each_part_that_could_be_a_secret(self) -> None:
        invented = "f1c9e0b2-5d3a-4e77-9a10-3b8f2c6d7e90"
        for address, shown in (
            ("POST /web/dataset/call_kw/res.users/read#res.users.read", "POST /web/dataset/call_kw/res.users/read#res.users.read"),
            ("GET /odoo/launchplane-products/12?debug=1", "GET /odoo/launchplane-products/12"),
            ("GET /lanes/sample-site/preview-7/ask", "GET /lanes/sample-site/preview-7/ask"),
            (f"GET /my/ticket/4/{invented}", "GET /my/ticket/4/*"),
            (f"GET /chat/9/{invented[:8]}?x=/{invented}#{invented}", "GET /chat/9/*"),
            ("GET /meet/Zk3xQ_abcDEF", "GET /meet/*"),
            ("- -", "- *"),
        ):
            with self.subTest(address=address):
                self.assertEqual(boundary.page_of(f"{address} HTTP/1.1"), shown)

    def test_an_administrator_cannot_release_the_control_site_through_the_lane_api(self) -> None:
        admin = self.env.ref("base.user_admin")
        headers = {
            "Authorization": f"Bearer {reader_key(self.env, admin.ids[0])}",
            "Content-Type": "application/json",
        }
        contact = self.env["res.partner"].create([{"name": "Control Client"}])
        self.env["launchplane.product"].create([{"name": CONTROL_PRODUCT, "client_id": contact.id, "responsible_id": admin.id}])
        build = {"build": f"sha256:{'a' * 64}"}
        for lane, asked in (("production", build), ("testing", build | {"release_changes": "Something new"})):
            with self.subTest(lane=lane):
                path = f"/lanes/{CONTROL_PRODUCT}/{lane}/move"
                result = self.url_open(path, data=json.dumps(asked), headers=headers)  # pyright: ignore[reportUnknownMemberType]
                self.assertEqual(result.status_code, 403)
        self.assertFalse(self.env["launchplane.request"].search_count([("product", "=", CONTROL_PRODUCT)]))

    def test_native_exports_and_generic_rpc_mask_saved_request_attempt_and_event_diagnostics(self) -> None:
        witness = "fixture-witness-only-known-to-the-host"
        row = self.env["launchplane.request"].create(
            {"product": "export-fixture", "lane": "testing", "work": "moving", "error": witness, "answer": {"detail": witness}}
        )
        attempt = self.env["launchplane.attempt"].create({"request_id": row.id, "ended": witness})
        self.env["launchplane.event"].create(
            {
                "attempt_id": attempt.id,
                "did": witness,
                "error": witness,
                "action": {"detail": witness},
                "outcome": {"detail": witness},
            }
        )
        staff = cast(
            models.BaseModel, new_test_user(self.env, login="export-staff", groups="launchplane.group_staff,base.group_allow_export")
        )  # pyright: ignore[reportUnknownArgumentType]
        self.authenticate("export-staff", "export-staff")  # pyright: ignore[reportUnknownMemberType]
        headers = {"Authorization": f"Bearer {reader_key(self.env, staff.ids[0], scope='rpc')}"}
        names = ["error", "answer", "attempt_ids/ended", "attempt_ids/event_ids/display_name", "attempt_ids/event_ids/action"]
        data = {
            "model": "launchplane.request",
            "ids": row.ids,
            "domain": [],
            "import_compat": False,
            "fields": [{"name": name, "label": name} for name in names],
        }

        def fingerprints(_row: object, _host: object, salt: str) -> boundary.Masks:
            return frozenset({boundary.fingerprint(witness, salt)})

        with (
            patch.object(moves, "request_host", return_value=Mock(id=723, address="export-fixture")),
            patch.object(boundary, "refresh_masks", side_effect=fingerprints),
        ):
            for kind in ("csv", "xlsx"):
                reply = self.url_open(f"/web/export/{kind}", data={"data": json.dumps(data), "csrf_token": self.csrf_token()})  # pyright: ignore[reportUnknownMemberType]
                self.assertEqual(reply.status_code, 200, reply.text)
                if kind == "xlsx":
                    with ZipFile(BytesIO(reply.content)) as archive:
                        content = "".join(archive.read(name).decode() for name in archive.namelist() if name.endswith(".xml"))
                else:
                    content = reply.text
                self.assertNotIn(witness, content)
                self.assertIn(SECRET_REMOVED, content)
            reply = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                "/json/2/launchplane.request/read", headers=headers, json={"ids": row.ids, "fields": ["error", "answer"]}
            )
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.json(), [{"id": row.id, "error": SECRET_REMOVED, "answer": {"detail": SECRET_REMOVED}}])
        with cast(TestCase, self).assertRaises(AccessError):
            row.with_user(staff).read(["saved_error"])

    def test_generic_rpc_key_reads_fresh_masked_diagnostics_through_reader_authentication(self) -> None:
        witness = "rpc-fixture-host-only-secret"
        row = self.env["launchplane.request"].create(
            {
                "product": "rpc-fixture",
                "lane": "testing",
                "work": "moving",
                "stands": "failed",
                "error": f"Check failed: {witness}",
                "answer": {"detail": f"Saved result: {witness}"},
            }
        )
        staff = cast(models.BaseModel, new_test_user(self.env, login="rpc-reader", groups="launchplane.group_staff"))  # pyright: ignore[reportUnknownArgumentType]
        key = reader_key(self.env, staff.ids[0], scope="rpc")
        host = Mock(id=724, address="rpc-fixture")
        connection = Mock()

        def request(_method: str, _url: str, body: str, _headers: object) -> None:
            call = Call.model_validate_json(body)
            actor = self.env(user=call.user, su=False)
            result = perform_for_actor(actor, call)
            response = MagicMock(status=200)
            response.__enter__.return_value = response
            response.read.return_value = result.model_dump_json().encode()
            connection.getresponse.return_value = response

        def fingerprints(_host: object, salt: str, _seconds: int) -> boundary.Masks:
            return frozenset({boundary.fingerprint(witness, salt)})

        connection.request.side_effect = request
        with (
            patch.object(moves, "request_host", return_value=host),
            patch.object(boundary, "read_host_masks", side_effect=fingerprints),
            patch.object(operations, "SocketConnection", return_value=connection),
        ):
            reply = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                "/json/2/launchplane.request/read",
                headers={"Authorization": f"Bearer {key}"},
                json={"ids": row.ids, "fields": ["error", "answer"]},
            )
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(
            reply.json(),
            [{"id": row.id, "error": f"Check failed: {SECRET_REMOVED}", "answer": {"detail": f"Saved result: {SECRET_REMOVED}"}}],
        )
        connection.request.assert_called()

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

    def test_a_step_without_an_answer_is_timed_from_its_first_try_whatever_the_error_adds(self) -> None:
        row = self.env["launchplane.request"].create({"product": "silent", "lane": "testing", "work": "moving", "stands": "working"})
        attempt = self.env["launchplane.attempt"].create({"request_id": row.id})
        store = RequestStore(self.env.registry, Gate(process_secrets))

        def left_open(error: str) -> Request:
            with patch.object(store, "open_attempt", return_value=nullcontext(attempt)):
                store.leave_open(attempt.ids[0], error)
            return as_request(row)

        left_open("Reading one on server failed: <connection at 0x1>")
        row.waiting_since -= timedelta(minutes=11)
        again = "Reading one on server failed: <connection at 0x2>"
        with patch.object(request_model, "executor_running", return_value=True):
            self.assertTrue(went_unanswered(left_open(again), again))
            other = "Starting one on server failed: <connection at 0x2>"
            self.assertFalse(went_unanswered(left_open(other), other))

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


class TestTypedWords(TransactionCase):
    def test_words_typed_on_a_phone_reach_the_control_host_whole(self) -> None:
        typed, heard = "It\u2019s the wrong price \N{BICYCLE}", list[JsonValue]()

        class Reader(BaseHTTPRequestHandler):
            # noinspection PyPep8Naming
            def do_POST(self) -> None:
                call = Call.model_validate_json(self.rfile.read(int(self.headers["Content-Length"])))
                heard.append(call.arguments["reason"])
                body = operations.Reply(status=200, body=heard[0]).model_dump_json().encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        with TemporaryDirectory() as folder, UnixStreamServer(str(path := Path(folder) / "reader.sock"), Reader) as reader:
            Thread(target=reader.handle_request, daemon=True).start()
            with (
                patch.object(operations, "authentication", return_value=("fixture", "")),
                patch.object(operations, "SocketConnection", partial(operations.SocketConnection, path=path)),
            ):
                reply = operations.call_operation(self.env, "release_decision", {"reason": typed}, seconds=5)
        self.assertEqual((heard, reply.body), ([typed], typed))
