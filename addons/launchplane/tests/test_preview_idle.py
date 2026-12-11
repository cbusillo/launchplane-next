import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.tests import TransactionCase

from launchplane.act import Stopped
from launchplane.host_secrets import HostSecrets
from launchplane.instance import BACK_SOON, InstanceState, ProxySeen, web_address_of
from launchplane.judge import Condition, Work
from launchplane.record import Gate, Refused, Stands
from launchplane.running import InstanceAnswer, LaneAnswer, RunningAnswer
from launchplane.telling import Witness

from .. import inventory, preview_idle
from ..hosts import Host
from ..reports import Product
from ..requests import LaneRegistration, MoveRequest, records
from ..store import RequestStore


class TestPreviewIdle(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        owner = self.env.ref("base.user_admin")
        self.product = records(self.env, Product).create(
            {"name": "idle-fixture", "client_id": owner["partner_id"].id, "responsible_id": owner.id, "description": {}}
        )
        self.lane = "preview-7"
        records(self.env, LaneRegistration).create({"product_id": self.product.id, "name": self.lane})
        self.store = RequestStore(self.env.registry, Gate(HostSecrets()))
        self.cutoff = datetime.now(UTC) - timedelta(days=1)
        case = cast(TestCase, self)
        case.enterContext(patch.object(self.store, "transaction", side_effect=lambda: nullcontext(self.env)))
        case.enterContext(patch.object(self.env.registry, "cursor", side_effect=lambda: nullcontext(self.env.cr)))

    def _request_pause(self) -> MoveRequest:
        preview_idle.queue_idle_pause(self.store, str(self.product.name), self.lane, self.cutoff)
        return records(self.env, MoveRequest).search(
            [("product_id", "=", self.product.id), ("lane", "=", self.lane)], order="id desc", limit=1
        )

    def test_a_preview_in_client_review_is_not_admitted_for_idle_pause(self) -> None:
        self.env["launchplane.merge.receipt"].create(
            {
                "repository": "fixture",
                "product_id": self.product.id,
                "change": 7,
                "base": "base",
                "head": "head",
                "tree": "tree",
                "target": "main",
                "reason": "Fixture review",
                "actor_id": self.env.uid,
                "review_until": datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=2),
                "finished": False,
            }
        )
        self.assertFalse(self._request_pause())

    def test_a_visit_after_admission_prevents_the_pause_from_starting(self) -> None:
        pause = self._request_pause()
        self.assertEqual(pause.work, Work.BEGIN_MAINTENANCE)
        host, proxy = Mock(), Mock()
        host.read_log_tail.return_value = json.dumps(
            {
                "RequestHost": web_address_of(str(self.product.name), self.lane),
                "StartUTC": datetime.now(UTC).isoformat(),
            }
        )
        proxy.read.return_value = ProxySeen(True, True)
        with cast(TestCase, self).assertRaises(Stopped):
            preview_idle.confirm_idle_pause(
                self.store, host, proxy, str(self.product.name), self.lane, Witness(generation=str(pause.generation))
            )

    def test_waking_an_idle_preview_uses_maintenance_without_replacing_the_lane(self) -> None:
        pause = self._request_pause()
        pause.stands = Stands.DONE
        with cast(TestCase, self).assertRaises(Refused):
            preview_idle.check_source_preview_available(self.env, self.product.ids[0], self.lane, BACK_SOON)

        host = Host(None, "fixture", "tcp://fixture.example:2376", Path("/fixture"), "")
        with patch.object(preview_idle, "lane_host", return_value=host):
            preview_idle.queue_wake(self.env, self.product, self.lane)
        requests = records(self.env, MoveRequest).search(
            [("product_id", "=", self.product.id), ("lane", "=", self.lane)], order="id desc"
        )
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0].work, Work.END_MAINTENANCE)
        self.assertEqual(requests[0]["lane_id"], pause["lane_id"])

        wake = requests[0]
        wake.write({"stands": Stands.DONE, "ended_at": datetime.now(UTC).replace(tzinfo=None)})
        self.assertEqual(self._request_pause(), wake)
        wake.ended_at = self.cutoff.replace(tzinfo=None) - timedelta(seconds=1)
        self.assertEqual(self._request_pause().work, Work.BEGIN_MAINTENANCE)

    def test_the_pr_link_names_the_observed_build_before_pause_and_after_wake(self) -> None:
        repository = "fixture/idle"
        image = f"ghcr.io/{repository}"
        build = f"{image}@sha256:{'a' * 64}"
        later = f"{image}@sha256:{'b' * 64}"
        self.product["description"] = {
            "publisher": {"repository": repository, "workflow": ".github/workflows/build.yml", "image": image}
        }
        product = str(self.product.name)
        key = product, self.lane
        number = int(self.lane.split("-")[1])
        pause = self._request_pause()
        # noinspection PyUnresolvedReferences
        self.env["ir.config_parameter"].set_str("web.base.url", "https://launchplane.example")  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        host = Host(None, "fixture", "tcp://fixture.example:2376", Path("/fixture"), "")

        def snapshot(serving: str | None, *, paused: bool = False) -> inventory.Snapshot:
            stopped = InstanceAnswer(
                product=product,
                lane=self.lane,
                build=build,
                container="fixture-web",
                state=InstanceState.STOPPED,
                networks=(),
                receives_visitors_for=None,
            )
            lane = LaneAnswer(
                product=product,
                lane=self.lane,
                condition=Condition.IN_MAINTENANCE if paused else Condition.GOOD,
                work=None,
                a_move_is_at_work=False,
                in_maintenance=paused,
                in_maintenance_since=None,
                findings=[],
                problems=[],
                release_under_way=[],
                left_unfinished=[],
                parts={},
            )
            reading = RunningAnswer(
                read_at=datetime.now(UTC),
                instances=[stopped] if paused else [],
                lanes=[lane],
                background_services=[],
                data_sets=[],
                networks=[],
                web_addresses=[],
                requests=[],
                cancels=[],
            )
            return inventory.Snapshot(
                reading.model_dump_json().encode(), {}, {key: self.product.ids[0]}, {key: serving} if serving else {}, {}, {}
            )

        with patch.object(inventory, "read_inventory") as observed:
            observed.return_value = snapshot(build)
            awake = preview_idle.preview_comments(self.env, host, {key})[repository, number]
            self.assertIn(f"https://launchplane.example{preview_idle.preview_link(product, number)}", awake)
            self.assertIn(build.split("@")[1], awake)
            pause.stands = Stands.DONE
            observed.return_value = snapshot(None, paused=True)
            paused = preview_idle.preview_comments(self.env, host, {key})[repository, number]
            self.assertIn("Paused", paused)
            self.assertIn(build.split("@")[1], paused)
            observed.return_value = snapshot(None)
            self.assertFalse(preview_idle.preview_comments(self.env, host, {key}))
            observed.return_value = snapshot(later)
            wake = preview_idle.preview_comments(self.env, host, {key})[repository, number]
            self.assertIn("Awake", wake)
            self.assertIn(later.split("@")[1], wake)
