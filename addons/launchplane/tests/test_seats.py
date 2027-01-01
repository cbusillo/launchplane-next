import json
import os
import runpy
from collections.abc import Generator, Mapping
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol, cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo import api, fields, models
from odoo.exceptions import AccessDenied, AccessError, ValidationError
from odoo.orm.utils import SUPERUSER_ID
from odoo.tests import HttpCase, TransactionCase
from requests import Response

from launchplane.git_host import Change, MergeHost, MergeReadiness, RepositoryIdentity
from launchplane.instance import SITE_LANE_VARIABLE, TEST_KEY, Verdict
from launchplane.judge import Work
from launchplane.record import Gate, Stands
from launchplane.seat_door import seat_refusal
from launchplane.secret_boundary import JsonValue

from .. import moves, operations, pressed_merges
from ..boundary import process_secrets
from ..cli.launchplane_seat import manage_seat, seat_parameters
from ..decisions import Decision, Question, Turn
from ..hosts import HostRecord
from ..operations import Call, Operation, Reply, authentication, perform_for_actor
from ..people import SEAT, SEAT_SCOPE, can_work_on, visible_products
from ..preview_idle import preview_product
from ..requests import AttemptRecord, MoveRequest, records
from ..signin import Users as SignInUsers
from ..store import RequestStore


class Keys(Protocol):
    def _check_credentials(self, *, scope: str, key: str) -> int | None: ...
    def _generate(self, scope: str, name: str, expiration_date: datetime) -> str: ...


def api_key(user: models.BaseModel, scope: str = SEAT_SCOPE) -> str:
    keys = cast(Keys, cast(object, user.env["res.users.apikeys"].with_user(user).sudo()))
    # noinspection PyProtectedMember
    return keys._generate(scope, "Seat fixture", datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1))  # pyright: ignore[reportPrivateUsage]


class TestSeats(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.first, self.second = (self._product(name) for name in ("sample-one", "sample-two"))
        self.seat = self._seat("sample-first", self.first.ids)
        self.other = self._seat("sample-second", self.second.ids)
        self.empty = self._seat("sample-empty", [])
        self.headers = {"Authorization": f"Bearer {api_key(self.seat)}"}
        self.empty_headers = {"Authorization": f"Bearer {api_key(self.empty)}"}

    def _product(self, name: str) -> models.BaseModel:
        admin = self.env.ref("base.user_admin")
        return self.env["launchplane.product"].create(
            {"name": name, "client_id": admin["partner_id"].id, "responsible_id": admin.id}
        )

    def _seat(self, login: str, products: list[int]) -> models.BaseModel:
        return self.env["res.users"].create(
            {
                "name": login,
                "login": login,
                "password": "fixture-only-password",
                "group_ids": [fields.Command.set(self.env.ref(SEAT).ids)],
                "launchplane_seat_product_ids": [fields.Command.set(products)],
            }
        )

    def _related(self, product: models.BaseModel) -> dict[str, int]:
        host = super(HostRecord, records(self.env, HostRecord)).create(
            {"name": product["name"], "address": f"tcp://{product['name']}:1"}
        )
        lane = self.env["launchplane.lane.registration"].create({"product_id": product.id, "name": "testing", "host_id": host.id})
        row = self.env["launchplane.request"].create(
            {"product_id": product.id, "product": product["name"], "lane": "testing", "work": "moving", "build": "demo:latest"}
        )
        attempt = self.env["launchplane.attempt"].create({"request_id": row.id})
        event = self.env["launchplane.event"].create({"attempt_id": attempt.id, "did": "Fixture"})
        backup = self.env["launchplane.backup"].create(
            {
                "product_id": product.id,
                "snapshot": "fixture",
                "guid": "fixture",
                "facts": {"fixture": True},
                "captured_at": datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None),
                "received_at": datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None),
            }
        )
        return {record._name: record.ids[0] for record in (product, host, lane, row, attempt, event, backup)}  # pyright: ignore[reportPrivateUsage]

    def _rpc(self, model: str, method: str, *, headers: dict[str, str] | None = None, **args: object) -> Response:
        return self.url_open(  # pyright: ignore[reportUnknownMemberType]
            f"/json/2/{model}/{method}", headers=headers or self.headers, json=args, method="POST"
        )

    def test_a_seats_key_asks_only_the_client_of_a_product_it_holds(self) -> None:
        client = self.env["res.partner"].create({"name": "Client"})
        repository = {"repository": "owner/seat", "workflow": ".github/workflows/build.yml", "image": "example.com/seat"}
        for product in (self.first, self.second):
            product.write({"client_id": client.id, "description": {"publisher": repository}})
        for name, headers, body, status in (
            ("sample-one", self.headers, {"head": "a" * 40}, HTTPStatus.ACCEPTED),
            ("sample-one", self.headers, {"head": "main"}, HTTPStatus.UNPROCESSABLE_ENTITY),
            ("sample-two", self.headers, {"head": "a" * 40}, HTTPStatus.FORBIDDEN),
            ("sample-one", self.empty_headers, {"head": "a" * 40}, HTTPStatus.FORBIDDEN),
            ("sample-one", {}, {"head": "a" * 40}, HTTPStatus.UNAUTHORIZED),
        ):
            answer = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                f"/lanes/{name}/changes/7/ask", headers=headers, json=body, method="POST"
            )
            self.assertEqual(answer.status_code, status, answer.text)
        ask = self.env["launchplane.client.ask"].search([]).ensure_one()
        self.assertEqual((ask["product_id"], ask["actor_id"], ask["change"]), (self.first, self.seat, 7))
        shown = self.url_open("/lanes/sample-one/changes/7/ask", headers=self.headers).json()  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual((shown["did"], shown["next_actor"], shown["head"]), ("Not asked yet", "Launchplane", "a" * 40))

    def test_a_seats_key_says_ready_only_for_a_product_it_holds_whose_client_is_the_director(self) -> None:
        admin = self.env.ref("base.user_admin")
        self.env["ir.config_parameter"].create({"key": "launchplane.production_admin", "value": str(admin.ids[0])})
        for product, name in ((self.first, "one"), (self.second, "two")):
            repository = {"repository": f"owner/{name}", "workflow": ".github/workflows/build.yml", "image": f"example.com/{name}"}
            product.write({"client_id": admin["partner_id"].id, "merges_finished": True, "description": {"publisher": repository}})
        host = Mock(spec=MergeHost, identity=RepositoryIdentity(repository="owner/one", repository_id=7))
        host.change.return_value = Change(7, "Fix", "main", "b" * 40, "a" * 40, "open", MergeReadiness.CHECKS, "", False, "main")
        host.merge_base.return_value = "b" * 40

        def say(site: str, key: dict[str, str], version: str = "a" * 40) -> Response:
            with patch.object(pressed_merges, "review_host", return_value=nullcontext(host)):
                return self.url_open(  # pyright: ignore[reportUnknownMemberType]
                    f"/lanes/{site}/changes/7/ready", headers=key, json={"head": version}, method="POST"
                )

        for name, headers, head, status in (
            ("sample-one", self.headers, "main", HTTPStatus.UNPROCESSABLE_ENTITY),
            ("sample-one", self.headers, "c" * 40, HTTPStatus.CONFLICT),
            ("sample-two", self.headers, "a" * 40, HTTPStatus.FORBIDDEN),
            ("sample-one", self.empty_headers, "a" * 40, HTTPStatus.FORBIDDEN),
            ("sample-one", {}, "a" * 40, HTTPStatus.UNAUTHORIZED),
        ):
            self.assertEqual(say(name, headers, head).status_code, status)
        self.assertFalse(self.env["launchplane.pressed.merge"].search_count([]))
        said = say("sample-one", self.headers)
        self.assertEqual((said.status_code, said.json()["head"]), (HTTPStatus.ACCEPTED, "a" * 40))
        shown = self.url_open("/lanes/sample-one/changes/7/ready", headers=self.headers).json()  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual((shown["did"], shown["next_actor"], shown["head"]), ("Ready", "Launchplane", "a" * 40))
        client = self.env["res.partner"].create({"name": "Client"})
        for change in ({"merges_finished": False}, {"merges_finished": True, "client_id": client.id}):
            self.first.write(change)
            self.assertEqual(say("sample-one", self.headers).status_code, HTTPStatus.FORBIDDEN)

    def test_a_live_site_and_a_copy_each_take_one_kind_of_key_and_say_which(self) -> None:
        live, test = ({"Authorization": f"Bearer {api_key(self.seat, scope)}"} for scope in (SEAT_SCOPE, TEST_KEY))
        unknown = {"Authorization": "Bearer " + "0" * 40}
        for lane, accepted, refused, why in (
            ("prod", live, test, "Send the seat's own key here"),
            ("testing", test, live, "only a seat's test key"),
            ("preview", test, live, "only a seat's test key"),
        ):
            with self.subTest(lane), patch.dict(os.environ, {SITE_LANE_VARIABLE: lane}):
                self.assertEqual(self._rpc("launchplane.product", "search", headers=accepted, domain=[]).status_code, HTTPStatus.OK)
                self.assertEqual(self.url_open("/decisions", headers=accepted).status_code, HTTPStatus.OK)  # pyright: ignore[reportUnknownMemberType]
                for headers, said in ((refused, why), (unknown, "doesn't take this key")):
                    for answer in (
                        self._rpc("launchplane.product", "search", headers=headers, domain=[]),
                        self.url_open("/decisions", headers=headers),  # pyright: ignore[reportUnknownMemberType]
                        self.url_open("/requests", headers=headers),  # pyright: ignore[reportUnknownMemberType]
                    ):
                        self.assertEqual(answer.status_code, HTTPStatus.UNAUTHORIZED)
                        self.assertIn(said, answer.json()["error"])

    def test_a_copy_opens_from_outside_only_what_the_live_door_opens_and_says_the_same(self) -> None:
        outside = {"X-Forwarded-For": "203.0.113.9"}
        test = {"Authorization": f"Bearer {api_key(self.seat, TEST_KEY)}"}

        def answer(path: str, method: str = "GET", copy: str = "testing") -> tuple[int, str]:
            body: dict[str, list[object]] | None = {"domain": []} if method == "POST" else None
            with patch.dict(os.environ, {SITE_LANE_VARIABLE: copy}):
                response = self.url_open(path, headers=test | outside, json=body, method=method)  # pyright: ignore[reportUnknownMemberType]
            return response.status_code, response.text

        question, product = (f"/json/2/launchplane.{name}/search_read" for name in ("question", "product"))
        opened = [("/decisions", "GET"), ("/lanes", "GET"), (question, "POST")]
        refresh = "/lanes/sample-one/testing/refresh"
        read = ("/running", "/requests", "/requests/missing", "/no-such-page", "/web", "/decisions?all=1", "/launchplane/seat")
        closed = [
            *((path, "GET") for path in read),
            (product, "POST"),
            (refresh, "POST"),
            ("/decisions", "POST"),
            ("/release-reviews/1/decision", "POST"),
        ]
        for lane in ("testing", "preview"):
            self.assertEqual({answer(path, method, lane)[0] for path, method in opened}, {HTTPStatus.OK})
            said = {answer(path, method, lane) for path, method in closed}
            self.assertEqual(said, {(HTTPStatus.NOT_FOUND, json.dumps(seat_refusal()))})
        with patch("launchplane.seat_door.DOOR", Path("/no/such/door")):
            self.assertEqual({answer(path, method)[0] for path, method in opened}, {HTTPStatus.NOT_FOUND}, "No door, nothing open.")
        with patch.dict(os.environ, {SITE_LANE_VARIABLE: "testing"}):
            nobody = {"Authorization": "Bearer " + "0" * 40}
            self.assertEqual(self.url_open("/running", headers=nobody | outside).status_code, HTTPStatus.UNAUTHORIZED)  # pyright: ignore[reportUnknownMemberType]
            inside = self.url_open("/running", headers=test)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(inside.status_code, HTTPStatus.OK, "Launchplane's own calls pass no door.")

    def test_one_key_reads_only_the_seats_products_and_related_records(self) -> None:
        held, outside = (self._related(product) for product in (self.first, self.second))
        for model, hidden in outside.items():
            with self.subTest(model=model):
                domain = [("id", "in", [held[model], hidden])]
                visible = self._rpc(model, "search_read", fields=["id"], domain=domain)
                self.assertEqual(visible.status_code, HTTPStatus.OK, visible.text)
                self.assertEqual(visible.json(), [{"id": held[model]}])
                direct = self._rpc(model, "read", ids=[hidden], fields=["id"])
                missing = self._rpc(model, "read", ids=[max(held[model], hidden) + 100000], fields=["id"])
                self.assertGreaterEqual(direct.status_code, 400)
                self.assertEqual((direct.status_code, direct.json()), (missing.status_code, missing.json()))
        history = self.url_open(f"/requests/{held['launchplane.request']}", headers=self.headers)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(history.status_code, HTTPStatus.OK, history.text)
        hidden = self.url_open(f"/requests/{outside['launchplane.request']}", headers=self.headers)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(hidden.status_code, HTTPStatus.NOT_FOUND)
        empty = self._rpc("launchplane.product", "search", headers=self.empty_headers, domain=[])
        self.assertEqual(empty.status_code, HTTPStatus.OK)
        self.assertFalse(empty.json())
        running = self.url_open("/running", headers=self.empty_headers)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(running.status_code, HTTPStatus.OK, running.text)
        self.assertFalse(running.json()["lanes"])
        self.seat.write({"launchplane_seat_product_ids": [fields.Command.clear()]})
        after = self._rpc("launchplane.product", "search", domain=[("id", "=", self.first.id)])
        self.assertFalse(after.json())

    def test_json2_scope_extension_is_only_for_seats(self) -> None:
        admin = self.env.ref("base.user_admin")
        legacy = {"Authorization": f"Bearer {api_key(admin)}"}
        blocked = self._rpc("launchplane.product", "search", headers=legacy, domain=[])
        self.assertEqual(blocked.status_code, HTTPStatus.UNAUTHORIZED)
        rpc = {"Authorization": f"Bearer {api_key(self.seat, 'rpc')}"}
        listed = self._rpc("launchplane.product", "search", headers=rpc, domain=[])
        self.assertEqual(listed.json(), self.first.ids)
        unrelated = self._rpc("res.users", "search", headers=rpc, domain=[])
        self.assertEqual(unrelated.status_code, HTTPStatus.FORBIDDEN)
        bearer = self.url_open("/requests", headers=rpc)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(bearer.status_code, HTTPStatus.UNAUTHORIZED)

    def test_other_products_refuse_moves_settings_and_preview_admission_before_host_lookup(self) -> None:
        with patch.object(moves, "lane_host", side_effect=AssertionError("The request reached a host lookup")):
            for lane in ("testing", "preview-1"):
                for product in (self.second["name"], "unknown-fixture"):
                    result = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                        f"/lanes/{product}/{lane}/move", headers=self.headers, json={"run": 43}
                    )
                    self.assertEqual(result.status_code, HTTPStatus.NOT_FOUND, result.text)
                    self.assertEqual(result.json(), {"error": "No visible product has this name."})
            settings = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                f"/lanes/{self.second['name']}/testing/settings", headers=self.headers, json={}, method="POST"
            )
            self.assertEqual(settings.status_code, HTTPStatus.NOT_FOUND, settings.text)
        for row in (self.first, self.second):
            self.env["launchplane.lane.registration"].create({"product_id": row.id, "name": "preview-1"})
            row_visible = preview_product(self.seat.env(user=self.seat, su=False), row["name"], "preview-1")
            self.assertEqual(bool(row_visible), row == self.first)
        for product in (self.first["name"], self.second["name"]):
            preview = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                f"/products/{product}/previews/1", headers=self.headers, allow_redirects=False
            )
            self.assertIn(preview.status_code, (HTTPStatus.SEE_OTHER, HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN))
        self.assertTrue(can_work_on(self.seat.env(user=self.seat, su=False), self.first.ids[0]))
        self.assertFalse(can_work_on(self.seat.env(user=self.seat, su=False), self.second.ids[0]))
        self.assertEqual(visible_products(self.empty.env(user=self.empty, su=False)), set())

    def test_seat_cannot_promote_or_change_permissions_or_sign_in(self) -> None:
        for model, record, changes in (
            ("res.users", self.seat.id, {"launchplane_seat_product_ids": [[6, 0, self.second.ids]]}),
            ("res.users", self.seat.id, {"group_ids": [[4, self.env.ref("base.group_system").id]]}),
            ("launchplane.product", self.first.id, {"name": "replacement"}),
        ):
            refusal = self._rpc(model, "write", ids=[record], vals=changes)
            self.assertEqual(refusal.status_code, HTTPStatus.FORBIDDEN, refusal.text)
        production = self.url_open(  # pyright: ignore[reportUnknownMemberType]
            f"/lanes/{self.first['name']}/production/settings", headers=self.headers, json={}, method="POST"
        )
        self.assertEqual(production.status_code, HTTPStatus.FORBIDDEN, production.text)
        accepted = self.url_open(  # pyright: ignore[reportUnknownMemberType]
            "/release-reviews/1/decision", headers=self.headers, data={"decision": "accept"}, allow_redirects=False
        )
        self.assertEqual(accepted.status_code, HTTPStatus.SEE_OTHER)
        self.assertIn("/web/login", accepted.headers["Location"])
        browser = self.url_open(  # pyright: ignore[reportUnknownMemberType]
            "/web/session/authenticate",
            json={
                "jsonrpc": "2.0",
                "params": {"db": self.env.cr.dbname, "login": self.seat["login"], "password": "fixture-only-password"},
            },
        )
        self.assertIn("error", browser.json())
        with cast(TestCase, self).assertRaises(AccessError):
            self.seat.with_user(self.seat).write({"launchplane_seat_product_ids": [fields.Command.set(self.second.ids)]})
        with cast(TestCase, self).assertRaises(AccessDenied):
            # noinspection PyProtectedMember
            cast(SignInUsers, self.seat)._sync_authentik_groups(self.seat, {}, 1)  # pyright: ignore[reportPrivateUsage]

    @staticmethod
    @contextmanager
    def _copy_transaction(store: RequestStore) -> Generator[api.Environment]:
        with store.registry.cursor() as cr:
            yield api.Environment(cr, SUPERUSER_ID, {})

    def _copy_post(self, suffix: str, body: Mapping[str, object], product: str | None = None) -> Response:
        return self.url_open(  # pyright: ignore[reportUnknownMemberType]
            f"/lanes/{product or self.first['name']}/{suffix}", headers=self.headers, json=dict(body), method="POST"
        )

    def test_seat_admits_refresh_legacy_import_and_retirement_with_data(self) -> None:
        digest = "a" * 64
        model = records(self.env, MoveRequest)
        with (
            patch.object(moves, "lane_host", return_value=Mock(id=None, is_default=True)),
            patch.object(moves, "read_admission_gate", return_value=Gate(process_secrets)),
            patch.object(RequestStore, "transaction", self._copy_transaction),
        ):
            for suffix, work, body in (
                ("testing/refresh", Work.REFRESH, {}),
                ("testing/refresh", Work.REFRESH, {"legacy_import": digest}),
                ("testing/retire", Work.RETIRE, {"delete_data_set": "sample-testing-data"}),
                ("preview-7/retire", Work.RETIRE, {"delete_data_set": "sample-preview-data"}),
            ):
                with self.subTest(suffix=suffix, body=body):
                    response = self._copy_post(suffix, body)
                    self.assertEqual(response.status_code, HTTPStatus.ACCEPTED, response.text)
                    row = model.browse(response.json()["id"])
                    self.assertEqual((row["asked_by_id"], row["product_id"], row.work), (self.seat, self.first, work))
                    self.assertEqual(row.lane, suffix.split("/")[0])
                    for field, value in body.items():
                        self.assertEqual(row[field], value)

    def test_copy_endpoints_hide_foreign_products_and_keep_production_closed(self) -> None:
        with patch.object(moves, "lane_host", side_effect=AssertionError("A refused request reached a host")):
            for suffix in ("testing/refresh", "testing/retire", "preview-7/retire"):
                denied = [self._copy_post(suffix, {}, str(product)) for product in (self.second["name"], "missing-fixture")]
                self.assertEqual(
                    [(r.status_code, r.json()) for r in denied],
                    [(HTTPStatus.NOT_FOUND, {"error": "No visible product has this name."})] * 2,
                )
            for suffix, body in (
                ("production/retire", {"delete_data_set": "sample-production-data"}),
                ("production/refresh", {}),
                ("preview-7/refresh", {"legacy_import": "a" * 64}),
            ):
                response = self._copy_post(suffix, body)
                self.assertIn(response.status_code, (HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND), response.text)

    def _copy_request(self, product: models.BaseModel, actor: models.BaseModel, work: Work, lane: str) -> MoveRequest:
        return records(self.env, MoveRequest).create(
            {
                "product": product["name"],
                "product_id": product.id,
                "asked_by_id": actor.id,
                "lane": lane,
                "work": work,
            }
        )

    # noinspection PyUnusedParameter
    @staticmethod
    def _forwarded(env: api.Environment, operation: Operation, args: dict[str, JsonValue], *, seconds: float) -> Reply:
        bearer, sid = authentication()
        call = Call(operation=operation, user=env.uid, context={}, arguments=args, bearer=bearer, session_id=sid)
        return perform_for_actor(env, call)

    def _copy_request_action(self, request_id: int, action: str) -> Response:
        return self.url_open(  # pyright: ignore[reportUnknownMemberType]
            f"/requests/{request_id}/{action}", headers=self.headers, json={}, method="POST"
        )

    def test_cancel_and_give_up_recheck_the_requester_and_product_in_the_forwarded_door(self) -> None:
        self.other.write({"launchplane_seat_product_ids": [fields.Command.link(self.first.ids[0])]})
        other = self._copy_request(self.first, self.other, Work.REFRESH, "testing")
        hidden = self._copy_request(self.second, self.other, Work.RETIRE, "preview-7")
        production = self._copy_request(self.first, self.seat, Work.MOVE, "production")
        store = RequestStore(self.env.registry, Gate(process_secrets))
        with (
            patch.object(operations, "call_operation", side_effect=self._forwarded),
            patch.object(moves, "execution", side_effect=AssertionError("A refused request reached the host reader")),
        ):
            for action in ("cancel", "give-up"):
                missing = "Launchplane's record holds no request {}." if action == "cancel" else "No request {} exists."
                for number in (hidden.ids[0], hidden.ids[0] + 100000):
                    unavailable = self._copy_request_action(number, action)
                    self.assertEqual(unavailable.status_code, HTTPStatus.NOT_FOUND)
                    self.assertEqual(unavailable.json(), {"error": missing.format(number)})
                self.assertEqual(self._copy_request_action(other.ids[0], action).status_code, HTTPStatus.FORBIDDEN)
                self.assertEqual(self._copy_request_action(production.ids[0], action).status_code, HTTPStatus.FORBIDDEN)
        other.record_end(Stands.CANCELLED)
        other.flush_recordset(["stands"])

        host, lanes = Mock(), Mock()
        lanes.fence.return_value.verdict = Verdict.NONE
        with (
            patch.object(operations, "call_operation", side_effect=self._forwarded),
            patch.object(moves, "request_host", return_value=None),
            patch.object(moves, "execution", return_value=nullcontext((host, store, lanes))),
            patch.object(RequestStore, "transaction", self._copy_transaction),
            patch.object(moves, "can_leave_lane", return_value=True) as can_leave,
        ):
            for lane, work, ended in (("testing", Work.REFRESH, "unfinished"), ("preview-7", Work.RETIRE, False)):
                cancelling = self._copy_request(self.first, self.seat, work, lane)
                response = self._copy_request_action(cancelling.ids[0], "cancel")
                self.assertEqual(response.status_code, HTTPStatus.OK, response.text)
                self.assertEqual(response.json()["stands"], Stands.CANCELLED)
                cancelling.flush_recordset(["stands"])
                ending = self._copy_request(self.first, self.seat, work, lane)
                ending.stands = Stands.WORKING
                ending.flush_recordset(["stands"])
                records(self.env, AttemptRecord).create({"request_id": ending.id, "ended": ended})
                response = self._copy_request_action(ending.ids[0], "give-up")
                self.assertEqual(response.status_code, HTTPStatus.OK, response.text)
                self.assertEqual(response.json()["stands"], Stands.FAILED)
            self.assertEqual(can_leave.call_count, 2)

    def test_seat_cannot_replace_another_request_or_retire_held_testing(self) -> None:
        other = self._copy_request(self.first, self.other, Work.REFRESH, "testing")
        with (
            patch.object(moves, "lane_host", return_value=Mock(id=None, is_default=True)),
            patch.object(moves, "read_admission_gate", return_value=Gate(process_secrets)),
            patch.object(RequestStore, "transaction", self._copy_transaction),
        ):
            refused = self._copy_post("testing/refresh", {"legacy_import": "a" * 64})
            self.assertEqual(refused.status_code, HTTPStatus.CONFLICT, refused.text)
            self.assertEqual(other.stands, Stands.WAITING)
            other.stands = Stands.WORKING
            other.flush_recordset(["stands"])
            refused = self._copy_post("testing/refresh", {"legacy_import": "a" * 64})
            self.assertEqual(refused.status_code, HTTPStatus.CONFLICT, refused.text)
            self.assertEqual(other.stands, Stands.WORKING)
            preview_retire = self._copy_request(self.first, self.other, Work.RETIRE, "preview-7")
            preview_move = self._copy_post("preview-7/move", {"build": "fixture:latest"})
            self.assertEqual(preview_move.status_code, HTTPStatus.CONFLICT, preview_move.text)
            self.assertEqual(preview_retire.stands, Stands.WAITING)
            self.env["launchplane.lane.registration"].create(
                {"product_id": self.first.id, "name": "testing", "hold_since": datetime.now(UTC).replace(tzinfo=None)}
            )
            retire = self._copy_post("testing/retire", {"delete_data_set": "sample-testing-data"})
            self.assertEqual(retire.status_code, HTTPStatus.CONFLICT, retire.text)
            self.assertIn("Staff testing", retire.text)
            override = self._copy_post("testing/refresh", {"override_reason": "The tester is done."})
            self.assertEqual(override.status_code, HTTPStatus.FORBIDDEN, override.text)

    def test_empty_seat_asks_and_reads_its_own_question_with_the_same_key(self) -> None:
        payload = {
            "subject": "Should the fixture use the shorter name?",
            "why": "The longer name no longer fits in the list.",
            "senior": "Choose a name short enough for small screens.",
            "choices": [
                {"label": "Shorten it", "outcome": "Use the short name.", "recommended": True, "reason": "It is clearer."},
                {"label": "Keep it", "outcome": "Keep the long name."},
            ],
            "step": "Fixture",
        }
        with patch("odoo.addons.launchplane.decisions.transcript_matches", return_value=False):
            created = self._rpc(
                "launchplane.question",
                "create",
                headers=self.empty_headers,
                vals_list=[payload],
                context={"default_checked": "Words from a caller default"},
            )
            self.assertEqual(created.status_code, HTTPStatus.OK, created.text)
            [number] = created.json()
            for headers, mine in ((self.empty_headers, True), (self.headers, False)):
                for asked in (True, False):
                    rows = self._rpc(
                        "launchplane.question", "search_read", headers=headers, domain=[["mine", "=", asked]], fields=["mine"]
                    ).json()
                    self.assertEqual(rows, [{"id": number, "mine": mine}] if asked is mine else [])
            missing = self._rpc("launchplane.question", "read", ids=[number + 100000], fields=["subject"])
            self.assertEqual(missing.status_code, HTTPStatus.FORBIDDEN)
            note = self._rpc(
                "launchplane.question",
                "message_post",
                headers=self.empty_headers,
                ids=[number],
                body="Please keep the short name.",
                message_type="comment",
            )
            self.assertEqual(note.status_code, HTTPStatus.OK, note.text)
            self.assertEqual(self._rpc("mail.message", "read", ids=note.json(), fields=["body"]).status_code, HTTPStatus.FORBIDDEN)
            for method, arguments in (
                ("message_post", {"body": "Outside the Seat.", "message_type": "comment"}),
                ("withdraw", {"reason": "Outside the Seat."}),
                ("action_choose", {"choice": 0}),
                ("action_confirm_reading", {}),
            ):
                refusal = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                    f"/json/2/launchplane.question/{method}", headers=self.headers, json={"ids": [number]} | arguments
                )
                self.assertEqual(refusal.status_code, HTTPStatus.FORBIDDEN, refusal.text)
            outside = {"question_id": number, "reading": "Outside the Seat."}
            refused = self._rpc("launchplane.decision", "create", vals_list=[outside])
            self.assertEqual(refused.status_code, HTTPStatus.FORBIDDEN, refused.text)
            answer = self._rpc(
                "launchplane.question", "read", headers=self.empty_headers, ids=[number], fields=["waiting_on", "checked"]
            )
            self.assertEqual(answer.json(), [{"id": number, "waiting_on": "you", "checked": False}])
            product_question = payload | {"step": False, "product_id": self.second.id}
            denied = self._rpc("launchplane.question", "create", vals_list=[product_question])
            self.assertEqual(denied.status_code, HTTPStatus.FORBIDDEN)
            for name in ("sample-two", "no-such-product"):
                unheld = self._rpc("launchplane.question", "create", vals_list=[product_question | {"product_id": name}])
                self.assertEqual((unheld.status_code, unheld.json()), (denied.status_code, denied.json()))
            named = self._rpc("launchplane.question", "create", vals_list=[product_question | {"product_id": "sample-one"}])
            self.assertEqual(named.status_code, HTTPStatus.OK, named.text)
            self.assertEqual(records(self.env, Question).browse(named.json())["product_id"], self.first)
        question = records(self.env, Question).browse(number)
        # noinspection PyProtectedMember
        decision = records(self.env, Decision)._decide(question, "Use the short name.")  # pyright: ignore[reportPrivateUsage]
        turn = records(self.env, Turn).create(
            {
                "harness": "launchplane",
                "question_id": number,
                "session": str(number),
                "entry": "fixture",
                "text": "Use the short name.",
                "text_sha256": "fixture",
                "said_at": "2026-12-22T00:00:00Z",
            }
        )
        for model, record in (("launchplane.decision", decision), ("launchplane.turn", turn)):
            for headers in (self.headers, self.empty_headers):
                found = self._rpc(model, "search", headers=headers, domain=[("question_id", "=", number)])
                self.assertEqual(found.json(), record.ids)

    def test_every_seat_reads_each_decision_in_force_and_nothing_else_about_its_question(self) -> None:
        about = {
            "why": "The private reason.",
            "senior": "The private advice.",
            "choices": [
                {"label": "Shorten it", "outcome": "Use the short name.", "recommended": True, "reason": "It is clearer."},
                {"label": "Keep it", "outcome": "Keep the long name."},
            ],
        }
        questions = records(self.env, Question).with_user(self.seat)
        with patch("odoo.addons.launchplane.decisions.transcript_matches", return_value=False):
            changed, settled, _still_open = questions.create(
                [
                    {"subject": "Which name?", "product_id": self.first.id} | about,
                    {"subject": "Which day?", "step": "Fixture"} | about,
                    {"subject": "Still open?", "step": "Fixture"} | about,
                ]
            )
        for minute, question, answer in ((1, changed, "Keep it"), (2, settled, "Friday"), (3, changed, "Shorten it")):
            with patch.object(
                fields.Datetime, "now", return_value=datetime(2026, 12, 29, 21, minute, tzinfo=UTC).replace(tzinfo=None)
            ):
                # noinspection PyProtectedMember
                records(self.env, Decision)._decide(question.sudo(), answer)  # pyright: ignore[reportPrivateUsage]
            question.invalidate_recordset()

        for headers in (self.headers, self.empty_headers):
            read = self.url_open("/decisions", headers=headers)  # pyright: ignore[reportUnknownMemberType]
            self.assertEqual(read.status_code, HTTPStatus.OK, read.text)
            found = read.json()["decisions"]
            self.assertEqual([row.pop("id") for row in found], [row["current_id"].id for row in (changed, settled)])
            self.assertEqual(
                found,
                [
                    {
                        "question": "Which name?",
                        "answer": "Shorten it",
                        "decided_at": "2026-12-29T21:03:00+00:00",
                        "product": "sample-one",
                        "step": None,
                        "replaced": {
                            "question": "Which name?",
                            "answer": "Keep it",
                            "decided_at": "2026-12-29T21:01:00+00:00",
                            "why": None,
                        },
                    },
                    {
                        "question": "Which day?",
                        "answer": "Friday",
                        "decided_at": "2026-12-29T21:02:00+00:00",
                        "product": None,
                        "step": "Fixture",
                        "replaced": None,
                    },
                ],
            )

    def test_a_seat_names_only_a_decision_in_force_on_a_product_it_holds(self) -> None:
        choices = [
            {"label": "Two hours", "outcome": "People stay signed in.", "recommended": True, "reason": "It is asked for."},
            {"label": "Keep it", "outcome": "Nothing changes."},
        ]
        about: dict[str, object] = {"why": "It matters.", "senior": "Check it.", "choices": choices}
        newer = about | {
            "subject": "Raise the timeout?",
            "step": "Fixture",
            "replaces_why": "People complain.",
            "choices": [choices[0], choices[1] | {"keeps": True}],
        }

        def ask(older: object) -> Response:
            return self._rpc("launchplane.question", "create", vals_list=[newer | {"replaces_id": older}])

        with patch("odoo.addons.launchplane.decisions.transcript_matches", return_value=False):
            questions = records(self.env, Question).create(
                [
                    about | {"subject": "Held?", "product_id": self.first.id},
                    about | {"subject": "Not held?", "product_id": self.second.id},
                ]
            )
            # noinspection PyProtectedMember
            held, unheld = (records(self.env, Decision)._decide(question, "Yes") for question in questions)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(ask(held.id).status_code, HTTPStatus.OK)
            hidden, missing = ask(unheld.id), ask(held.ids[0] + 100000)
            self.assertEqual((hidden.status_code, hidden.json()), (missing.status_code, missing.json()))
            self.assertEqual(hidden.status_code, HTTPStatus.FORBIDDEN)
            questions.invalidate_recordset()
            # noinspection PyProtectedMember
            records(self.env, Decision)._decide(questions[0], "No")  # pyright: ignore[reportPrivateUsage]
            late = ask(held.id)
        self.assertEqual(late.status_code, HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertIn("not in force", late.text)

    def test_only_a_seats_own_key_opens_the_seat_address_or_the_decisions(self) -> None:
        role = self.env.ref("launchplane.group_client")
        client = self.env["res.users"].create(
            {"name": "Client", "login": "seat-address-client", "group_ids": [fields.Command.set(role.ids)]}
        )
        people = [{"Authorization": f"Bearer {api_key(user)}"} for user in (self.env.ref("base.user_admin"), client)]
        for path, opened in (("/launchplane/seat", HTTPStatus.NO_CONTENT), ("/decisions", HTTPStatus.OK)):
            for headers, status in (
                (self.empty_headers, opened),
                *((person, HTTPStatus.FORBIDDEN) for person in people),
                ({"Authorization": "Bearer invented"}, HTTPStatus.UNAUTHORIZED),
                ({}, HTTPStatus.UNAUTHORIZED),
            ):
                with self.subTest(path=path, status=status):
                    self.assertEqual(self.url_open(path, headers=headers).status_code, status)  # pyright: ignore[reportUnknownMemberType]

    def test_a_replaced_or_disabled_key_is_refused_on_the_very_next_call(self) -> None:
        def status(key: str) -> int:
            return self.url_open("/launchplane/seat", headers={"Authorization": f"Bearer {key}"}).status_code  # pyright: ignore[reportUnknownMemberType]

        with TemporaryDirectory() as folder:
            Path(folder).chmod(0o700)
            keys: list[str] = []
            for name in ("first", "second"):
                path = Path(folder) / name
                manage_seat(self.env, seat_parameters().parse_args(["rotate", "sample-empty", "--key-file", str(path)]))
                keys.append(path.read_text().strip())
                self.assertEqual(status(keys[-1]), HTTPStatus.NO_CONTENT)
        self.assertEqual(status(keys[0]), HTTPStatus.UNAUTHORIZED)
        manage_seat(self.env, seat_parameters().parse_args(["disable", "sample-empty"]))
        self.assertEqual(status(keys[1]), HTTPStatus.UNAUTHORIZED)


class TestSeatLifecycle(TransactionCase):
    def test_saving_a_seat_role_on_an_administrator_or_director_is_refused(self) -> None:
        seat_role = self.env.ref(SEAT)
        for name, role in (("administrator", "base.group_system"), ("director", "launchplane.group_director")):
            with self.subTest(role=role):
                user = self.env["res.users"].create(
                    {"login": name, "name": name.title(), "group_ids": [fields.Command.set(self.env.ref(role).ids)]}
                )
                with cast(TestCase, self).assertRaisesRegex(ValidationError, "exclusive groups"), self.env.cr.savepoint():
                    user.write({"group_ids": [fields.Command.link(seat_role.ids[0])]})
                with cast(TestCase, self).assertRaisesRegex(ValidationError, "exclusive groups"), self.env.cr.savepoint():
                    seat_role.write({"user_ids": [fields.Command.link(user.ids[0])]})
                self.assertNotIn(seat_role, user["all_group_ids"])

    def test_each_key_command_changes_only_the_key_it_names_and_disabling_ends_both(self) -> None:
        parser = seat_parameters()
        keys = cast(Keys, cast(object, self.env["res.users.apikeys"]))

        def opens(path: Path, scope: str) -> int | None:
            # noinspection PyProtectedMember
            return keys._check_credentials(scope=scope, key=path.read_text().strip())  # pyright: ignore[reportPrivateUsage]

        with TemporaryDirectory() as directory:
            first, second = (Path(directory) / name for name in ("first", "second"))
            first_test, second_test = (path.with_name(f"{path.name}.test") for path in (first, second))
            manage_seat(self.env, parser.parse_args(["create", "fixture-seat", "Fixture Seat", "--key-file", str(first)]))
            seat = self.env["res.users"].search([("login", "=", "fixture-seat")], limit=1)
            self.assertEqual(seat["all_group_ids"], self.env.ref(SEAT)["all_implied_ids"])
            self.assertFalse(seat["launchplane_seat_product_ids"])
            self.assertFalse(self.env["res.users.apikeys"].search([("user_id", "=", seat.id), ("expiration_date", "!=", False)]))
            self.assertEqual({path.stat().st_mode & 0o777 for path in (first, first_test)}, {0o600})
            self.assertEqual((opens(first, SEAT_SCOPE), opens(first_test, TEST_KEY)), (seat.id, seat.id))
            self.assertEqual((opens(first, TEST_KEY), opens(first_test, SEAT_SCOPE)), (None, None))
            with cast(TestCase, self).assertRaises(FileExistsError), self.env.cr.savepoint():
                manage_seat(self.env, parser.parse_args(["rotate", "fixture-seat", "--key-file", str(first)]))
            self.assertEqual(opens(first, SEAT_SCOPE), seat.id)

            manage_seat(self.env, parser.parse_args(["rotate", "fixture-seat", "--key-file", str(second)]))
            self.assertFalse(second_test.exists())
            self.assertEqual((opens(first, SEAT_SCOPE), opens(second, SEAT_SCOPE)), (None, seat.id))
            self.assertEqual(opens(first_test, TEST_KEY), seat.id, "Replacing the live key locked the seat out of every copy.")

            manage_seat(self.env, parser.parse_args(["test-key", "fixture-seat", "--key-file", str(second)]))
            self.assertEqual((opens(first_test, TEST_KEY), opens(second_test, TEST_KEY)), (None, seat.id))
            self.assertEqual(opens(second, SEAT_SCOPE), seat.id)

            blocked = Path(directory) / "blocked"
            blocked.with_name("blocked.test").touch()
            with cast(TestCase, self).assertRaises(FileExistsError), self.env.cr.savepoint():
                manage_seat(self.env, parser.parse_args(["create", "half-seat", "Half Seat", "--key-file", str(blocked)]))
            self.assertFalse(blocked.exists())

            seat.write({"group_ids": [fields.Command.link(self.env.ref("launchplane.group_turn_capture").ids[0])]})
            manage_seat(self.env, parser.parse_args(["disable", "fixture-seat"]))
            self.assertFalse(seat["active"])
            self.assertEqual((opens(second, SEAT_SCOPE), opens(second_test, TEST_KEY)), (None, None))

    def test_upgrade_keeps_the_shared_user_and_key_and_assigns_its_existing_products(self) -> None:
        admin = self.env.ref("base.user_admin")
        product = self.env["launchplane.product"].create(
            {"name": "existing-registration", "client_id": admin["partner_id"].id, "responsible_id": admin.id}
        )
        seat = self.env["res.users"].create(
            {"name": "Existing seat", "login": "existing-seat", "group_ids": [fields.Command.set(self.env.ref(SEAT).ids)]}
        )
        key = api_key(seat)
        [module_version] = list((Path(__file__).resolve().parents[1] / "upgrades").glob("*/post-seat-products.py"))
        migrate = runpy.run_path(str(module_version))["migrate"]
        migrate(self.env.cr, "earlier release")
        seat.invalidate_recordset(["launchplane_seat_product_ids"])
        self.assertIn(product, seat["launchplane_seat_product_ids"])
        keys = cast(Keys, cast(object, self.env["res.users.apikeys"]))
        # noinspection PyProtectedMember
        self.assertEqual(keys._check_credentials(scope=SEAT_SCOPE, key=key), seat.id)  # pyright: ignore[reportPrivateUsage]
