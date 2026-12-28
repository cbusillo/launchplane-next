import json
import os
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo import api, fields, models
from odoo.orm.utils import SUPERUSER_ID
from odoo.tests import HttpCase
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]
from requests import Response

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.git_host import Publication
from launchplane.instance import DataSet, InstanceState, OnHost, ProxySeen, RunningInstance, Unread, web_address_of
from launchplane.judge import Work
from launchplane.proxy import TraefikProxy
from launchplane.record import Asked, Gate, Refused
from launchplane.secret_boundary import JsonValue
from launchplane.sizing import SIZE_SETTING, Size
from launchplane.workflow import Publisher

from .. import moves, operations, placement
from ..backup_work import production_backup_host
from ..boundary import process_secrets
from ..event_intake import admit_event
from ..hosts import Host, HostRecord, lane_host
from ..operations import Call, Operation, Reply, authentication, perform_for_actor
from ..reports import LIVE, Product
from ..requests import LaneRegistration, MoveRequest, records
from ..store import RequestStore, reserved_previews
from .test_boundary import reader_key


class TestPlacement(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.files = Path(TestCase.enterContext(self, TemporaryDirectory()))
        TestCase.enterContext(self, patch.dict(os.environ, LAUNCHPLANE_CONTAINER_HOST_CREDENTIALS=str(self.files)))
        self.source = self.make_host("source")
        self.target = self.make_host("target")
        self.client_partner = self.env["res.partner"].create({"name": "Placement Fixture Client"})
        self.product = self.make_product("placement-fixture", host_id=self.source.ids[0])
        self.registrations = records(self.env, LaneRegistration)
        self.running = RunningInstance(
            product=str(self.product.name),
            lane="testing",
            build=None,
            container="fixture-web",
            state=InstanceState.RUNNING,
            networks=(),
        )
        agent = self.user("placement-agent", "launchplane.group_agent")
        self.user("placement-admin", "base.group_system")
        self.agent_id = agent.ids[0]
        agent.write({"launchplane_seat_product_ids": [fields.Command.link(self.product.ids[0])]})
        self.token = reader_key(self.env, self.agent_id)
        self.connections = {name: Mock(spec=ContainerHost) for name in ("source", "target")}
        for host in self.connections.values():
            host.read_for_move.return_value = OnHost([], [], [])
            host.list_marked.return_value = []
        TestCase.enterContext(self, patch.object(Host, "connect", autospec=True, side_effect=self.connect))
        TestCase.enterContext(self, patch.object(operations, "call_operation", side_effect=self.deliver))
        self.routes = TestCase.enterContext(self, patch.object(TraefikProxy, "read", return_value=ProxySeen(False, False)))

    def make_product(self, name: str, **values: JsonValue) -> Product:
        return records(self.env, Product).create(
            {
                "name": name,
                "client_id": self.client_partner.ids[0],
                "responsible_id": self.env.uid,
                "description": {"health_path": "/"},
                **values,
            }
        )

    def user(self, login: str, groups: str) -> models.BaseModel:
        # noinspection PyUnnecessaryCast
        return cast(models.BaseModel, new_test_user(self.env, login=login, groups=groups))  # pyright: ignore[reportUnknownMemberType]

    def make_host(self, name: str) -> HostRecord:
        root = self.files / "hosts" / name
        leaf = root / "generation"
        leaf.mkdir(parents=True)
        (root / "current").symlink_to(leaf.name)
        (root / "approved").touch()
        (root / "address").write_text(f"tcp://{name}.example.invalid:2396")
        return records(self.env, HostRecord).create({"name": name})

    def connect(self, host: Host, *_args: object, **_kwargs: object) -> ContainerHost:
        return self.connections[host.name]

    # noinspection PyUnusedParameter
    @staticmethod
    def deliver(env: api.Environment, operation: Operation, arguments: dict[str, JsonValue], *, seconds: float) -> Reply:
        bearer, session_id = authentication()
        call = Call(operation=operation, user=env.uid, context={}, arguments=arguments, bearer=bearer, session_id=session_id)
        return perform_for_actor(env, call)

    def assign(
        self, lane: str = "testing", host: str = "target", *, token: str | None = None, product: str | None = None
    ) -> Response:
        return self.url_open(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            f"/lanes/{product or self.product.name}/{lane}/host",
            data=json.dumps({"host": host}),
            headers={"Authorization": f"Bearer {token or self.token}", "Content-Type": "application/json"},
        )

    def _testing(self) -> LaneRegistration:
        return self.registrations.search([("product_id", "=", self.product.id), ("name", "=", "testing")])

    def test_agent_assigns_and_repeats_without_changing_product_default_or_production(self) -> None:
        production = self.registrations.create({"product_id": self.product.id, "name": "production", "host_id": self.source.id})
        self.assertEqual(self.assign().status_code, 200)
        self.connections["target"].read_for_move.return_value = OnHost([self.running], [], [])
        self.assertEqual(self.assign().status_code, 200)
        self.assertEqual(self.assign(host="source").status_code, 409)
        self.assertEqual(self._testing()["host_id"], self.target)
        self.assertEqual(self.product["host_id"], self.source)
        self.assertEqual(production["host_id"], self.source)

    @staticmethod
    @contextmanager
    def _transaction(store: RequestStore) -> Generator[api.Environment]:
        with store.registry.cursor() as cr:
            yield api.Environment(cr, SUPERUSER_ID, {})

    def test_saving_production_settings_records_its_server_before_testing_goes_elsewhere(self) -> None:
        admin = reader_key(self.env, self.env["res.users"].search([("login", "=", "placement-admin")]).ids[0])
        self.assertFalse(production_backup_host(self.product))
        with (
            patch.object(moves, "read_admission_gate", return_value=Gate(process_secrets)),
            patch.object(RequestStore, "transaction", self._transaction),
        ):
            saved = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                f"/lanes/{self.product.name}/production/settings",
                json={SIZE_SETTING: None},
                headers={"Authorization": f"Bearer {admin}"},
            )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.assign().status_code, 200)
        self.assertEqual(production_backup_host(self.product), self.source)
        self.assertEqual(self._testing()["host_id"], self.target)

    def test_seat_json2_assigns_its_product_with_the_same_bearer(self) -> None:
        response: Response = self.url_open(  # pyright: ignore[reportUnknownMemberType]
            "/json/2/launchplane.product/assign_lane_host",
            json={"ids": self.product.ids, "lane": "testing", "host": "target"},
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._testing()["host_id"], self.target)

    def test_seat_cannot_place_another_seats_product_by_name_or_id(self) -> None:
        outside = self.make_product("another-placement")
        other = self.user("other-placement-seat", "launchplane.group_agent")
        other.write({"launchplane_seat_product_ids": [fields.Command.link(outside.ids[0])]})

        hidden = self.assign(product=str(outside.name))
        missing = self.assign(product="no-such-placement-product")
        self.assertEqual(hidden.status_code, 403)
        self.assertEqual((hidden.status_code, hidden.json()), (missing.status_code, missing.json()))

        results: list[tuple[int, dict[str, object]]] = []
        for product_id in (outside.ids[0], outside.ids[0] + 100000):
            response: Response = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                "/json/2/launchplane.product/assign_lane_host",
                json={"ids": [product_id], "lane": "testing", "host": "target"},
                headers={"Authorization": f"Bearer {self.token}"},
            )
            results.append((response.status_code, response.json()))
        self.assertEqual(results[0][0], 403)
        self.assertEqual(results[0], results[1])
        self.connections["target"].read_for_move.assert_not_called()
        self.assertFalse(self.registrations.search([("product_id", "=", outside.id)]))

    def test_an_attached_host_can_take_its_first_placement_without_showing_host_details(self) -> None:
        search: Response = self.url_open(  # pyright: ignore[reportUnknownMemberType]
            "/json/2/launchplane.host/search",
            json={"domain": [("id", "=", self.target.id)]},
            headers={"Authorization": f"Bearer {self.token}"},
        )
        self.assertEqual((search.status_code, search.json()), (200, []))

        assigned = self.assign()
        self.assertEqual((assigned.status_code, assigned.json()), (200, {"host": "target"}))
        self.assertEqual(self._testing()["host_id"], self.target)

    def test_seat_cannot_distinguish_an_unheld_hosts_name_from_an_absent_one(self) -> None:
        self.make_product("outside-placement-fixture", host_id=self.target.ids[0])

        hidden = self.assign()
        missing = self.assign(host="not-attached")
        self.assertEqual(hidden.status_code, 422)
        self.assertEqual(hidden.json(), missing.json())
        self.connections["source"].read_for_move.assert_not_called()
        self.connections["target"].read_for_move.assert_not_called()
        self.assertFalse(self._testing())

    def test_default_host_placement_follows_implicit_assignments(self) -> None:
        self.make_product("other-default-fixture")
        with patch.dict(os.environ, LAUNCHPLANE_DEFAULT_HOST="target"):
            hidden = self.assign()
            missing = self.assign(host="not-attached")
            self.assertEqual((hidden.status_code, hidden.json()), (missing.status_code, missing.json()))
            self.product.write({"host_id": False})
            self.assertEqual(self.assign().status_code, 200)

    def test_administrator_assigns_empty_preview_from_the_product_form(self) -> None:
        self.authenticate("placement-admin", "placement-admin")  # pyright: ignore[reportUnknownMemberType]
        response: Response = self.url_open(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            "/web/dataset/call_kw/launchplane.product/assign_lane_host",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "call",
                    "params": {
                        "model": "launchplane.product",
                        "method": "assign_lane_host",
                        "args": [[self.product.id], "preview-17", "target"],
                        "kwargs": {},
                    },
                }
            ),
            headers={"Content-Type": "application/json"},
        )
        self.assertNotIn("error", response.json())
        preview = self.registrations.search([("product_id", "=", self.product.id), ("name", "=", "preview-17")])
        self.assertEqual(preview["host_id"], self.target)
        self.assertFalse(self._testing())

    def test_production_and_other_lanes_refuse_placement(self) -> None:
        for lane in ("production", "preview-0", "custom"):
            with self.subTest(lane=lane):
                self.assertEqual(self.assign(lane).status_code, 422)
        self.assertFalse(self.registrations.search([("product_id", "=", self.product.id)]))

    def test_unknown_and_detached_hosts_refuse(self) -> None:
        self.assertEqual(self.assign(host="unknown").status_code, 422)
        (self.files / "hosts" / "target" / "approved").unlink()
        reply = self.assign()
        self.assertEqual(reply.status_code, 422)
        self.assertIn("detached", reply.json()["error"])
        self.assertFalse(self._testing())

    def test_refuses_unfinished_request_before_reading_hosts(self) -> None:
        pending = records(self.env, MoveRequest).create(
            {"product_id": self.product.id, "product": self.product.name, "lane": "testing", "work": Work.MOVE}
        )
        reply = self.assign()
        self.assertEqual(reply.status_code, 409)
        self.assertIn(str(pending.id), reply.json()["error"])
        self.connections["source"].read_for_move.assert_not_called()
        self.assertFalse(self._testing())

    def test_refuses_a_lane_with_a_worker_turn(self) -> None:
        with patch.object(placement, "try_lane_turn", return_value=False):
            reply = self.assign()
        self.assertEqual(reply.status_code, 409)
        self.assertIn("current work", reply.json()["error"])
        self.assertFalse(self._testing())

    def test_refuses_running_instance_on_source_or_destination(self) -> None:
        for name in self.connections:
            with self.subTest(host=name):
                self.connections[name].read_for_move.return_value = OnHost([self.running], [], [])
                reply = self.assign()
                self.assertEqual(reply.status_code, 409)
                self.assertIn("instance", reply.json()["error"])
                self.connections[name].read_for_move.return_value = OnHost([], [], [])
        self.assertFalse(self._testing())

    def test_refuses_a_paused_lane_instead_of_leaving_its_container_behind(self) -> None:
        paused = self.running.model_copy(update={"state": InstanceState.STOPPED})
        self.connections["source"].read_for_move.return_value = OnHost([paused], [], [])
        reply = self.assign()
        self.assertEqual(reply.status_code, 409)
        self.assertIn("Retire", reply.json()["error"])
        self.assertFalse(self._testing())

    def test_refuses_a_retained_route_even_without_an_instance(self) -> None:
        address = web_address_of(str(self.product.name), "testing")
        route = Unread(asked="testing route", why="cannot identify the target")
        self.routes.side_effect = [ProxySeen(False, False), ProxySeen(False, False, written={address: route})]
        reply = self.assign()
        self.assertEqual(reply.status_code, 409)
        self.assertIn("route", reply.json()["error"])
        self.assertFalse(self._testing())

    def test_bot_keeps_its_testing_lane_with_production_and_has_no_preview(self) -> None:
        self.product.write({"description": {"single_instance": True, "health_path": "/health"}})
        for lane in ("testing", "preview-17"):
            with self.subTest(lane=lane):
                response = self.assign(lane)
                self.assertEqual(response.status_code, 409)
                self.assertIn("single-instance", response.json()["error"])
        self.assertFalse(self.registrations.search([("product_id", "=", self.product.id)]))

    def test_first_deploy_retains_the_placed_lanes_declared_size(self) -> None:
        size = Size(cpu_millis=700, memory_mib=512)
        self.product.write({"description": {SIZE_SETTING: size.model_dump()}})
        self.assertEqual(self.assign().status_code, 200)
        store = RequestStore(self.env.registry, Gate(process_secrets), host_id=self.target.ids[0])
        asked = Asked(product=str(self.product.name), lane="testing", work=Work.MOVE, build="fixture")
        description = store.description(self.product)
        selection = store.testing_move_selection(self.product, description)
        request = store.new_request(
            self.env,
            asked,
            self.product,
            description,
            self.agent_id,
            "fixture",
            event=False,
            agent_move=True,
            testing_selection=selection,
        )
        self.assertEqual(request["applied_settings"], {SIZE_SETTING: size.model_dump()})
        self.assertEqual(description.with_testing_settings(store.move_settings(request)).testing_settings, {})

    def test_the_record_of_a_closed_change_follows_its_preview_to_the_server_that_holds_it(self) -> None:
        from ..event_intake import follow_preview

        product, source, target = self.product.ids[0], self.source.ids[0], self.target.ids[0]
        lane = self.registrations.create({"product_id": product, "name": "preview-41", "host_id": source})
        follow_preview(self.env, product, "preview-41", [target, source])
        self.assertEqual(lane["host_id"], self.source, "It is retired where the record says before the other copy.")
        follow_preview(self.env, product, "preview-41", [target])
        self.assertEqual(lane["host_id"], self.target)
        moves = records(self.env, MoveRequest)
        moves.create({"product": self.product.name, "product_id": product, "lane": "preview-41", "work": Work.MOVE})
        follow_preview(self.env, product, "preview-41", [source])
        self.assertEqual(lane["host_id"], self.target, "Work that has not ended keeps its server.")

    def test_placing_empty_previews_does_not_enqueue_close_checks(self) -> None:
        for number in range(1, 7):
            self.assertEqual(self.assign(f"preview-{number}").status_code, 200)
        settings_only = self.registrations.create({"product_id": self.product.id, "name": "preview-20", "host_id": self.source.id})
        self.assertEqual(reserved_previews(self.env, self.product.ids[0]), {str(settings_only.name)})
        store = RequestStore(self.env.registry, Gate(process_secrets), host_id=self.target.ids[0])
        asked = Asked(product=str(self.product.name), lane="preview-6", work=Work.MOVE, build="fixture")
        store.new_request(
            self.env, asked, self.product, store.description(self.product), self.agent_id, "fixture", event=False, agent_move=True
        )
        self.assertEqual(reserved_previews(self.env, self.product.ids[0]), {str(settings_only.name), asked.lane})

    def _preview_server(self) -> str | None:
        host = lane_host(self.env, str(self.product.name), "preview-6")
        return host.name if host else None

    def test_a_preview_opens_on_testings_server_without_a_placement(self) -> None:
        self.assertEqual(self._preview_server(), "source")
        self.assertEqual(self.assign().status_code, 200)
        self.assertEqual(self._preview_server(), "target")

        store = RequestStore(self.env.registry, Gate(process_secrets), host_id=self.target.ids[0])
        asked = Asked(product=str(self.product.name), lane="preview-6", work=Work.MOVE, build="fixture")
        request = store.new_request(
            self.env, asked, self.product, store.description(self.product), self.agent_id, "fixture", event=True, agent_move=False
        )
        self.assertEqual((request["host_id"], request["lane_id"]["host_id"]), (self.target, self.target))

        self.assertEqual(self.assign("preview-7", "source").status_code, 200)
        elsewhere = lane_host(self.env, str(self.product.name), "preview-7")
        self.assertEqual(elsewhere.name if elsewhere else None, "source")

    def test_a_preview_uses_the_products_host_when_testing_has_no_server(self) -> None:
        self.registrations.create({"product_id": self.product.id, "name": "testing"})
        settings_only = self.registrations.create({"product_id": self.product.id, "name": "preview-6"})
        self.assertEqual(self._preview_server(), "source")
        self._testing().write({"host_id": self.target.id})
        self.assertEqual(self._preview_server(), "target")
        settings_only.write({"host_id": self.source.id})
        self.assertEqual(self._preview_server(), "source")

    def test_a_lane_registered_without_a_server_is_still_on_the_default_one(self) -> None:
        self.registrations.create({"product_id": self.product.id, "name": "testing"})
        with patch.dict(os.environ, LAUNCHPLANE_DEFAULT_HOST="target"):
            self.assertEqual(self._preview_server(), "target")
            self.registrations.create({"product_id": self.product.id, "name": "preview-6"})
            self._testing().write({"host_id": self.source.id})
            self.assertEqual(self._preview_server(), "target")

    def test_a_preview_event_waits_and_names_the_preview_when_no_server_is_chosen(self) -> None:
        self.product.write({"host_id": False})
        publication = Publication(7, 1, "registry.example/shop@sha256:" + "a" * 64)
        source = Publisher("example/shop", ".github/workflows/publish.yml", "registry.example/shop")
        with (
            patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)),
            patch.dict(os.environ, LAUNCHPLANE_DEFAULT_HOST=""),
            cast(TestCase, self).assertRaisesRegex(Refused, "preview-6"),
        ):
            admit_event(self.env.registry, str(self.product.name), self.product.ids[0], source, "preview-6", publication)

    def test_refuses_retained_lane_data_without_a_running_instance(self) -> None:
        pair = DataSet(product=str(self.product.name), lane="testing", data_set="retained", networks=(), databases=(), volumes=())
        self.connections["source"].read_for_move.return_value = OnHost([], [], [pair])
        reply = self.assign()
        self.assertEqual(reply.status_code, 409)
        self.assertIn("data set", reply.json()["error"])
        self.assertFalse(self._testing())

    def test_agent_cannot_choose_a_live_production_host(self) -> None:
        live = self.make_product("live-fixture", production_use=LIVE)
        self.registrations.create({"product_id": live.id, "name": "production", "host_id": self.target.id})
        self.env["res.users"].browse(self.agent_id).write({"launchplane_seat_product_ids": [fields.Command.link(live.ids[0])]})
        response = self.assign()
        self.assertEqual(response.status_code, 409)
        self.assertIn("Live production", response.json()["error"])
        self.assertFalse(self._testing())

    def test_non_operator_and_unreadable_host_refuse(self) -> None:
        staff = self.user("placement-staff", "launchplane.group_staff")
        self.assertEqual(self.assign(token=reader_key(self.env, staff.ids[0])).status_code, 403)
        self.connections["target"].read_for_move.side_effect = ContainerHostError("unreadable")
        self.assertEqual(self.assign().status_code, 503)
        self.assertFalse(self._testing())
