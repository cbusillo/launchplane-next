from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import cast
from unittest.mock import Mock, patch

from odoo.tests import TransactionCase

from launchplane.proxy_swap import FAILED, NEXT, Answers, SwapFailed

from .. import proxy_updates
from ..decisions import Decision, Question
from ..hosts import Host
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
        return Server(target, Mock(), live, current, NIGHT - age, Mock() if failed else None)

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
        self.assertEqual(self._look(live, replace(tested, since=NIGHT - timedelta(hours=23))), [])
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

    def test_a_yes_covers_small_versions_and_the_next_big_one_asks_again(self) -> None:
        for image, asked in (("traefik:v3.7.23@sha256:ab", 1), ("traefik:v3.8.3", 1), ("traefik:v4.0.0", 2)):
            with patch.object(proxy_updates, "TRAEFIK_IMAGE", image):
                proxy_updates.is_agreed(self.env, "live-one")
                self.assertEqual(len(self._questions()), asked, image)
                if image == "traefik:v3.7.23@sha256:ab":
                    self._say(self._questions(), YES)
                self.assertEqual(proxy_updates.is_agreed(self.env, "live-one"), asked == 1, image)

    def test_one_server_at_a_time_and_a_busy_one_makes_room_for_the_next(self) -> None:
        one, two = (self._server(name, live=False) for name in ("test-one", "test-two"))
        self.assertEqual(self._look(one, two), ["test-one"])
        self.answers["test-one"] = False
        self.assertEqual(self._look(one, two), ["test-one", "test-two"])
        self.answers["test-one"] = SwapFailed("no answer")
        self.assertEqual(self._look(one, two), ["test-one"])
        self.assertEqual(self._look(one, two, at=DAY), [])

    def test_a_failure_anywhere_stops_the_others(self) -> None:
        tested = self._server("test-one", live=False, current=True)
        went_back = self._server("test-two", live=False, failed=True)
        self.assertEqual(self._look(tested, went_back, self._server("live-one", live=True)), [])
        self.assertFalse(self._questions())

    def test_only_a_server_that_holds_a_site_in_use_is_live(self) -> None:
        def server(name: str, use: str, lane: str = "production") -> int:
            host = self.env["launchplane.host"].create({"name": name, "address": f"tcp://{name}:2396"})
            people = {"client_id": self.env.user["partner_id"].id, "responsible_id": self.env.ref("base.user_admin").id}
            product = self.env["launchplane.product"].create({"name": f"{name}-site", "production_use": use, **people})
            self.env["launchplane.lane.registration"].create({"product_id": product.id, "name": lane, "host_id": host.id})
            product.write({"active": name != "archived"})
            return host.ids[0]

        with patch.object(Host, "prepared", side_effect=self._prepared):
            live = {server("in-use", "live"), server("going", "first_live_release"), server("archived", "live")}
            others = {server("rehearsal", "prelaunch"), server("tests", "live", "testing")}
        found = proxy_updates.live_servers(self.env)
        self.assertLessEqual(live, found)
        self.assertFalse(others & found)

    @staticmethod
    def _prepared(name: str, _number: int | None = None) -> Host:
        return Host(None, name, f"tcp://{name}:2396", cast(Path, Mock(is_symlink=Mock(return_value=True))))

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
        failed.name = NEXT

        def rename(name: str) -> None:
            failed.name = name

        failed.rename = rename
        with (
            patch.object(proxy_updates, "read_alert_webhook", return_value="https://discord.com/api/webhooks/1"),
            patch.object(proxy_updates, "post_notice", side_effect=[False, True]) as post,
        ):
            for _ in range(3):
                proxy_updates.tell_failure(target, failed)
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
