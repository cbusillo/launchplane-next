import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.tests import TransactionCase

from launchplane.act import Cancelled, CouldNotPutBack, Lanes, Scope, Stopped
from launchplane.container_host import PreviewRoom
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, LoginRemovalRefused
from launchplane.git_host import CannotComment, Publication, VerifiedBuild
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
from launchplane.product import ProductError
from launchplane.proxy import ProxyError
from launchplane.record import Asked, Gate, RecordError, Refused, Stands
from launchplane.sizing import MIB
from launchplane.steps import PutBack, StartInstance
from launchplane.telling import Witness
from launchplane.workflow import Publisher

from .. import event_intake, preview_idle, self_move
from ..hosts import Host
from ..reports import Product
from ..requests import LaneRegistration, MoveRequest, records
from ..self_move import BedLanes
from ..store import EVENT_ACTOR, ROOM_WAIT, PreviewPaused, RequestStore, check_event, check_event_requests, waits_for_room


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

    def _server(self, free: int, testing: int = 500, **started: timedelta) -> tuple[Mock, Mock]:
        host, proxy = Mock(), Mock()
        name, now = str(self.product.name), datetime.now(UTC)
        ages = {lane.replace("_", "-"): age for lane, age in started.items()}
        awake = {(name, lane): (500 * MIB, now - age) for lane, age in ages.items()}
        sites = {(name, "testing"): testing * MIB} if testing else {}
        host.room_for_previews.return_value = PreviewRoom(free * MIB, sites, awake)
        host.storage.is_nearly_full.return_value = False
        host.read_log_since.return_value = ""
        proxy.read.return_value = ProxySeen(True, True)
        lanes = {str(row.name) for row in records(self.env, LaneRegistration).search([("product_id", "=", self.product.id)])}
        records(self.env, LaneRegistration).create(
            [{"product_id": self.product.id, "name": lane} for lane in sorted(ages.keys() - lanes)]
        )
        return host, proxy

    def _ask(self, lane: str, **values: object) -> MoveRequest:
        registrations = records(self.env, LaneRegistration)
        mine = registrations.search([("product_id", "=", self.product.id), ("name", "=", lane)])
        registration = mine or registrations.create([{"product_id": self.product.id, "name": lane}])
        base = {"product": str(self.product.name), "product_id": self.product.id, "lane": lane, "lane_id": registration.id}
        return records(self.env, MoveRequest).create(base | {"work": Work.MOVE} | values)

    def _has_room(self, host: Mock, proxy: Mock, **values: object) -> bool:
        waiting = self._ask("preview-20", **values)
        try:
            return preview_idle.has_room(self.store, host, proxy, waiting.ids[0])
        finally:
            waiting.unlink()

    def _asleep(self) -> list[str]:
        pauses = records(self.env, MoveRequest).search(
            [("product_id", "=", self.product.id), ("work", "=", Work.BEGIN_MAINTENANCE)], order="id"
        )
        return [str(row.lane) for row in pauses]

    def _visit(self, lane: str, ago: timedelta = timedelta()) -> str:
        at = (datetime.now(UTC) - ago).isoformat()
        return json.dumps({"RequestHost": web_address_of(str(self.product.name), lane), "StartUTC": at})

    def test_a_start_without_room_puts_the_preview_used_longest_ago_to_sleep(self) -> None:
        host, proxy = self._server(100, preview_7=timedelta(days=3), preview_8=timedelta(days=2), preview_9=timedelta(days=1))
        host.read_log_since.return_value = self._visit(self.lane, timedelta(hours=1))
        self.assertFalse(self._has_room(host, proxy))
        self.assertEqual(self._asleep(), ["preview-8"])
        self.assertFalse(self._has_room(host, proxy))
        self.assertEqual(self._asleep(), ["preview-8"], "A retry while that one goes to sleep must not pick another.")

    def test_a_preview_in_use_stays_awake(self) -> None:
        host, proxy = self._server(100, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        host.read_log_since.return_value = self._visit(self.lane)

        def has_open_page(_host: object, address: str, _routes: object) -> bool:
            return address == web_address_of(str(self.product.name), "preview-8")

        with patch.object(preview_idle, "has_open_page", side_effect=has_open_page):
            self.assertFalse(self._has_room(host, proxy))
        self.assertFalse(self._asleep())

    def test_an_unknown_size_never_counts_as_nothing(self) -> None:
        self.assertFalse(self._has_room(*self._server(-5000, testing=0)))
        self.assertFalse(self._has_room(*self._server(4095, testing=0)), "An empty server says nothing about the size.")
        self.assertTrue(self._has_room(*self._server(4096, testing=0)))
        self.assertFalse(self._has_room(*self._server(499, testing=0, preview_7=timedelta())), "It counts as the largest here.")
        self.assertTrue(self._has_room(*self._server(500, testing=0, preview_7=timedelta())))

    def test_a_new_preview_waits_while_the_server_has_no_networks_to_spare_and_a_sleeping_one_still_wakes(self) -> None:
        host, proxy = self._server(10000, testing=0)
        host.network_room.side_effect = ContainerHostRefused("The server has no private network left.")
        self.assertFalse(self._has_room(host, proxy))
        self.assertTrue(self._has_room(host, proxy, work=Work.END_MAINTENANCE), "It kept its networks.")

    def test_an_update_takes_the_place_of_its_old_copy_where_both_do_not_fit_and_nobody_looks(self) -> None:
        update = self._ask(self.lane, error=ROOM_WAIT, asked_by=EVENT_ACTOR)
        host, proxy = self._server(100, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        host.read_log_since.return_value = self._visit(self.lane)
        self.assertFalse(preview_idle.has_room(self.store, host, proxy, update.ids[0]))
        host.read_log_since.return_value = ""
        self.assertTrue(preview_idle.has_room(self.store, host, proxy, update.ids[0]))
        self.assertFalse(self._asleep(), "Nothing else has to sleep for it.")
        room = host.room_for_previews.return_value
        host.room_for_previews.return_value = room._replace(
            free=-10 * MIB, awake={(str(self.product.name), self.lane): (510 * MIB, self.cutoff)}
        )
        self.assertTrue(preview_idle.has_room(self.store, host, proxy, update.ids[0]), "It holds a little more than its successor.")
        host.room_for_previews.return_value = room
        generation = str(update.generation)
        self.assertTrue(preview_idle.takes_its_place(self.store, host, generation))
        host.room_for_previews.return_value = host.room_for_previews.return_value._replace(free=500 * MIB)
        self.assertFalse(preview_idle.takes_its_place(self.store, host, generation))

    def test_the_old_copy_stops_just_before_the_new_one_and_starts_again_when_that_one_failed(self) -> None:
        host, name = Mock(), str(self.product.name)
        lanes, witness = BedLanes(host, Mock(), self.store), Witness(generation="generation")
        old = RunningInstance(product=name, lane=self.lane, build="a", container="old", state=InstanceState.RUNNING, networks=())
        routes = ProxySeen(True, True, written={web_address_of(name, self.lane): WrittenRoute("old", self.cutoff)})
        start = StartInstance(LaneBuild(product=name, lane=self.lane, build="b"), "new", None)

        def read(_scope: Scope) -> Reading:
            return Reading(self.cutoff, routes, OnHost([old], [], []))

        def check_order(*_: object, **_options: object) -> None:
            host.stop_part.assert_called_once_with("old", witness)

        with (
            patch.object(lanes, "read", side_effect=read),
            patch.object(lanes, "discard_preview_restores", return_value=(set(), [])),
            patch.object(Lanes, "clean_up", return_value=[]),
            patch.object(Lanes, "take") as take,
            patch.object(self_move, "takes_its_place", return_value=False) as crowded,
        ):
            lanes.take(start, witness)
            host.stop_part.assert_not_called()
            crowded.return_value = True
            take.side_effect = check_order
            lanes.take(start, witness)
            lanes.clean_up(name, self.lane, "generation", 1, witness, logins=True)
            host.start_part.assert_not_called()
            old = old.model_copy(update={"state": InstanceState.STOPPED})
            lanes.clean_up(name, self.lane, "generation", 1, witness, logins=True)
        host.start_part.assert_called_once_with("old", witness)

    def test_the_old_copy_starts_again_whichever_way_a_move_ends_without_a_new_one(self) -> None:
        lanes = BedLanes(Mock(), Mock(), self.store)
        target = LaneBuild(product=str(self.product.name), lane=self.lane, build="b")
        endings = (
            (Cancelled(PutBack()), CouldNotPutBack),
            (CouldNotPutBack("Kept"), CouldNotPutBack),
            (LoginRemovalRefused("In use"), LoginRemovalRefused),
        )
        for ending, answer in endings:
            with (
                self.subTest(ending=type(ending).__name__),
                patch.object(lanes, "preview_lane"),
                patch.object(lanes, "new_preview", return_value=None),
                patch.object(lanes, "discard_preview_restores", return_value=(set(), [])),
                patch.object(Lanes, "move_with_backup", side_effect=ending),
                patch.object(lanes, "start_old_copy", return_value=["It did not start."]) as start,
                cast(TestCase, self).assertRaisesRegex(answer, "It did not start."),
            ):
                lanes.move(target, "generation", 1)
            start.assert_called_once()

    def test_a_queued_move_needs_the_size_it_was_asked_with(self) -> None:
        host, proxy = self._server(600)
        sized = {"sizing": {"cpu_millis": 100, "memory_mib": 2048}}
        self.assertFalse(self._has_room(host, proxy, applied_settings=sized))
        self.assertTrue(self._has_room(host, proxy))

    def test_a_preview_larger_than_the_server_puts_nothing_to_sleep(self) -> None:
        self.assertFalse(self._has_room(*self._server(-200, preview_7=timedelta(days=3))))
        self.assertFalse(self._asleep())

    def test_a_nearly_full_disk_stops_a_new_preview_but_not_a_wake(self) -> None:
        host, proxy = self._server(5000)
        host.storage.is_nearly_full.return_value = True
        self.assertFalse(self._has_room(host, proxy))
        self.assertTrue(self._has_room(host, proxy, work=Work.END_MAINTENANCE))

    def test_a_broken_description_is_left_for_the_start_to_report(self) -> None:
        with patch.object(self.store, "description", side_effect=ProductError("Fixture")):
            self.assertTrue(self._has_room(*self._server(0)))

    def test_a_server_that_does_not_answer_starts_nothing(self) -> None:
        host, proxy = self._server(5000)
        host.room_for_previews.side_effect = ContainerHostError("Fixture")
        self.assertFalse(self._has_room(host, proxy))

    def test_one_preview_starts_at_a_time_and_a_stuck_one_holds_nobody_up(self) -> None:
        self.store.server = self._server(5000)
        first, second = self._ask("preview-20"), self._ask("preview-21")
        with patch.object(self.store, "turn", return_value=nullcontext(lambda: True)):
            self.assertTrue(self.store.take_up(first.ids[0]))
            self.assertIsNone(self.store.take_up(second.ids[0]))
            self.assertEqual((second.stands, second.error), (Stands.WAITING, ROOM_WAIT))
            self.assertFalse(second["attempt_ids"])
            self.assertTrue(self.store.take_up(first.ids[0]), "Interrupted work goes on without asking again.")
            first.error = "The registry does not answer."
            second.retry_at = False
            self.assertTrue(self.store.take_up(second.ids[0]))
            self.assertFalse(second.error)

    def test_a_site_that_grows_gets_its_room_back_from_an_unused_preview(self) -> None:
        preview_idle.give_sites_their_room(self.store, *self._server(0, preview_7=timedelta(days=3)))
        self.assertFalse(self._asleep())
        host, proxy = self._server(-1, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        deploy = self._ask("testing", stands=Stands.WORKING)
        preview_idle.give_sites_their_room(self.store, host, proxy)
        self.assertFalse(self._asleep(), "Two versions of Testing run while it is deployed.")
        deploy.stands = Stands.DONE
        preview_idle.give_sites_their_room(self.store, host, proxy)
        self.assertEqual(self._asleep(), [self.lane])

    def test_a_newer_version_that_waits_for_room_gives_way_to_sleep_and_is_looked_for_again(self) -> None:
        move = self._ask(self.lane, asked_by=EVENT_ACTOR)
        self.assertEqual(self._request_pause(), move, "Work that is about to start keeps its preview awake.")
        move.error = ROOM_WAIT
        pause = self._request_pause()
        self.assertEqual((move.stands, pause.work), (Stands.REPLACED, Work.BEGIN_MAINTENANCE))
        self.assertFalse(event_intake.has_changed_sleep(self.env, self.product.ids[0]))
        pause.record_end(Stands.FAILED)
        self.assertTrue(event_intake.has_changed_sleep(self.env, self.product.ids[0]))

    def test_anyone_who_opens_the_preview_sees_that_it_waits_for_room(self) -> None:
        move = self._ask(self.lane, error=ROOM_WAIT)
        viewer = self.env.ref("base.user_admin")
        self.assertTrue(waits_for_room(move.with_user(viewer.ids[0])))

    def test_a_closed_change_ends_a_wake_that_waits_for_room(self) -> None:
        wake = self._ask(self.lane, work=Work.END_MAINTENANCE, asked_by_id=self.env.uid)
        with cast(TestCase, self).assertRaises(Refused):
            check_event_requests(wake, Work.RETIRE)
        wake.error = ROOM_WAIT
        check_event_requests(wake, Work.RETIRE)
        with cast(TestCase, self).assertRaises(Refused):
            check_event_requests(wake, Work.MOVE)

    def test_a_visit_after_admission_prevents_the_pause_from_starting(self) -> None:
        pause = self._request_pause()
        host, proxy = self._server(0)
        witness = Witness(generation=str(pause.generation))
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

    def test_closing_a_change_deletes_all_data_but_what_another_product_made(self) -> None:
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
        self.assertTrue(deletes(closed, "made-by-nobody-on-record"))
        other = self.product.copy({"name": "earlier-owner"})
        made = requests.create(base | {"product_id": other.id, "work": Work.MOVE, "stands": Stands.DONE})
        self.assertFalse(deletes(closed, str(made.generation)))
        self.assertFalse(deletes(asked, str(moved.generation)), "A retire someone asks for keeps the data.")

    def test_a_preview_that_cannot_be_put_to_sleep_does_not_stand_in_the_way(self) -> None:
        host, proxy = self._server(100, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        with patch.object(preview_idle, "queue_idle_pause", side_effect=[RecordError("Database interruption"), True]) as queue:
            preview_idle.sleep_longest_unused(self.store, host, proxy, host.room_for_previews())
        self.assertEqual([call.args[2] for call in queue.call_args_list], [self.lane, "preview-8"])
        with patch.object(preview_idle, "has_open_page", side_effect=[ProxyError("Fixture"), False]):
            preview_idle.sleep_longest_unused(self.store, host, proxy, host.room_for_previews())
        self.assertEqual(self._asleep(), ["preview-8"], "Who uses the older one is unknown, so it stays awake.")

    # What the worker does with everything that waits, on a server with room for one copy.
    def _work_through(self, host: Mock, proxy: Mock, awake: dict[str, tuple[str, int]], minute: int) -> None:
        waiting = [("product_id", "=", self.product.id), ("stands", "=", Stands.WAITING)]
        for row in records(self.env, MoveRequest).search(waiting, order="id"):
            lane, now = str(row.lane), datetime.now(UTC)
            if row.stands != Stands.WAITING:
                continue
            sites = {(str(row.product), "testing"): 500 * MIB}
            held = {
                (str(row.product), each): (500 * MIB, now - timedelta(minutes=minute - woke)) for each, (_, woke) in awake.items()
            }
            host.room_for_previews.return_value = PreviewRoom((1 - len(awake)) * 500 * MIB, sites, held)
            if row.work == Work.BEGIN_MAINTENANCE:
                awake.pop(lane)
            elif preview_idle.has_room(self.store, host, proxy, row.ids[0]):
                awake[lane] = "new" if row.work == Work.MOVE else "old", minute
            else:
                row.error = ROOM_WAIT
                continue
            row.record_end(Stands.DONE)

    def test_two_questions_both_get_their_new_version_even_with_room_for_one_copy(self) -> None:
        product = self.product.ids[0]
        unanswered = {"preview-7", "preview-8"}
        for lane in unanswered:
            pause = self._ask(lane, work=Work.BEGIN_MAINTENANCE, preview_idle_before=self.cutoff.replace(tzinfo=None))
            pause.record_end(Stands.DONE)
        awake: dict[str, tuple[str, int]] = {}
        host, proxy = self._server(0)
        target = Host(None, "fixture", "tcp://fixture.example:2376", Path("/fixture"))
        for minute in range(30):
            for lane in sorted(unanswered):
                if lane not in awake and preview_idle.is_paused_preview(self.env, product, lane):
                    with patch.object(preview_idle, "lane_host", return_value=target):
                        preview_idle.queue_wake(self.env, self.product, lane)
                elif lane in awake and not preview_idle.pending_preview_move(self.env, product, lane):
                    self._ask(lane, asked_by=EVENT_ACTOR)
            self._work_through(host, proxy, awake, minute)
            unanswered -= {lane for lane, (version, _) in awake.items() if version == "new"}
        self.assertFalse(unanswered)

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

    def test_the_comment_says_a_version_failed_and_how_to_ask_again_until_another_one_starts(self) -> None:
        source = Publisher("fixture/idle", ".github/workflows/build.yml", "example.com/idle")
        product = str(self.product.name)
        place = {"product": product, "product_id": self.product.id, "lane": self.lane, "work": Work.MOVE}
        requests = records(self.env, MoveRequest)
        served = requests.create(place | {"run": "1", "build": f"{source.image}@sha256:{'a' * 64}", "stands": Stands.DONE})
        part = RunningInstance(
            product=product,
            lane=self.lane,
            build=str(served.build),
            container="fixture-web",
            state=InstanceState.RUNNING,
            networks=(),
            generation=str(served.generation),
        )
        route = LaneRoute(LoadedRoute(part.container, RouteStatus.ENABLED), None)
        reading = LaneReading(product, self.lane, route, (part,))

        def comment() -> str:
            return preview_idle.preview_comment(self.env, self.product.ids[0], source, "https://launchplane.example", reading).body()

        said = "won't be tried again by itself"
        self.assertNotIn(said, comment())
        newer = {"run": "2", "build": f"{source.image}@sha256:{'b' * 64}"}
        requests.create(place | newer | {"stands": Stands.FAILED})
        self.assertIn(said, comment())
        self.assertIn(f'`{{"run": 2}}` to `POST /lanes/{product}/{self.lane}/move`', comment())
        requests.create(place | newer | {"stands": Stands.WORKING})
        self.assertNotIn(said, comment())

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
            patch.object(preview_idle, "published_build", side_effect=[VerifiedBuild(each, "c" * 40) for each in (later, build)]),
            patch.object(preview_idle, "publish_preview_comment", return_value=True) as write,
        ):
            preview_idle.send_preview_comments(Event(), receipts, comments)
            write.assert_not_called()
            preview_idle.send_preview_comments(Event(), {}, comments)
            write.assert_called_once()
        receipts.clear()
        with (
            patch.object(preview_idle, "published_build", return_value=VerifiedBuild(build, "c" * 40)),
            patch.object(preview_idle, "publish_preview_comment", side_effect=CannotComment("The App can only read.")),
        ):
            preview_idle.send_preview_comments(Event(), receipts, comments)
        [(_, retry_at)] = receipts.values()
        self.assertIsNone(retry_at)
