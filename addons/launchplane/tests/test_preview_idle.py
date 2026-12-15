import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.tests import TransactionCase

from launchplane.act import Stopped
from launchplane.container_host import ContainerHost
from launchplane.git_host import Publication
from launchplane.host_secrets import HostSecrets
from launchplane.instance import (
    BACK_SOON,
    InstanceState,
    LaneReading,
    LaneRoute,
    LoadedRoute,
    ProxySeen,
    RouteStatus,
    RunningInstance,
    WrittenRoute,
    web_address_of,
)
from launchplane.judge import Work
from launchplane.proxy import PROXY, route_body, route_text
from launchplane.record import Asked, Gate, RecordError, Stands
from launchplane.telling import Witness
from launchplane.workflow import Publisher

from .. import preview_idle
from ..hosts import Host
from ..reports import Product
from ..requests import LaneRegistration, MoveRequest, records
from ..store import EventAdmission, PreviewPaused, RequestStore, check_event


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

    def test_an_unvisited_rehearsal_can_retire_but_other_traffic_cannot_hide_a_visit(self) -> None:
        name = str(self.product.name)
        now = datetime.now(UTC)
        address = web_address_of(name, "production")
        opened = now - timedelta(hours=1)
        loaded = LoadedRoute("site", RouteStatus.ENABLED)
        legacy = route_body(address, "site", address, 80, True, visit_log=False, noindex=True)
        old = LaneReading(name, "production", LaneRoute(loaded, WrittenRoute("site", opened, legacy)))
        written = WrittenRoute("site", opened, route_text(address, "site", prelaunch=True))
        lane = LaneReading(name, "production", LaneRoute(loaded, written))
        client = Mock()
        host = ContainerHost(client, "fixture")
        proxy = client.containers.get.return_value
        proxy.attrs = {"Created": now.isoformat(), "Config": {"Cmd": PROXY.command}}
        with cast(TestCase, self).assertRaises(Stopped):
            preview_idle.confirm_quiet_production(host, old)
        with cast(TestCase, self).assertRaises(Stopped):
            preview_idle.confirm_quiet_production(host, lane)
        proxy.attrs = {"Created": opened.isoformat(), "Config": {"Cmd": []}}
        with cast(TestCase, self).assertRaises(Stopped):
            preview_idle.confirm_quiet_production(host, lane)
        proxy.attrs = {"Created": opened.isoformat(), "Config": {"Cmd": PROXY.command}}
        log: list[str] = []

        def logs(*, tail: int | None = None, since: datetime | None = None) -> bytes:
            return "\n".join(log[-tail:] if tail else log).encode() if since is None or since <= now else b""

        proxy.logs.side_effect = logs
        preview_idle.confirm_quiet_production(host, lane)
        recent = WrittenRoute("site", now, written.text)
        with cast(TestCase, self).assertRaises(Stopped):
            preview_idle.confirm_quiet_production(host, LaneReading(name, "production", LaneRoute(loaded, recent)))
        log.append(json.dumps({"RequestHost": lane.web_address, "StartUTC": now.isoformat()}))
        log.extend(["unrelated"] * preview_idle.VISIT_LOG_LINES)
        with cast(TestCase, self).assertRaises(Stopped):
            preview_idle.confirm_quiet_production(host, lane)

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

    def test_one_unavailable_pause_admission_leaves_other_previews_working(self) -> None:
        host = Mock()
        product = str(self.product.name)
        visit = (self.cutoff - timedelta(minutes=1)).isoformat()
        lanes = {self.lane, "preview-8"}
        host.read_log_tail.return_value = "\n".join(
            json.dumps({"RequestHost": web_address_of(product, lane), "StartUTC": visit}) for lane in sorted(lanes)
        )
        with patch.object(preview_idle, "queue_idle_pause", side_effect=[RecordError("Database interruption"), None]) as queue:
            preview_idle.queue_host_pauses(Event(), host, self.store, {(product, lane) for lane in lanes}, self.cutoff)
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
        self.assertFalse(awake.paused)
        self.assertEqual(awake.build, part.build)
        private = preview_idle.preview_comment(self.env, self.product.ids[0], source, "", reading)
        self.assertIn(build.split("@")[1], private.body())
        self.assertNotIn("](", private.body())

        pause.stands = Stands.DONE
        route = LaneRoute(LoadedRoute(BACK_SOON, RouteStatus.ENABLED), WrittenRoute(BACK_SOON, datetime.now(UTC)))
        stopped = part.model_copy(update={"state": InstanceState.STOPPED})
        reading = LaneReading(product, self.lane, route, (stopped,))
        paused = preview_idle.preview_comment(self.env, self.product.ids[0], source, link, reading)
        self.assertTrue(paused.paused)
        self.assertEqual(paused.build, awake.build)
        asked = Asked(product=product, lane=self.lane, work=Work.MOVE, run=1)
        with cast(TestCase, self).assertRaises(PreviewPaused) as current:
            check_event(self.env, self.product, asked, EventAdmission(Publication(1, 1, build), lambda: reading), move.browse())
        self.assertFalse(current.exception.newer_build)
        with cast(TestCase, self).assertRaises(PreviewPaused) as newer:
            check_event(self.env, self.product, asked, EventAdmission(Publication(1, 1, later), lambda: reading), move.browse())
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
