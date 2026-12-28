import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.tests import TransactionCase

from launchplane.act import SERVER_OPERATOR, SERVER_ROOM, Lanes, RefreshWaiting, Stopped
from launchplane.container_host import DiskCopies
from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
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
from launchplane.product import ProductError
from launchplane.record import Asked, Gate, RecordError, Refused, Stands
from launchplane.sizing import MIB, Limit
from launchplane.telling import Witness
from launchplane.workflow import Publisher

from .. import event_intake, preview_idle
from ..hosts import Host
from ..preview_idle import PreviewStart
from ..reports import Product
from ..requests import AttemptRecord, LaneRegistration, MoveRequest, records
from ..self_move import BedLanes
from ..store import EVENT_ACTOR, EventUnchanged, RequestStore, check_event, check_event_requests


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
        host.limits_of.return_value = None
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

    def _wait(self, host: Mock, proxy: Mock, *, work: Work = Work.END_MAINTENANCE, actor: str = SERVER_ROOM) -> str:
        start = PreviewStart((str(self.product.name), "preview-20"), work, None, background=False)
        wait = preview_idle.wait_for_room(self.store, host, proxy, start)
        if wait is None:
            self.fail("The preview was given room.")
        self.assertEqual(wait.actor, actor)
        return wait.reason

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
        self.assertIn("preview 8", self._wait(host, proxy))
        self.assertEqual(self._asleep(), ["preview-8"])
        self._wait(host, proxy)
        self.assertEqual(self._asleep(), ["preview-8"], "A retry while that one goes to sleep must not pick another.")

    def test_previews_in_use_stay_awake_and_the_wait_names_them(self) -> None:
        host, proxy = self._server(500, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        host.read_log_since.return_value = self._visit(self.lane)

        def has_open_page(address: str, _routes: ProxySeen) -> bool:
            return address == web_address_of(str(self.product.name), "preview-8")

        proxy.has_open_page.side_effect = has_open_page
        self.assertIn("preview 7 and preview 8", self._wait(host, proxy))
        self.assertFalse(self._asleep())

    def test_a_preview_too_large_for_the_server_puts_nothing_to_sleep(self) -> None:
        host, proxy = self._server(100)
        self.assertIn("does not fit", self._wait(host, proxy, actor=SERVER_OPERATOR))
        host, proxy = self._server(-200, preview_7=timedelta(days=3))
        self.assertIn("does not fit", self._wait(host, proxy, actor=SERVER_OPERATOR))
        self.assertFalse(self._asleep())

    def test_a_full_disk_names_the_previews_that_keep_data_and_sleeps_none(self) -> None:
        host, proxy = self._server(500, preview_7=timedelta(days=3))
        name = str(self.product.name)
        host.storage = Mock()
        host.disk_use.return_value = 249, {(name, "testing"): DiskCopies(150, 100)}
        host.previews_kept.return_value = {(name, self.lane), (name, "preview-6"), ("other", "preview-1")}
        why = self._wait(host, proxy, work=Work.MOVE)
        self.assertIn("preview 6, preview 7 and 1 preview of another site", why)
        self.assertFalse(self._asleep())
        host.previews_kept.return_value = set()
        self.assertIn("disk", self._wait(host, proxy, work=Work.MOVE, actor=SERVER_OPERATOR))

    def _ask(self, lane: str, **values: object) -> MoveRequest:
        registrations = records(self.env, LaneRegistration)
        mine = [("product_id", "=", self.product.id), ("name", "=", lane)]
        registration = registrations.search(mine) or registrations.create({"product_id": self.product.id, "name": lane})
        base = {"product": str(self.product.name), "product_id": self.product.id, "lane": lane, "lane_id": registration.id}
        return records(self.env, MoveRequest).create(base | {"work": Work.MOVE} | values)

    def test_a_request_starts_only_once_its_server_has_room_for_it(self) -> None:
        host, proxy = self._server(1000)
        host.storage = Mock()
        host.disk_use.return_value = 350, {(str(self.product.name), "testing"): DiskCopies(150, 100)}
        host.previews_kept.return_value = set()
        self.store.server = host, proxy
        first, second = self._ask("preview-20"), self._ask("preview-21")
        with patch.object(self.store, "turn", return_value=nullcontext(lambda: True)):
            self.assertTrue(self.store.take_up(first.ids[0]))
            self.assertIsNone(self.store.take_up(second.ids[0]))
            self.assertEqual((second.stands, second.waiting_for, second.overdue), (Stands.WAITING, SERVER_ROOM, False))
            self.assertIn("preview 20", second.error or "")
            self.assertFalse(second["attempt_ids"])
            host.server_use.side_effect = ContainerHostError("Fixture")
            self.assertTrue(self.store.take_up(first.ids[0]), "Interrupted work continues in the room it has.")
            host.server_use.side_effect = None
            first.record_end(Stands.DONE)
            second.retry_at = False
            self.assertTrue(self.store.take_up(second.ids[0]))
            self.assertFalse(second.waiting_for)
        third = self._ask("preview-22")
        with patch.object(self.store, "turn", return_value=nullcontext(None)):
            self.assertIsNone(self.store.take_up(third.ids[0]), "Another start is being considered.")

    def test_disk_is_not_promised_to_two_starts(self) -> None:
        host, proxy = self._server(5000)
        host.storage = Mock()
        host.disk_use.return_value = 300, {(str(self.product.name), "testing"): DiskCopies(150, 100)}
        host.previews_kept.return_value = {(str(self.product.name), "preview-19")}
        start = PreviewStart((str(self.product.name), "preview-20"), Work.MOVE, None, background=False)
        self.assertIsNone(preview_idle.wait_for_room(self.store, host, proxy, start))
        self._ask("preview-19", stands=Stands.WORKING)
        self.assertIn("preview 19", self._wait(host, proxy, work=Work.MOVE))

    def test_a_wake_needs_the_limits_its_own_containers_have(self) -> None:
        host, proxy = self._server(2000)
        host.limits_of.return_value = Limit(0, 1700 * MIB)
        self.assertIn("needs about 1.7 GB", self._wait(host, proxy, actor=SERVER_OPERATOR))

    def test_a_starting_preview_is_not_counted_again_once_its_containers_run(self) -> None:
        host, proxy = self._server(1000, preview_19=timedelta(seconds=20))
        working = self._ask("preview-19", stands=Stands.WORKING)
        start = PreviewStart((str(self.product.name), "preview-20"), Work.END_MAINTENANCE, None, background=False)
        self.assertIn("preview 19", self._wait(host, proxy))
        server = host.server_use.return_value
        lane = str(self.product.name), "preview-19"
        mine = replace(server.sites[lane], releases=frozenset({str(working.generation)}))
        host.server_use.return_value = replace(server, sites={**server.sites, lane: mine})
        self.assertIsNone(preview_idle.wait_for_room(self.store, host, proxy, start))

    def test_no_preview_starts_while_testing_stands_still(self) -> None:
        host, proxy = self._server(5000)
        stopped = frozenset({(str(self.product.name), "testing")})
        host.server_use.return_value = replace(host.server_use.return_value, stopped=stopped)
        self.assertIn("stopped", self._wait(host, proxy))

    def test_a_testing_deploy_takes_room_from_unused_previews_only_when_that_is_enough(self) -> None:
        host, proxy = self._server(5000, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        host.deployment_room.side_effect = ContainerHostRefused("Deployment needs more.")
        host.deployment_capacity.return_value = Limit(4000, 250 * MIB), []
        lanes = BedLanes(host, proxy, self.store)

        def deploy(mib: int) -> str:
            try:
                lanes.take_room(Limit(0, mib * MIB), Witness(), first=False)
            except (RefreshWaiting, ContainerHostRefused) as error:
                return type(error).__name__
            return ""

        self.assertEqual(deploy(2000), "ContainerHostRefused")
        self.assertFalse(self._asleep(), "Sleeping both would not let it fit, so neither is disturbed.")
        self.assertEqual(deploy(700), "RefreshWaiting")
        self.assertEqual(self._asleep(), [self.lane])
        proxy.has_open_page.return_value = True
        self.assertEqual(deploy(700), "ContainerHostRefused", "Someone uses every preview, so the refusal stands.")
        host.deployment_room.side_effect = None
        self.assertEqual(deploy(700), "")

    def test_a_preview_that_cannot_be_put_to_sleep_is_not_counted_on(self) -> None:
        host, proxy = self._server(500, preview_7=timedelta(days=3))
        with patch.object(self.store, "description", side_effect=ProductError("Fixture")):
            self.assertFalse(preview_idle.can_sleep(self.store, str(self.product.name), self.lane))
            self.assertIn("preview 7", self._wait(host, proxy))
        self.assertFalse(self._asleep())

    def test_an_unreadable_neighbor_is_not_named_to_this_products_client(self) -> None:
        host, proxy = self._server(500, preview_7=timedelta(days=3))
        host.server_use.side_effect = ContainerHostError("Reading secret-client-web failed.")
        self.assertNotIn("secret", self._wait(host, proxy))
        self.assertFalse(self._asleep())
        generation = str(self._request_pause().generation)
        try:
            preview_idle.confirm_idle_pause(
                self.store, host, proxy, str(self.product.name), self.lane, Witness(generation=generation)
            )
        except ContainerHostError as error:
            self.assertNotIn("secret", str(error))
        else:
            self.fail("A pause must not start unless the server says nobody uses the preview.")

    def test_a_site_that_outgrows_its_room_gets_it_back_from_an_unused_preview(self) -> None:
        host, proxy = self._server(500, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        preview_idle.give_sites_their_room(self.store, host, proxy)
        self.assertFalse(self._asleep())
        host, proxy = self._server(400, preview_7=timedelta(days=3), preview_8=timedelta(days=2))
        preview_idle.give_sites_their_room(self.store, host, proxy)
        self.assertEqual(self._asleep(), [self.lane])

    def test_a_newer_version_that_waits_for_room_gives_way_to_sleep(self) -> None:
        move = self._ask(self.lane, asked_by=EVENT_ACTOR)
        self.assertEqual(self._request_pause(), move, "Work that is about to start keeps its preview awake.")
        move.waiting_for = SERVER_ROOM
        pause = self._request_pause()
        self.assertEqual((move.stands, move["replaced_by_id"]), (Stands.REPLACED, pause))

    def test_a_preview_that_stayed_awake_asks_for_the_version_that_gave_way(self) -> None:
        source = {"repository": "fixture/idle", "workflow": ".github/workflows/build.yml", "image": "example.com/idle"}
        self.product["description"] = {"publisher": source}
        old = records(self.env, event_intake.SourceWake).create(
            {
                "repository": source["repository"],
                "repository_number": "1",
                "version": "seen",
                "reason": event_intake.SLEEPING_PREVIEW,
            }
        )
        self.env.cr.execute("UPDATE launchplane_source_wake SET create_date = '2026-01-01' WHERE id = %s", [old.id])  # pyright: ignore[reportUnknownMemberType]
        old.invalidate_recordset()
        pause = self._request_pause()
        pause.stands = Stands.WORKING
        attempt = records(self.env, AttemptRecord).create({"request_id": pause.id})
        self.store.end(attempt.ids[0], Stands.FAILED, None, "Someone used it.", decided=None)
        wake = records(self.env, event_intake.SourceWake).search([("repository", "=", source["repository"])])
        self.assertEqual((wake.repository_number, wake.reason), ("1", False))
        self.assertNotEqual(str(event_intake.oldest_wake(self.env)), "2026-01-01 00:00:00", "This event is new.")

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
        for published in (build, later):
            with cast(TestCase, self).assertRaises(EventUnchanged):
                check_event(self.env, self.product, asked, Publication(1, 1, published), reading, move.browse())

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
