import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.tests import TransactionCase

from launchplane.act import SERVER_ROOM, Lanes, RefreshWaiting, Stopped
from launchplane.docker_answers import ContainerHostError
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
from launchplane.preview_room import ServerUse, SiteUse
from launchplane.record import Asked, Gate, RecordError, Refused, Stands
from launchplane.sizing import MIB, Limit, Size
from launchplane.telling import ROOM_GIVEN, Witness
from launchplane.workflow import Publisher

from .. import event_intake, preview_idle
from ..hosts import Host
from ..reports import Product
from ..requests import AttemptRecord, EventRecord, LaneRegistration, MoveRequest, records
from ..self_move import BedLanes
from ..store import EVENT_ACTOR, PreviewPaused, RequestStore, check_event, check_event_requests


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

    def _server(self, room: int, **started: timedelta) -> tuple[Mock, Mock]:
        host, proxy = Mock(), Mock()
        host.storage = None
        size = Limit(0, 500 * MIB)
        name, now = str(self.product.name), datetime.now(UTC)
        ages = {lane.replace("_", "-"): age for lane, age in started.items()} | {"testing": timedelta(days=9)}
        sites = {(name, lane): SiteUse(size, {"web": size}, f"{lane}-web", now - age) for lane, age in ages.items()}
        host.server_use.return_value = ServerUse(Limit(0, room * MIB), sites)
        host.read_log_since.return_value = ""
        proxy.read.return_value = ProxySeen(True, True)
        proxy.keeps_visitors_for.return_value = timedelta(minutes=3)
        proxy.has_open_page.return_value = False
        host.log_began.return_value = now - timedelta(days=30)
        lanes = {str(row.name) for row in records(self.env, LaneRegistration).search([("product_id", "=", self.product.id)])}
        records(self.env, LaneRegistration).create(
            [{"product_id": self.product.id, "name": lane} for lane in sorted(ages.keys() - lanes)]
        )
        return host, proxy

    def _visit(self, lane: str) -> str:
        return json.dumps({"RequestHost": web_address_of(str(self.product.name), lane), "StartUTC": datetime.now(UTC).isoformat()})

    # Odoo undoes what an expected error left behind, and the pauses are what these tests look at.
    def _wait_for_room(self, lanes: BedLanes, lane: str, *, moves: bool = False, actor: str = SERVER_ROOM) -> str:
        try:
            self._take_room(lanes, lane, moves=moves)
        except RefreshWaiting as waiting:
            self.assertEqual(waiting.actor, actor)
            return str(waiting)
        self.fail(f"{lane} was given room.")

    def _take_room(self, lanes: BedLanes, lane: str, *, moves: bool = False) -> None:
        lanes.take_preview_room((str(self.product.name), lane), None, Witness(), copies=1, database=False, moves=moves)

    def _start(self, host: Mock, proxy: Mock, *, actor: str = SERVER_ROOM) -> str:
        return self._wait_for_room(BedLanes(host, proxy, self.store), "preview-20", actor=actor)

    def _asleep(self) -> list[str]:
        pauses = records(self.env, MoveRequest).search(
            [("product_id", "=", self.product.id), ("work", "=", Work.BEGIN_MAINTENANCE)], order="id"
        )
        return [str(row.lane) for row in pauses]

    def test_a_start_without_room_puts_the_preview_used_longest_ago_to_sleep(self) -> None:
        host, proxy = self._server(500, preview_7=timedelta(days=3), preview_8=timedelta(days=2), preview_9=timedelta(days=1))
        host.read_log_since.return_value = json.dumps(
            {
                "RequestHost": web_address_of(str(self.product.name), self.lane),
                "StartUTC": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            }
        )
        self.assertIn("preview 8", self._start(host, proxy))
        self.assertEqual(self._asleep(), ["preview-8"])
        self._start(host, proxy)
        self.assertEqual(self._asleep(), ["preview-8"], "A retry while that one goes to sleep must not pick another.")

    def test_previews_in_use_stay_awake_and_the_wait_names_them(self) -> None:
        host, proxy = self._server(500, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        host.read_log_since.return_value = self._visit(self.lane)

        def has_open_page(web: str, _address: str, _routes: ProxySeen) -> bool:
            return web == "preview-8-web"

        proxy.has_open_page.side_effect = has_open_page
        self.assertIn("preview 7 and preview 8", self._start(host, proxy))
        self.assertFalse(self._asleep())

    def test_a_preview_too_large_for_the_server_puts_nothing_to_sleep(self) -> None:
        host, proxy = self._server(100)
        self.assertIn("does not fit", self._start(host, proxy, actor="Control administrator"))
        host, proxy = self._server(-200, preview_7=timedelta(days=3))
        self.assertIn("does not fit", self._start(host, proxy, actor="Control administrator"))
        self.assertFalse(self._asleep())

    def test_a_full_disk_names_the_previews_that_keep_data_and_sleeps_none(self) -> None:
        host, proxy = self._server(500, preview_7=timedelta(days=3))
        name = str(self.product.name)
        host.storage = Mock()
        host.lane_storage.return_value.room.return_value = (150, {})
        host.copies_on_disk.return_value = {(name, "testing"): 100}
        host.previews_kept.return_value = {(name, self.lane), (name, "preview-6"), ("other", "preview-1")}
        lanes = BedLanes(host, proxy, self.store)
        for _ in range(2):
            why = self._wait_for_room(lanes, "preview-20", moves=True)
            self.assertIn("preview 6, preview 7 and 1 preview of another site", why)
        self.assertFalse(self._asleep())
        host.copies_on_disk.assert_called_once()

        host, proxy = self._server(5000)
        host.storage, host.lane_storage, host.previews_kept = Mock(), lanes.scratch.lane_storage, Mock(return_value=set())
        host.copies_on_disk.return_value = {(name, "testing"): 100}
        host.lane_storage.return_value.room.return_value = (250, {})
        lanes = BedLanes(host, proxy, self.store)
        self._take_room(lanes, "preview-20", moves=True)
        self.assertIn("disk", self._wait_for_room(lanes, "preview-21", moves=True))

    def test_a_preview_keeps_the_room_it_was_given_until_it_has_started(self) -> None:
        host, proxy = self._server(1000)
        lanes, name = BedLanes(host, proxy, self.store), str(self.product.name)
        self._take_room(lanes, "preview-20")
        self.assertIn("preview 20", self._wait_for_room(lanes, "preview-21"))
        with patch.object(lanes, "preview_lane", side_effect=Stopped("Fixture")), cast(TestCase, self).assertRaises(Stopped):
            lanes.move(LaneBuild(product=name, lane="preview-20", build="fixture-build"), "generation", 1)
        self._take_room(lanes, "preview-21")

    def test_a_wake_needs_the_size_its_own_containers_have(self) -> None:
        host, proxy = self._server(2000)
        lanes, name = BedLanes(host, proxy, self.store), str(self.product.name)
        part = RunningInstance(
            product=name,
            lane=self.lane,
            build="fixture",
            container="web",
            state=InstanceState.STOPPED,
            networks=(),
            size_mark=Size(cpu_millis=100, memory_mib=1700).mark,
        )
        back_soon = LaneRoute(LoadedRoute(BACK_SOON, RouteStatus.ENABLED), WrittenRoute(BACK_SOON, datetime.now(UTC)))
        asleep = LaneReading(name, self.lane, back_soon, (part,))
        with patch.object(lanes, "preview_lane", return_value=asleep), patch.object(self.store, "check_writer_host"):
            try:
                lanes.end_maintenance(name, self.lane, Witness())
            except RefreshWaiting as waiting:
                self.assertIn("needs about 1.66 GB", str(waiting))
            else:
                self.fail("A wake must not take more than the server has.")

    def test_an_unreadable_neighbor_is_not_named_to_this_products_client(self) -> None:
        host, proxy = self._server(500, preview_7=timedelta(days=3))
        proxy.has_open_page.side_effect = ContainerHostError("Running cat in secret-client-web failed.")
        self.assertNotIn("secret", self._start(host, proxy))
        self.assertFalse(self._asleep())

    def test_a_site_that_outgrows_its_room_gets_it_back_from_an_unused_preview(self) -> None:
        host, proxy = self._server(500, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        preview_idle.give_sites_their_room(self.store, host, proxy)
        self.assertFalse(self._asleep())
        host, proxy = self._server(400, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        preview_idle.give_sites_their_room(self.store, host, proxy)
        self.assertEqual(self._asleep(), [self.lane])

    def test_waiting_for_room_gives_way_to_newer_work_and_to_sleep(self) -> None:
        name = str(self.product.name)
        values = {"product": name, "product_id": self.product.id, "lane": self.lane, "work": Work.MOVE, "asked_by": EVENT_ACTOR}
        move = records(self.env, MoveRequest).create(values | {"stands": Stands.WORKING})
        attempt = records(self.env, AttemptRecord).create({"request_id": move.id})
        self.store.leave_open(attempt.ids[0], "No room yet.", waiting_for=SERVER_ROOM)
        self.assertEqual((move.stands, move.error, move.overdue), (Stands.WAITING, "No room yet.", False))
        pause = self._request_pause()
        self.assertEqual((move.stands, move["replaced_by_id"]), (Stands.REPLACED, pause))
        self.assertFalse(event_intake.owes_newer_version(self.env, self.product.ids[0]))
        pause.stands = Stands.DONE
        pause.flush_recordset(["stands"])
        wake = records(self.env, MoveRequest).create(values | {"work": Work.END_MAINTENANCE, "stands": Stands.DONE})
        self.assertTrue(event_intake.owes_newer_version(self.env, self.product.ids[0]))
        wake.unlink()

        pause.stands = Stands.CANCELLED
        pause.flush_recordset(["stands"])
        older = records(self.env, MoveRequest).create(values | {"stands": Stands.WORKING})
        attempt = records(self.env, AttemptRecord).create({"request_id": older.id})
        closed = records(self.env, MoveRequest).create(values | {"work": Work.RETIRE})
        self.store.leave_open(attempt.ids[0], "No room yet.", waiting_for=SERVER_ROOM)
        self.assertEqual((older.stands, older["replaced_by_id"]), (Stands.REPLACED, closed))

    def test_a_request_that_was_given_room_keeps_its_turn_when_it_has_to_wait_again(self) -> None:
        move = records(self.env, MoveRequest).create(
            {
                "product": str(self.product.name),
                "product_id": self.product.id,
                "lane": self.lane,
                "work": Work.END_MAINTENANCE,
                "stands": Stands.WORKING,
            }
        )
        attempt = records(self.env, AttemptRecord).create({"request_id": move.id})
        records(self.env, EventRecord).create({"attempt_id": attempt.id, "saved_did": ROOM_GIVEN})
        self.store.leave_open(attempt.ids[0], "No room yet.", waiting_for=SERVER_ROOM)
        self.assertEqual(move.stands, Stands.WORKING)

    def test_a_closed_change_ends_a_wake_that_waits_for_room(self) -> None:
        wake = records(self.env, MoveRequest).create(
            {
                "product": str(self.product.name),
                "product_id": self.product.id,
                "lane": self.lane,
                "work": Work.END_MAINTENANCE,
                "asked_by_id": self.env.uid,
            }
        )
        with cast(TestCase, self).assertRaises(Refused):
            check_event_requests(wake, Work.RETIRE)
        wake.waiting_for = SERVER_ROOM
        check_event_requests(wake, Work.RETIRE)
        with cast(TestCase, self).assertRaises(Refused):
            check_event_requests(wake, Work.MOVE)

    def test_a_visit_after_admission_prevents_the_pause_from_starting(self) -> None:
        pause = self._request_pause()
        self.assertEqual(pause.work, Work.BEGIN_MAINTENANCE)
        host, proxy = self._server(500, preview_7=timedelta(days=3))
        witness = Witness(generation=str(pause.generation))
        pause.preview_idle_before = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=3)
        preview_idle.confirm_idle_pause(self.store, host, proxy, str(self.product.name), self.lane, witness)
        host.read_log_since.return_value = self._visit(self.lane)
        with cast(TestCase, self).assertRaises(Stopped):
            preview_idle.confirm_idle_pause(self.store, host, proxy, str(self.product.name), self.lane, witness)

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
        product, now = str(self.product.name), datetime.now(UTC)
        lanes = {(product, self.lane): now, (product, "preview-8"): now}
        with patch.object(preview_idle, "queue_idle_pause", side_effect=[RecordError("Database interruption"), None]) as queue:
            preview_idle.put_to_sleep(self.store, lanes)
        self.assertEqual([call.args[2] for call in queue.call_args_list], [self.lane, "preview-8"])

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
