import json
from datetime import UTC, datetime, timedelta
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
    HostNetwork,
    InstanceState,
    LoadedRoute,
    Mount,
    OnHost,
    ProxySeen,
    Reading,
    RouteStatus,
    RunningInstance,
    web_address_of,
)
from launchplane.judge import judge, web_addresses_judged
from launchplane.product import Product
from launchplane.running import running_answer

from .. import inventory
from ..people import visible_products
from ..provenance import recorded_volume
from ..status import select_products


class TestRunning(TransactionCase):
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
                read.return_value = inventory.Snapshot(json.dumps(snapshot).encode(), {}, {}, {}, {}, {}, proxy_runs=True)
                self.assertEqual(model.search_count([]), 0)
                snapshot[collection] = [{"product": "fixture", "lane": "testing", field: "from-host"}]
                read.return_value = inventory.Snapshot(json.dumps(snapshot).encode(), {}, {}, {}, {}, {}, proxy_runs=True)
                self.assertEqual(model.search([])[field], "from-host")
                for operation in ("create", "write", "unlink"):
                    self.assertFalse(model.has_access(operation), operation)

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
            return inventory.Snapshot(body, {}, owners, {}, {}, {}, proxy_runs=True)

        with patch.object(inventory, "read_snapshot", side_effect=live_rows):
            lanes = self.env["launchplane.lane"].search([])
            self.assertEqual(set(lanes.mapped("product")), {"assigned", "private"})
            self.assertEqual(lanes.filtered_domain([("product", "=", "assigned")]).with_user(client)["product"], "assigned")
            with cast(TestCase, self).assertRaises(AccessError):
                lanes.filtered_domain([("product", "=", "private")]).with_user(client).read(["product"])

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
