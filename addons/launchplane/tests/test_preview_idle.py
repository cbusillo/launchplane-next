import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.tests import TransactionCase

from launchplane.act import Lanes, Stopped
from launchplane.git_host import Publication
from launchplane.host_secrets import HostSecrets
from launchplane.instance import (
    BACK_SOON,
    DataSet,
    InstanceState,
    LaneBuild,
    LaneReading,
    LaneRoute,
    LoadedRoute,
    OnHost,
    ProxySeen,
    Reading,
    RouteStatus,
    RunningInstance,
    WrittenRoute,
    web_address_of,
)
from launchplane.judge import Work
from launchplane.record import Asked, Gate, RecordError, Stands
from launchplane.telling import Witness
from launchplane.workflow import Publisher

from .. import preview_idle
from ..hosts import Host
from ..reports import Product
from ..requests import LaneRegistration, MoveRequest, records
from ..self_move import BedLanes
from ..store import EVENT_ACTOR, PreviewPaused, RequestStore, check_event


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

    def test_an_open_review_does_not_keep_an_abandoned_preview_awake(self) -> None:
        self.env["launchplane.merge.receipt"].create(
            {
                "repository": "fixture",
                "product_id": self.product.id,
                "change": 7,
                "base": "base",
                "head": "head",
                "client_id": self.product["client_id"].id,
                "target": "main",
                "reason": "Fixture review",
                "actor_id": self.env.uid,
                "preview_build": "fixture-build",
                "finished": False,
            }
        )
        self.assertTrue(self._request_pause())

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

    def test_a_preview_move_routes_the_address_people_can_open(self) -> None:
        self.product.preview_address = "https://idle-preview.example"
        lanes = BedLanes(Mock(), Mock(), self.store)
        target = LaneBuild(product=str(self.product.name), lane=self.lane, build="fixture-build")
        with patch.object(lanes, "preview_lane"), patch.object(lanes, "new_preview") as opened:
            lanes.move(target, "generation", 1)
        self.assertEqual(opened.call_args.args[0].public_host, "pr-7.idle-preview.example")

    def test_closing_a_change_deletes_only_data_this_product_made(self) -> None:
        product = str(self.product.name)
        requests = records(self.env, MoveRequest)
        base = {"product": product, "product_id": self.product.id, "lane": self.lane}
        moved = requests.create(base | {"work": Work.MOVE, "stands": Stands.DONE})
        closed = requests.create(base | {"work": Work.RETIRE, "asked_by": EVENT_ACTOR})
        asked = requests.create(base | {"work": Work.RETIRE, "asked_by_id": self.env.uid, "stands": Stands.DONE})
        lanes = BedLanes(Mock(), Mock(), self.store)

        def deletes(retirement: MoveRequest, made_by: str) -> bool:
            data = DataSet(product=product, lane=self.lane, data_set="d1", networks=(), volumes=(), databases=(), generation=made_by)
            reading = Reading(self.cutoff, ProxySeen(True, True), OnHost([], [], [data]))
            with patch.object(lanes, "read", return_value=reading), patch.object(Lanes, "retire") as retire:
                lanes.retire(product, self.lane, witness=Witness(generation=str(retirement.generation)))
            return bool(retire.call_args.kwargs["delete_all_data"])

        self.assertTrue(deletes(closed, str(moved.generation)))
        self.assertFalse(deletes(closed, "made-by-another-registration"))
        self.assertFalse(deletes(asked, str(moved.generation)), "A retire someone asks for keeps the data.")

    def test_one_unavailable_pause_admission_leaves_other_previews_working(self) -> None:
        host, proxy = Mock(), Mock()
        proxy.read.return_value = ProxySeen(True, True)
        product = str(self.product.name)
        visit = (self.cutoff - timedelta(minutes=1)).isoformat()
        lanes = {self.lane, "preview-8"}
        host.read_log_tail.return_value = "\n".join(
            json.dumps({"RequestHost": web_address_of(product, lane), "StartUTC": visit}) for lane in sorted(lanes)
        )
        with patch.object(preview_idle, "queue_idle_pause", side_effect=[RecordError("Database interruption"), None]) as queue:
            preview_idle.queue_host_pauses(Event(), host, proxy, self.store, {(product, lane) for lane in lanes}, self.cutoff)
        self.assertEqual({call.args[2] for call in queue.call_args_list}, lanes)

    def test_waking_an_idle_preview_uses_maintenance_without_replacing_the_lane(self) -> None:
        pause = self._request_pause()
        pause.stands = Stands.DONE
        self.assertTrue(preview_idle.is_paused_preview(self.env, self.product.ids[0], self.lane))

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

    def test_only_the_current_unheld_idle_route_can_clear_after_its_instance_disappears(self) -> None:
        pause = self._request_pause()
        pause.stands = Stands.DONE
        pause.flush_recordset(["stands"])
        route = LaneRoute(
            LoadedRoute(BACK_SOON, RouteStatus.ENABLED), WrittenRoute(BACK_SOON, datetime.now(UTC), "idle", str(pause.generation))
        )
        product = str(self.product.name)
        reading = LaneReading(product, self.lane, route)
        asked = Asked(product=product, lane=self.lane, work=Work.MOVE, run=1)
        check_event(self.env, self.product, asked, Publication(1, 1, "next"), reading, pause.browse())

        move = self.store.new_request(
            self.env, asked, self.product, self.store.description(self.product), self.env.uid, "next", event=True, agent_move=False
        )
        host, proxy = Mock(), Mock()
        host.read.return_value = OnHost([], [], [])
        address = reading.web_address
        proxy.read.return_value = ProxySeen(
            True,
            True,
            {address: WrittenRoute(BACK_SOON, datetime.now(UTC), "idle", str(pause.generation))},
            {address: LoadedRoute(BACK_SOON, RouteStatus.ENABLED)},
        )
        lanes = BedLanes(host, proxy, self.store)
        witness = Witness(generation=str(move.generation), attempt=1)
        target = LaneBuild(product=product, lane=self.lane, build="next")
        pause["lane_id"].write({"hold_since": self.cutoff.replace(tzinfo=None)})
        with cast(TestCase, self).assertRaises(Stopped):
            lanes.preview_lane(target, witness.generation, witness)
        proxy.edit.assert_not_called()
        pause["lane_id"].write({"hold_since": False})
        pause.stands = Stands.FAILED
        with cast(TestCase, self).assertRaises(Stopped):
            lanes.preview_lane(target, witness.generation, witness)
        proxy.edit.assert_not_called()
        pause.stands = Stands.DONE
        pause.flush_recordset(["stands"])
        with patch.object(lanes, "new_preview", return_value=Mock()) as rebuild:
            lanes.move(target, witness.generation, witness.attempt, witness)
        rebuild.assert_called_once()
        proxy.await_route.assert_called_once_with(address, None)

    def test_a_pause_preserves_the_observed_build_and_only_defers_a_new_publication(self) -> None:
        source = Publisher("fixture/idle", ".github/workflows/build.yml", "example.com/idle")
        build = f"{source.image}@sha256:{'a' * 64}"
        later = f"{source.image}@sha256:{'b' * 64}"
        product = str(self.product.name)
        move = records(self.env, MoveRequest).create(
            {
                "product": product,
                "product_id": self.product.id,
                "lane": self.lane,
                "work": Work.MOVE,
                "run": "1",
                "stands": Stands.DONE,
                "ended_at": self.cutoff.replace(tzinfo=None) - timedelta(minutes=1),
            }
        )
        pause = self._request_pause()
        part = RunningInstance(
            product=product,
            lane=self.lane,
            build=build,
            container="fixture-web",
            state=InstanceState.RUNNING,
            networks=(),
            generation=str(move.generation),
        )
        link = "https://launchplane.example" + preview_idle.preview_link(product, int(self.lane.split("-")[1]))
        route = LaneRoute(LoadedRoute(part.container, RouteStatus.ENABLED), None)
        reading = LaneReading(product, self.lane, route, (part,))
        awake = preview_idle.preview_comment(self.env, self.product.ids[0], source, link, reading)
        self.assertEqual(awake.build, part.build)

        pause.stands = Stands.DONE
        route = LaneRoute(LoadedRoute(BACK_SOON, RouteStatus.ENABLED), WrittenRoute(BACK_SOON, datetime.now(UTC)))
        stopped = part.model_copy(update={"state": InstanceState.STOPPED})
        reading = LaneReading(product, self.lane, route, (stopped,))
        paused = preview_idle.preview_comment(self.env, self.product.ids[0], source, link, reading)
        self.assertEqual(paused, awake)
        asked = Asked(product=product, lane=self.lane, work=Work.MOVE, run=1)
        with cast(TestCase, self).assertRaises(PreviewPaused) as current:
            check_event(self.env, self.product, asked, Publication(1, 1, build), reading, move.browse())
        self.assertFalse(current.exception.newer_build)
        with cast(TestCase, self).assertRaises(PreviewPaused) as newer:
            check_event(self.env, self.product, asked, Publication(1, 1, later), reading, move.browse())
        self.assertTrue(newer.exception.newer_build)

        unavailable = preview_idle.preview_comment(
            self.env, self.product.ids[0], source, link, LaneReading(product, self.lane, LaneRoute(None, None))
        )
        self.assertFalse(unavailable.build)

        comments = {(source.repository, 7): paused}
        receipts: preview_idle.CommentReceipts = {}
        with (
            patch.object(preview_idle, "published_build", side_effect=[later, build]),
            patch.object(preview_idle, "publish_preview_comment", return_value=True) as write,
        ):
            preview_idle.send_preview_comments(Event(), receipts, comments)
            write.assert_not_called()
            preview_idle.send_preview_comments(Event(), {}, comments)
            write.assert_called_once()
