import os
from contextlib import AbstractContextManager, closing, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from odoo.sql_db import db_connect
from odoo.tests import TransactionCase

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.proxy_swap import FAILED, WENT_BACK, Answers, SwapFailed

from .. import placement, proxy_updates
from ..decisions import Decision, Question
from ..hosts import Host, HostRecord
from ..proxy_updates import YES, Server
from ..requests import records

NIGHT = datetime(2026, 12, 31, 7, 30, tzinfo=UTC)
REAL_UPDATE = proxy_updates.update_server
DAY = datetime(2026, 12, 31, 17, 0, tzinfo=UTC)


class TestProxyUpdates(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.updated: list[str] = []
        self.answers: dict[str, object] = {}

        def update(_registry: object, server: Server) -> bool:
            self.updated.append(server.target.name)
            answer = self.answers.get(server.target.name, True)
            if isinstance(answer, Exception):
                raise answer
            return bool(answer)

        updating = patch.object(proxy_updates, "update_server", side_effect=update)
        updating.start()
        self.addCleanup(updating.stop)  # pyright: ignore[reportUnknownMemberType]

    @staticmethod
    def _server(name: str, *, live: bool, current: bool = False, age: timedelta = timedelta(days=2), failed: bool = False) -> Server:
        target = Host(1, name, "tcp://192.0.2.1:2396", Path("/none"))
        return Server(target, Mock(), live, current, NIGHT - age, carries_sites=True, failed=Mock() if failed else None)

    def _look(self, *servers: Server, at: datetime = NIGHT) -> list[str]:
        self.updated.clear()
        proxy_updates.update_one(self.env.registry, self.env, list(servers), at)
        return self.updated

    def _questions(self) -> Question:
        return records(self.env, Question).search([("step", "=like", "Proxy on %")])

    def _say(self, question: Question, words: str) -> None:
        # noinspection PyProtectedMember
        records(self.env, Decision)._decide(question, words)  # pyright: ignore[reportPrivateUsage]

    def test_a_live_server_waits_for_a_day_on_a_test_server_and_for_a_yes(self) -> None:
        live = self._server("live-one", live=True)
        tested = self._server("test-one", live=False, current=True)
        self.assertEqual(self._look(live), [], "Nothing was tried before.")
        for untried in (replace(tested, since=NIGHT - timedelta(hours=23)), replace(tested, carries_sites=False)):
            self.assertEqual(self._look(live, untried), [])
        self.assertFalse(self._questions())

        self.assertEqual(self._look(live, tested), [])
        question = self._questions()
        self.assertEqual(question.waiting_on, "you")
        self._look(live, tested)
        self.assertEqual(self._questions(), question, "It is asked once.")

        self._say(question, "Not yet")
        self.assertEqual(self._look(live, tested), [])
        self._say(question, YES)
        self.assertEqual(self._look(live, tested), ["live-one"])
        self.assertEqual(self._look(live, tested, at=DAY), [])

    def test_one_server_at_a_time_and_a_busy_one_makes_room_for_the_next(self) -> None:
        one, two = (self._server(name, live=False) for name in ("test-one", "test-two"))
        self.assertEqual(self._look(one, two), ["test-one"])
        self.answers["test-one"] = False
        self.assertEqual(self._look(one, two), ["test-one", "test-two"])
        self.answers["test-one"] = SwapFailed("no answer")
        self.assertEqual(self._look(one, two), ["test-one"])
        self.assertEqual(self._look(one, two, at=DAY), [])

    def test_a_server_where_it_failed_keeps_the_old_one_and_holds_up_no_other(self) -> None:
        tested = self._server("test-one", live=False, current=True)
        self._look(self._server("live-two", live=True), tested)
        self._say(self._questions(), YES)
        went_back = (self._server("test-two", live=False, failed=True), self._server("live-one", live=True, failed=True))
        self.assertEqual(self._look(*went_back, self._server("live-two", live=True), tested), ["live-two"])

    def test_a_server_that_cannot_be_updated_holds_up_no_other(self) -> None:
        self.answers["test-one"] = proxy_updates.ContainerHostError("no such image")
        servers = [self._server(name, live=False) for name in ("test-one", "test-two")]
        self.assertEqual(self._look(*servers), ["test-one", "test-two"])

    def test_a_live_site_without_a_server_of_its_own_makes_the_default_one_live(self) -> None:
        people = {"client_id": self.env.user["partner_id"].id, "responsible_id": self.env.ref("base.user_admin").id}
        with TemporaryDirectory() as root, patch.dict(os.environ, {"LAUNCHPLANE_CONTAINER_HOST_CREDENTIALS": root}):
            for name in ("default-one", "other-one"):
                prepared = Path(root) / "hosts" / name
                prepared.mkdir(parents=True)
                (prepared / "address").write_text(f"tcp://{name}.test:2376")
                (prepared / "current").symlink_to("fixture")
            default, other = (records(self.env, HostRecord).create([{"name": name}]) for name in ("default-one", "other-one"))
        host = Mock(list_marked=Mock(return_value=[]))
        with patch.object(placement, "default_host_record", return_value=default):
            for name, live in ((CONTROL_PRODUCT, False), ("unassigned-site", True)):
                product = self.env["launchplane.product"].search([("name", "=", name)]) or self.env["launchplane.product"].create(
                    [{"name": name, **people}]
                )
                self.env["launchplane.lane.registration"].create([{"product_id": product.id, "name": "production"}])
                self.assertIs(placement.host_is_live(self.env, default, host), live, name)
                self.assertFalse(placement.host_is_live(self.env, other, host))

    def _turn(self, _product: str, _lane: str) -> AbstractContextManager[object]:
        return nullcontext(self.turn)

    def test_a_live_server_waits_for_every_address_and_for_work_on_it(self) -> None:
        swap = patch.object(proxy_updates, "replace_proxy")
        store = Mock(turn=self._turn, working=lambda: self.working)
        self.turn, self.working = Mock(), dict[str, str]()
        written = Mock(read=Mock(return_value=Mock(written={"production.site.test": Mock()})))
        with (
            swap as replaced,
            patch.object(proxy_updates, "RequestStore", return_value=store),
            patch.object(proxy_updates, "TraefikProxy", return_value=written),
            patch.object(proxy_updates, "read_answers") as answers,
        ):
            for live, bad, turn, working, happens in (
                (True, ["www.example"], Mock(), {}, False),
                (False, ["www.example"], Mock(), {}, True),
                (True, [], None, {}, False),
                (True, [], Mock(), {"site": "move"}, False),
                (True, [], Mock(), {}, True),
            ):
                replaced.reset_mock()
                answers.return_value = Answers({}, frozenset(), frozenset(bad))
                self.turn, self.working = turn, working
                self.assertIs(REAL_UPDATE(self.env.registry, self._server("one", live=live)), happens)
                self.assertEqual(replaced.called, happens)

    def test_the_message_is_sent_until_it_arrives_and_then_only_once(self) -> None:
        target = Host(7, "live-one", "tcp://192.0.2.1:2396", Path("/none"))
        failed = Mock()
        failed.name = WENT_BACK

        def rename(name: str) -> None:
            failed.name = name

        failed.rename = rename
        with (
            patch.object(proxy_updates, "read_alert_webhook", return_value="https://discord.com/api/webhooks/1"),
            patch.object(proxy_updates, "post_notice", side_effect=[False, True]) as post,
        ):
            for _ in range(3):
                proxy_updates.tell_failure(self.env.registry, target, failed)
        self.assertEqual((post.call_count, failed.name), (2, FAILED))
        self.assertIn("live-one", post.call_args.kwargs["message"])

    def test_a_server_that_does_not_answer_keeps_no_other_one_waiting(self) -> None:
        reached = self._server("test-one", live=False)
        away = Mock(connect=Mock(side_effect=proxy_updates.ContainerHostError("away")))
        here = Mock(id=2, connect=Mock(return_value=Mock()))
        with (
            patch.object(proxy_updates, "waiting_hosts", return_value=[away, here]),
            patch.object(proxy_updates, "read_server", return_value=reached),
            patch.object(proxy_updates, "is_night", return_value=True),
        ):
            proxy_updates.update_proxies(self.env.registry, Event(), datetime.now(UTC), set())
        self.assertEqual(self.updated, ["test-one"])

    def test_an_update_under_way_elsewhere_is_not_taken_for_one_that_was_cut_off(self) -> None:
        with (
            closing(db_connect(self.env.cr.dbname).cursor()) as other,
            patch.object(proxy_updates, "waiting_hosts", return_value=[]) as look,
        ):
            other.execute("SELECT pg_advisory_xact_lock(%s, %s)", proxy_updates.PROXY_TURN)  # pyright: ignore[reportUnknownMemberType]
            proxy_updates.update_proxies(self.env.registry, Event(), datetime.now(UTC), set())
            look.assert_not_called()
            other.rollback()
            proxy_updates.update_proxies(self.env.registry, Event(), datetime.now(UTC), set())
            look.assert_called_once()
