import json
from contextlib import nullcontext

# noinspection PyPackageRequirements
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from typing import cast
from unittest import TestCase
from unittest.mock import patch

from odoo import api, fields
from odoo.exceptions import AccessError
from odoo.tests import HttpCase, TransactionCase, tagged  # pyright: ignore[reportUnknownVariableType]

from launchplane.act import Status
from launchplane.instance import (
    Conflicting,
    DataSet,
    DataSetDatabase,
    HostNetwork,
    InstanceState,
    LaneReading,
    LaneRoute,
    LoadedRoute,
    Mount,
    OnHost,
    ProxySeen,
    Reading,
    RouteStatus,
    RunningBackgroundService,
    RunningInstance,
    web_address_of,
)
from launchplane.judge import judge, web_addresses_judged
from launchplane.product import Product
from launchplane.record import Gate
from launchplane.running import running_answer
from launchplane.sizing import Limit, Size

from .. import inventory
from ..boundary import process_secrets
from ..people import visible_products
from ..provenance import recorded_volume
from ..sizing_status import lane_parts, sizing_label
from ..status import select_products
from ..store import RequestStore


class TestRunning(TransactionCase):
    def test_production_reports_the_serving_size_and_uncapped_background_service(self) -> None:
        old = Size(cpu_millis=2000, memory_mib=4096)
        saved = Size(cpu_millis=3000, memory_mib=4096)
        state = InstanceState.RUNNING
        lane = LaneReading(
            "fixture",
            "production",
            LaneRoute(LoadedRoute("web", RouteStatus.ENABLED), None),
            instances=(
                RunningInstance(
                    product="fixture",
                    lane="production",
                    build="same",
                    container="web",
                    state=state,
                    networks=(),
                    data_set="copy",
                    size_mark=old.mark,
                ),
            ),
            background_services=(
                RunningBackgroundService(
                    product="fixture",
                    lane="production",
                    build="same",
                    container="jobs",
                    state=state,
                    networks=(),
                    instance="web",
                    running_for_seconds=1,
                ),
            ),
            data_sets=(
                DataSet(
                    product="fixture",
                    lane="production",
                    data_set="copy",
                    networks=(),
                    volumes=(),
                    databases=(DataSetDatabase(container="db", state=state, networks=()),),
                ),
            ),
        )
        parts = lane_parts(lane)
        web, db = old.parts(database=True)
        serving = {"web": web, "db": db, "jobs": Limit(0, 0)}
        status = sizing_label(lane, parts, serving, saved)
        self.assertIn(f"Web {web.label}", status)
        self.assertIn("Background service Uncapped", status)
        self.assertNotIn(saved.label, status)
        self.assertNotIn("Next deploy", status)
        web, db = saved.parts(database=True)
        updated = {"web": web, "db": db, "jobs": Limit(0, 0)}
        self.assertNotIn("Pending", sizing_label(lane, parts, updated, saved))
        self.assertIn("PostgreSQL Not enforced", sizing_label(lane, parts, updated | {"db": None}, saved))

    def test_admin_lists_follow_each_read_and_allow_no_writes(self) -> None:
        admin = self.env.ref("base.user_admin")
        for action, collection, field in (
            ("action_lanes", "lanes", "lane"),
            ("action_instances", "instances", "container"),
            ("action_data_sets", "data_sets", "data_set"),
        ):
            model_name = self.env.ref(f"launchplane.{action}")["res_model"]
            model = self.env[model_name].with_user(admin)
            with self.subTest(action=action), patch.object(inventory, "read_snapshot") as read:
                snapshot: dict[str, list[dict[str, str]]] = {"lanes": [], "instances": [], "data_sets": [], "web_addresses": []}
                read.return_value = inventory.Snapshot(json.dumps(snapshot).encode(), {}, {}, {}, {}, {})
                self.assertEqual(model.search_count([]), 0)
                snapshot[collection] = [{"product": "fixture", "lane": "testing", field: "from-host"}]
                read.return_value = inventory.Snapshot(json.dumps(snapshot).encode(), {}, {}, {}, {}, {})
                self.assertEqual(model.search([])[field], "from-host")
                for operation in ("create", "write", "unlink"):
                    self.assertFalse(model.has_access(operation), operation)

    def test_servers_are_read_side_by_side_for_the_same_caller_and_a_dead_one_is_named(self) -> None:
        everyone_asked = Barrier(3, timeout=10)
        caller = ContextVar("caller", default="nobody")
        empty = inventory.read_hosts(self.env, set())

        def read(_env: object, _products: object, target: SimpleNamespace) -> inventory.Snapshot:
            everyone_asked.wait()
            if target.name == "dead":
                raise inventory.InventoryUnavailable("No answer.")
            return replace(empty, lanes={(target.name, caller.get()): 1})

        def connection(row: SimpleNamespace) -> SimpleNamespace:
            return row

        caller.set("signed in")
        rows = [SimpleNamespace(name=name) for name in ("first", "dead", "last")]
        with (
            patch.object(inventory, "inventory_hosts", return_value=rows),
            patch.object(inventory, "host_connection", side_effect=connection),
            patch.object(inventory, "read_from_host", side_effect=read),
        ):
            snapshot = inventory.read_hosts(self.env, None)
        self.assertEqual(set(snapshot.lanes), {("first", "signed in"), ("last", "signed in")})
        self.assertEqual(json.loads(snapshot.body)["host_errors"], {"dead": "No answer."})

    def test_a_privileged_lane_read_does_not_grant_a_client_the_other_products_row(self) -> None:
        group = self.env.ref("launchplane.group_client")
        admin = self.env.ref("base.user_admin")
        client = self.env["res.users"].create(
            {"name": "Client", "login": "inventory-client", "group_ids": [fields.Command.set(group.ids)]}
        )
        products = self.env["launchplane.product"].create(
            [
                {"name": "assigned", "client_id": client["partner_id"].id, "responsible_id": admin.id},
                {"name": "private", "client_id": admin["partner_id"].id, "responsible_id": admin.id},
            ]
        )

        def live_rows(env: api.Environment) -> inventory.Snapshot:
            visible = visible_products(env)
            owners: dict[tuple[str, str], int | None] = {}
            for product in products:
                if visible is None or product.id in visible:
                    owners[product["name"], "testing"] = product.ids[0]
            marks = [{"product": name, "lane": lane} for name, lane in owners]
            body = json.dumps({"lanes": marks, "instances": [], "web_addresses": [], "data_sets": []}).encode()
            return inventory.Snapshot(body, {}, owners, {}, {}, {})

        with patch.object(inventory, "read_snapshot", side_effect=live_rows):
            lanes = self.env["launchplane.lane"].search([])
            self.assertEqual(set(lanes.mapped("product")), {"assigned", "private"})
            self.assertEqual(lanes.filtered_domain([("product", "=", "assigned")]).with_user(client)["product"], "assigned")
            with cast(TestCase, self).assertRaises(AccessError):
                lanes.filtered_domain([("product", "=", "private")]).with_user(client).read(["product"])

    def test_live_parts_of_a_reassigned_product_are_still_selected_for_probes(self) -> None:
        group = self.env.ref("launchplane.group_client")
        admin = self.env.ref("base.user_admin")
        client = self.env["res.users"].create(
            {"name": "New Client", "login": "reassigned-inventory", "group_ids": [fields.Command.set(group.ids)]}
        )
        product = self.env["launchplane.product"].create(
            {"name": "assigned", "client_id": admin["partner_id"].id, "responsible_id": admin.id}
        )
        row = self.env["launchplane.request"].create(
            {
                "product": "assigned",
                "product_id": product.id,
                "lane": "testing",
                "work": "moving",
                "release_client_id": admin["partner_id"].id,
                "release_changes": "Previous release",
                "release_asked_by_id": admin.id,
            }
        )
        product["client_id"] = client["partner_id"]
        new_client = self.env(user=client.ids[0], su=False)
        store = RequestStore(self.env.registry, Gate(process_secrets), new_client)
        part = RunningInstance(
            product="assigned",
            lane="testing",
            build="page",
            container="web",
            state=InstanceState.RUNNING,
            networks=(),
            generation=row["generation"],
        )
        with patch.object(store, "transaction", return_value=nullcontext(new_client)):
            self.assertEqual(inventory.visible_generations(store, OnHost([part], [], [], []), {product.ids[0]}), {row["generation"]})

    def test_a_recreated_volume_cannot_inherit_an_earlier_creation_receipt(self) -> None:
        start = datetime(2026, 1, 1, microsecond=500_000, tzinfo=UTC)
        end = start + timedelta(seconds=2)
        windows = [(start.replace(tzinfo=None), end.replace(tzinfo=None))]
        first = start.replace(tzinfo=UTC, microsecond=0)
        self.assertTrue(recorded_volume(first, windows))
        self.assertFalse(recorded_volume(first - timedelta(seconds=1), windows))
        self.assertFalse(recorded_volume(first + timedelta(seconds=3), windows))
        self.assertFalse(recorded_volume(None, windows))

    def test_data_set_parts_from_different_registrations_are_staff_only(self) -> None:
        data = DataSet(
            product="same",
            lane="testing",
            data_set="pair",
            networks=(),
            volumes=("retained",),
            databases=(),
            generation="current",
            other_generations=("older",),
        )
        reading = Reading(datetime.now(UTC), ProxySeen(False, False), OnHost([], [], [data]))
        current = {("same", "testing", "current"): 2}
        self.assertFalse(select_products(reading, current).parts.data_sets)
        current[("same", "testing", "older")] = 2
        self.assertEqual(select_products(reading, current).parts.data_sets, [data])

    def test_a_crossed_route_or_mount_reports_the_conflict_without_identifying_the_other_product(self) -> None:
        owned = RunningInstance(
            product="own",
            lane="testing",
            build="one",
            data_set="foreign-data",
            container="web",
            generation="owned-move",
            state=InstanceState.RUNNING,
            networks=("foreign-network",),
            mounts=(Mount(source="foreign-volume", path="/files"),),
        )
        peer = owned.model_copy(
            update={"product": "peer", "generation": "peer-move", "container": "foreign-web", "networks": (), "mounts": ()}
        )
        network = HostNetwork(name="foreign-network", is_quiet=False)
        data = DataSet(
            product="peer", lane="testing", data_set="foreign-data", networks=(network,), volumes=("foreign-volume",), databases=()
        )
        address = web_address_of("own", "testing")
        routes = Conflicting(
            "Where the address leads",
            (
                LoadedRoute("web", RouteStatus.ENABLED, "own-router"),
                LoadedRoute("foreign-web", RouteStatus.ENABLED, "foreign-router"),
            ),
        )
        source = Reading(
            datetime.now(UTC), ProxySeen(True, True, loaded={address: routes}), OnHost([owned, peer], [], [data], [network])
        )
        shown = select_products(source, {("own", "testing", "owned-move"): 1})
        lane = judge(shown.lane("own", "testing"), Product(), None)
        answer = running_answer(Status(shown, [lane], web_addresses_judged(shown)))
        self.assertEqual(answer.web_addresses[0].says, "conflicting")
        self.assertEqual(answer.instances[0].mounts[0].path, "/files")
        self.assertEqual(len(answer.instances[0].networks), 1)
        self.assertNotIn("foreign-", answer.model_dump_json())


@tagged("post_install", "-at_install")
class TestRequestVisibility(HttpCase):
    def test_a_signed_in_admin_without_a_bearer_gets_no_request_history(self) -> None:
        self.env["launchplane.request"].create(
            {"product": "example", "lane": "testing", "work": "moving", "build": "page", "stands": "working", "asked_by": "test"}
        )
        self.authenticate(self.env.ref("base.user_admin")["login"], "test")  # pyright: ignore[reportUnknownMemberType]
        response = self.url_open("/requests")  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "Sign in to see requests."})
