import ast
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any, cast
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from lxml import etree
from odoo import api, fields, http, models
from odoo.tests import HttpCase, new_test_user  # pyright: ignore[reportUnknownVariableType]
from odoo.tools.safe_eval import safe_eval  # pyright: ignore[reportUnknownVariableType]

import launchplane.git_host as git_host
from launchplane.act import Status
from launchplane.backup import BackupFacts, Snapshot
from launchplane.git_host import GitHostError, MergedChange, NotABuild, PublishedCommits, Update
from launchplane.guest_backup import OTHER_BACKUP
from launchplane.instance import (
    InstanceState,
    LoadedRoute,
    OnHost,
    ProxySeen,
    Reading,
    RouteStatus,
    RunningInstance,
    WrittenRoute,
    web_address_of,
)
from launchplane.judge import Condition, Work, web_addresses_judged
from launchplane.record import Gate, Stands
from launchplane.running import LaneAnswer, running_answer
from launchplane.steps import Outcome

from .. import boundary, home, inventory, moves, release_reviews, release_start, requests, seat_reads, sites, store
from ..backups import Backup, receipt
from ..boundary import process_secrets
from ..home import Observed
from ..inventory import InventoryUnavailable
from ..people import SEAT
from ..recovery import eastern, version
from ..release_reviews import CHECKING_REVIEW
from ..release_state import minutes_and_seconds
from ..reports import Product
from ..requests import MoveRequest, records
from ..reviews import ReleaseReview
from ..store import EVENT_ACTOR, RequestStore, build_due_for_check
from .test_release_reviews import BASELINE, BUILD, COMMIT, ODOO_DESCRIPTION, transaction
from .test_seats import api_key

BOT_DESCRIPTION = {
    "publisher": {"repository": "owner/bot", "workflow": ".github/workflows/build.yml", "image": "fixture"},
    "single_instance": True,
    "health_path": "/health",
}
RUN = 50_721_961_399
UPDATE = Update(
    RUN,
    BUILD,
    changes=(
        MergedChange(
            "Clear the bot channel in batches, with a choice for alerts only",
            "## Client test notes\n\n"
            "Client change: `/clear` in the bot channel is faster and has a choice to clear only alerts.\n\n"
            "1. In the bot channel, run `/clear` and choose **Alerts**.",
        ),
        MergedChange(
            "Resolve the bot hostname on each bridge reconnect",
            "## Client test notes\n\nNothing for the Client to test: hostname resolution is part of the bridge transport.",
        ),
        MergedChange("Client change: Faster search", ""),
    ),
)
WHAT_CHANGED = "/clear in the bot channel is faster and has a choice to clear only alerts."
WRITTEN_FOR_A_RELEASE = "Mark the currently serving Discord Blue build Live"


class TestReleaseStart(HttpCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        held = patch.object(RequestStore, "transaction", transaction)
        held.start()
        cast(type[TestCase], cls).addClassCleanup(held.stop)
        cls.people: dict[str, Any] = {
            role: new_test_user(cls.env, login=f"start-{role}", groups=group)
            for role, group in (
                ("admin", "base.group_system"),
                ("staff", "launchplane.group_staff"),
                ("client", "launchplane.group_client"),
                ("seat", SEAT),
            )
        }
        settings = cls.env["ir.config_parameter"]
        settings.search([("key", "=", "launchplane.production_admin")]).unlink()
        settings.create({"key": "launchplane.production_admin", "value": str(cls.people["admin"].id)})
        cls.bot, cls.site = (
            records(cls.env, Product).create(
                [
                    {
                        "name": name,
                        "client_id": cls.people[client]["partner_id"].id,
                        "responsible_id": cls.env.uid,
                        "description": description,
                    }
                ]
            )
            for name, client, description in (
                ("start-bot", "admin", BOT_DESCRIPTION),
                ("start-site", "client", ODOO_DESCRIPTION),
            )
        )

    def setUp(self) -> None:
        super().setUp()
        self._sign_in("admin")

    def _sign_in(self, role: str) -> None:
        self.authenticate(f"start-{role}", f"start-{role}")  # pyright: ignore[reportUnknownMemberType]

    def _request(self, product: Product, lane: str, **values: object) -> MoveRequest:
        return records(self.env, MoveRequest).create(
            {"product": product.name, "product_id": product.id, "lane": lane, "work": Work.MOVE, "build": BASELINE, "stands": "done"}
            | values
        )

    @contextmanager
    def _live(
        self,
        product: Product,
        update: Update | None = UPDATE,
        *,
        tested: str = BUILD,
        unfit: str = "",
        serving: MoveRequest | None = None,
        checked: bool = True,
    ) -> Generator[Mock]:
        switched = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=2)
        ended = {"release_verdict": "committed", "ended_at": switched}
        live = serving or self._request(product, "production", **ended)
        self._request(product, "testing", run="77")
        if checked and product == self.site:
            self._passed(product, build=tested)
        testing = self._request(product, "testing", build=tested, release_verdict="committed", ended_at=switched)
        seen = self._host_answer(product, live, testing, unfit=unfit)
        with (
            patch.object(release_start, "lane_host", return_value=Mock()),
            patch.object(release_start, "read_from_host", return_value=seen),
            patch.object(release_start, "newest_update", return_value=update) as newest,
            patch.object(moves, "lane_host", return_value=Mock(id=None, is_default=True)),
            patch.object(moves, "read_admission_gate", return_value=Gate(process_secrets)),
            patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(BUILD, COMMIT)),
        ):
            yield newest

    # What the page is given: the instances a host reports, after the same trip as a real answer.
    @staticmethod
    def _host_answer(product: Product, *serving: MoveRequest, unfit: str = "") -> inventory.Snapshot:
        name, owner = str(product.name), product.ids[0]
        instances: list[RunningInstance] = []
        sends: dict[str, str] = {}
        lanes: list[LaneAnswer] = []
        owners: dict[tuple[str, str, str], int] = {}
        builds: dict[tuple[str, str], str] = {}
        for row in serving:
            lane, build, generation = str(row.lane), str(row.build), str(row.generation)
            container = f"{name}-{lane}"
            owners[name, lane, generation] = owner
            builds[name, lane] = build
            instances.append(
                RunningInstance(
                    product=name,
                    lane=lane,
                    build=build,
                    container=container,
                    state=InstanceState.RUNNING,
                    networks=(),
                    data_set=lane,
                    generation=generation,
                    settings_revision="live",
                )
            )
            sends[web_address_of(name, lane)] = container
            lanes.append(
                LaneAnswer(
                    product=name,
                    lane=lane,
                    condition=Condition.GOOD,
                    work=None,
                    a_move_is_at_work=False,
                    in_maintenance=False,
                    in_maintenance_since=None,
                    findings=[],
                    problems=[],
                    release_under_way=[],
                    left_unfinished=[],
                    unfit=[unfit] if unfit else [],
                    parts={},
                )
            )
        now = datetime.now(UTC)
        loaded = {address: LoadedRoute(container, RouteStatus.ENABLED) for address, container in sends.items()}
        written = {address: WrittenRoute(container, now) for address, container in sends.items()}
        proxy = ProxySeen(runs=True, back_soon_runs=True, written=written, loaded=loaded)
        reading = Reading(now, proxy, OnHost(instances, [], []), dict.fromkeys(sends))
        answer = running_answer(Status(reading, [], web_addresses_judged(reading)))
        answer.lanes = lanes
        return inventory.Snapshot(answer.model_dump_json().encode(), owners, dict.fromkeys(builds, owner), builds, {}, {})

    def _passed(self, product: Product, *, build: str = BUILD, hours_ago: int = 0) -> MoveRequest:
        facts = BackupFacts(
            product=str(product.name),
            lane="production",
            data_set="production",
            generation="check",
            build=BASELINE,
            settings_revision="live",
            files=True,
            registration=product.ids[0],
        )
        taken = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=hours_ago)
        backup = records(self.env, Backup).search([("product_id", "=", product.id)], limit=1) or records(self.env, Backup).create(
            receipt(product.ids[0], Snapshot("production@check", "check", taken, facts, received=True))
        )
        backup["captured_at"] = taken.replace(tzinfo=None)
        settings = RequestStore.description(product).settings_revision_for("testing")
        passed = {"passed_backup_id": backup.id, "passed_settings": settings}
        return self._request(product, "testing", work=Work.CHECK, build=build, **passed)

    def _call(self, model: str, method: str, number: int, **keywords: object) -> dict[str, Any]:
        params: dict[str, Any] = {"model": model, "method": method, "args": [[number]], "kwargs": keywords}
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": "call", "id": 1, "params": params}
        return self.url_open(f"/web/dataset/call_kw/{model}/{method}", json=payload).json()  # pyright: ignore[reportUnknownMemberType]

    def _open(self, product: Product, seen: str | None = None) -> models.BaseModel:
        seen = seen or self._top_line(product)["site_update_seen"]
        action = self._call("launchplane.product", "action_release_update", product.ids[0], context={"seen": seen})
        self.assertIn("result", action, action)
        self.env.invalidate_all()
        return self.env[action["result"]["res_model"]].browse(action["result"]["res_id"])

    def _press(self, dialog: models.BaseModel) -> dict[str, Any]:
        return self._call("launchplane.release.start", "action_start", dialog.ids[0])

    def _releases(self, product: Product) -> MoveRequest:
        self.env.invalidate_all()
        return records(self.env, MoveRequest).search([("product_id", "=", product.id), ("run", "=", str(RUN))])

    def test_every_press_on_one_offer_lands_on_the_same_release(self) -> None:
        for product, lane in ((self.bot, "production"), (self.site, "testing")):
            with self.subTest(product=product.name), self._live(product) as newest:
                dialog, other_tab = self._open(product), self._open(product)
                newest.assert_called_with(RequestStore.description(product).publishing_source, 77)
                self.assertTrue(dialog["next_step"])
                self.assertFalse(dialog["blocked"])
                pressed = [self._press(each)["result"] for each in (dialog, dialog, other_tab)]
                release = self._releases(product).ensure_one()
                self.assertEqual({action["type"] for action in pressed}, {"ir.actions.act_window_close"})
                self.assertEqual((release.lane, release.work, release.build), (lane, Work.MOVE, BUILD))
                self.assertEqual(str(release.saved_release_changes).splitlines(), [WHAT_CHANGED, "Faster search"])
                self.assertEqual(release["asked_by_id"], self.people["admin"])
                self.assertEqual(release["release_client_id"], product["client_id"])
                again = self._open(product)
                self.assertTrue(again["blocked"])
                self.assertEqual(self._top_line(product)["site_update_request"], release.id)
                self.assertIn("error", self._press(again))

    def test_a_press_after_testing_moved_on_starts_nothing(self) -> None:
        with self._live(self.bot):
            dialog = self._open(self.bot)
        with self._live(self.bot, tested="fixture@sha256:" + "d" * 64):
            self.assertIn("error", self._press(dialog))
        self.assertFalse(self._releases(self.bot))

    def test_a_press_after_updates_were_paused_asks_nobody(self) -> None:
        with self._live(self.site):
            dialog = self._open(self.site)
            self.site.releases_held = True
            self.env.flush_all()
            self.assertIn("error", self._press(dialog))
        self.assertFalse(self._releases(self.site))

    def test_a_version_published_again_after_the_window_opened_is_not_released(self) -> None:
        with self._live(self.bot):
            dialog = self._open(self.bot)
            with patch.object(
                git_host, "published_build", return_value=git_host.VerifiedBuild("fixture@sha256:" + "d" * 64, COMMIT)
            ):
                self.assertIn("error", self._press(dialog))
        self.assertFalse(self._releases(self.bot))

    def test_a_failed_release_can_be_started_again(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
            self._releases(self.bot).record_end(Stands.FAILED)
            self._press(self._open(self.bot))
        self.assertEqual(len(self._releases(self.bot)), 2)

    def test_nothing_that_changed_after_the_page_was_read_is_released_unseen(self) -> None:
        with self._live(self.bot) as newest:
            seen = self._top_line(self.bot)["site_update_seen"]
            for change in ({"build": "fixture@sha256:" + "d" * 64}, {"changes": UPDATE.changes[:1]}):
                newest.return_value = replace(UPDATE, **change)
                with self.subTest(change=change):
                    dialog = self._open(self.bot, seen)
                    self.assertTrue(dialog["blocked"])
                    self.assertIn("error", self._press(dialog))
        self.assertFalse(self._releases(self.bot))

    def test_the_release_screen_lists_changes_past_the_request_note_limit(self) -> None:
        detail = "Show a clearer message when the request completes and keep the new result available in the activity log."
        titles = [f"{number}. {detail}" for number in range(1, 61)]
        update = replace(UPDATE, changes=tuple(MergedChange(title, "") for title in titles))
        with self._live(self.site, update):
            offer = self._top_line(self.site)
            shown = str(offer["site_update"])
            self.assertTrue(all(title in shown for title in titles))
            dialog = self._open(self.site, offer["site_update_seen"])
            answer = self._press(dialog)
            self.assertIn("result", answer, answer)
            self.assertEqual(str(self._releases(self.site).saved_release_changes).splitlines(), titles)

    def test_only_a_client_must_know_what_changed_before_a_release_starts(self) -> None:
        with self._live(self.bot, replace(UPDATE, changes=())):
            self.assertTrue(self._top_line(self.bot)["site_update"])
            self._press(self._open(self.bot))
            self.assertTrue(self._releases(self.bot).saved_release_changes)
        with self._live(self.site, replace(UPDATE, changes=())):
            self.assertIn(self.people["client"]["partner_id"].display_name, self._refuses_to_start(self.site)["blocked"])

    def _top_line(self, product: Product) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": "launchplane.product",
            "method": "read",
            "args": [
                product.ids,
                [
                    "site_update",
                    "site_update_seen",
                    "site_update_again",
                    "site_update_left",
                    "site_update_request",
                    "site_update_check",
                ],
            ],
            "kwargs": {"context": {"site_update_reading": product.ids[0]}},
        }
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": "call", "id": 1, "params": params}
        answer = self.url_open("/web/dataset/call_kw/launchplane.product/read", json=payload).json()  # pyright: ignore[reportUnknownMemberType]
        return answer["result"][0]

    def test_the_page_says_what_waits_and_offers_the_button_only_then(self) -> None:
        with self._live(self.bot) as newest:
            ready = self._top_line(self.bot)
            self.assertIn(WHAT_CHANGED, ready["site_update"])
            self.assertTrue(ready["site_update_seen"])
            self.bot.releases_held = True
            held = self._top_line(self.bot)
            self.assertIn(WHAT_CHANGED, held["site_update"])
            self.assertTrue(self._open(self.bot)["blocked"])
            self.bot.releases_held = False
            newest.return_value = None
            unverified = self._top_line(self.bot)
            newest.return_value = replace(UPDATE, newer=False)
            current = self._top_line(self.bot)
            self.assertNotEqual(unverified["site_update"], current["site_update"])
            newest.side_effect = GitHostError("owner/bot is not shared with the App.")
            unknown = self._top_line(self.bot)
            self.assertIn("owner/bot is not shared with the App.", unknown["site_update"])
            self.assertNotIn(current["site_update"], unknown["site_update"])
            self.assertFalse(current["site_update_seen"] or unknown["site_update_seen"])

    def _seat_reads(self, product: Product) -> dict[str, Any]:
        self.people["seat"].write({"launchplane_seat_product_ids": [fields.Command.set(product.ids)]})
        seat_reads.recent_releases.clear()
        return self._ask_again(product)

    def _ask_again(self, product: Product) -> dict[str, Any]:
        cast(HttpCase, self).authenticate(None, None)  # pyright: ignore[reportUnknownMemberType]
        with patch.object(requests, "executor_running", return_value=True):
            headers = {"Authorization": f"Bearer {api_key(self.people['seat'])}"}
            answer = self.url_open(f"/lanes/{product.name}/release", headers=headers)  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(answer.status_code, HTTPStatus.OK, answer.text)
        return answer.json()

    # Whether the Director's own page shows one of its buttons that start a release.
    def _page_offers(self, product: Product) -> bool:
        self.env.flush_all()
        self.env.invalidate_all()
        self._sign_in("admin")
        products = cast(Any, self.env["launchplane.product"].with_user(self.people["admin"]))
        form: dict[str, str] = products.get_view(self.env.ref("launchplane.product_form").id)
        buttons = etree.fromstring(form["arch"]).xpath("//button[@name='action_release_update']")
        hidden_by = [[node.get("invisible") for node in (each, *each.iterancestors()) if node.get("invisible")] for each in buttons]
        words = {
            word.id for rules in hidden_by for rule in rules for word in ast.walk(ast.parse(rule)) if isinstance(word, ast.Name)
        }
        context = {"site_update_reading": product.ids[0]}
        with patch.object(requests, "executor_running", return_value=True):
            answer = self._call("launchplane.product", "read", product.ids[0], fields=sorted(words), context=context)
        self.assertIn("result", answer, answer)
        [page] = answer["result"]
        return any(not any(safe_eval(rule, dict(page)) for rule in rules) for rules in hidden_by)

    def _seat_agrees_with_the_page(self, product: Product) -> dict[str, Any]:
        offers = self._page_offers(product)
        told = self._seat_reads(product)
        self.assertEqual(bool(told["can_release"]), offers, told)
        return told

    def test_a_seat_reads_a_release_as_offered_only_when_the_page_offers_it(self) -> None:
        commits = PublishedCommits("live-commit", "tested-commit", 3)
        with self._live(self.bot) as newest, patch.object(seat_reads, "published_commits", return_value=commits):
            before = records(self.env, MoveRequest).search_count([]), records(self.env, ReleaseReview).search_count([])
            offered = self._seat_agrees_with_the_page(self.bot)
            self.assertEqual((offered["can_release"], offered["why"], offered["next"]), (True, "", "Director"))
            self.assertEqual((offered["live"]["commit"], offered["testing"]["commit"]), ("live-commit", "tested-commit"))
            self.assertEqual(offered["testing_commits_ahead"], 3)
            self.bot.releases_held = True
            self.assertEqual(self._seat_agrees_with_the_page(self.bot)["next"], "Director")
            self.bot.releases_held = False
            newest.return_value = replace(UPDATE, newer=False)
            self.assertEqual(self._seat_agrees_with_the_page(self.bot)["can_release"], False)
            newest.side_effect = GitHostError("owner/secret is not shared with the App.")
            unknown = self._seat_agrees_with_the_page(self.bot)
            self.assertIsNone(unknown["can_release"])
            self.assertNotIn("secret", str(unknown))
            newest.side_effect, newest.return_value = None, UPDATE
            with patch.object(seat_reads, "published_commits", side_effect=GitHostError("No.")):
                self.assertIsNone(self._seat_reads(self.bot)["can_release"], "GitHub stopped answering halfway.")
            with patch.object(release_start, "read_from_host", side_effect=InventoryUnavailable("secret.example did not answer.")):
                unread = self._seat_agrees_with_the_page(self.bot)
            self.assertIsNone(unread["can_release"])
            self.assertNotIn("secret", str(unread))
            after = records(self.env, MoveRequest).search_count([]), records(self.env, ReleaseReview).search_count([])
            self.assertEqual(after, before, "Reading started something.")

    def test_a_release_under_way_is_not_offered_to_a_seat_either_and_a_stuck_one_names_who_is_needed(self) -> None:
        with self._live(self.bot), patch.object(seat_reads, "published_commits", return_value=PublishedCommits()):
            self._press(self._open(self.bot))
            release = self._releases(self.bot)
            going = self._seat_agrees_with_the_page(self.bot)
            self.assertEqual((going["can_release"], going["next"], going["request"]), (False, "Launchplane", release.id))
            self.bot.releases_held = True
            self.assertEqual(self._seat_agrees_with_the_page(self.bot)["next"], "Director", "Only they can resume.")
            self.bot.releases_held = False
            release.write({"stands": Stands.WORKING, "saved_error": "Help.", "waiting_for": "Control administrator"})
            self.assertEqual(self._seat_agrees_with_the_page(self.bot)["next"], "An agent")

    def test_a_question_that_could_not_be_asked_yet_keeps_the_release_back_for_a_seat_too(self) -> None:
        with self._live(self.site), patch.object(seat_reads, "published_commits", return_value=PublishedCommits()):
            self.assertTrue(self._seat_agrees_with_the_page(self.site)["can_release"])
            later = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=1)
            asked = {"saved_release_changes": "Shipping totals", "retry_at": later}
            question = self._request(self.site, "testing", build=BUILD, **asked)
            told = self._seat_agrees_with_the_page(self.site)
            self.assertEqual((told["can_release"], told["request"]), (False, question.id))

    def test_a_seat_that_asks_again_at_once_gets_the_last_answer_with_its_time(self) -> None:
        with self._live(self.bot) as newest, patch.object(seat_reads, "published_commits", return_value=PublishedCommits()):
            first = self._seat_reads(self.bot)
            asked = newest.call_count
            self.assertEqual((self._ask_again(self.bot), newest.call_count), (first, asked))
            with patch.object(seat_reads, "ASK_AGAIN_AFTER", timedelta(0)):
                self._ask_again(self.bot)
            self.assertGreater(newest.call_count, asked)

    def test_a_seat_hears_that_the_client_said_no_but_not_their_words(self) -> None:
        with self._live(self.site), patch.object(seat_reads, "published_commits", side_effect=GitHostError("No.")):
            self._request(self.site, "testing", build=BUILD, saved_release_changes="Shipping totals")
            review = self._review()
            asked = self._seat_reads(self.site)
            self.assertEqual((asked["can_release"], asked["next"]), (False, "Client"))
            review.write({"decision": "reject", "reason": "The prices are wrong."})
            rejected = self._seat_reads(self.site)
            self.assertEqual((rejected["can_release"], rejected["next"]), (False, "An agent"))
            self.assertEqual((rejected["testing"]["commit"], rejected["testing_commits_ahead"]), (seat_reads.UNKNOWN, None))
            for private in ("The prices are wrong.", self.site["client_id"].display_name):
                self.assertNotIn(private, str(asked) + str(rejected))

    def test_every_reason_says_who_acts_next(self) -> None:
        self.assertEqual(set(seat_reads.RELEASE_NEXT), set(release_start.Why))

    def test_an_unknown_running_version_never_reads_as_an_update_that_is_ready(self) -> None:
        with self._live(self.bot):
            ready = self._top_line(self.bot)["site_update"]
            self.bot.sudo().production_use = "live"
            with patch.object(release_start, "observe", return_value=Observed(checks={})):
                unknown = self._top_line(self.bot)
                self.assertNotIn(ready, unknown["site_update"])
                self.assertFalse(unknown["site_update_seen"])
                self._refuses_to_start(self.bot)

    def test_testing_work_under_way_keeps_its_progress_one_press_away(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
            shown = self._top_line(self.bot)["site_update_request"]
            self.assertEqual(shown, self._releases(self.bot).id)
            self._releases(self.bot).record_end(Stands.DONE)
            self.assertEqual(self._details(self.bot, {"site_release_request": shown})["res_id"], shown)

    def test_a_version_is_named_by_its_date_and_by_its_time_only_beside_another_that_day(self) -> None:
        noon = datetime(2026, 12, 21, 17, tzinfo=UTC).replace(tzinfo=None)
        alone, early, late = (
            self._request(self.bot, "production", saved_release_changes=note, ended_at=ended)
            for note, ended in (
                (WRITTEN_FOR_A_RELEASE, noon + timedelta(days=1)),
                (f"Client change: {WHAT_CHANGED}", noon),
                ("Bridge delivery on launchplane-next", noon + timedelta(hours=2)),
            )
        )
        back = self._request(self.bot, "production", rollback_to_id=alone.id, ended_at=noon + timedelta(days=9))
        rekeyed = self._request(self.bot, "production", settings_source_id=back.id, ended_at=noon + timedelta(days=10))
        for later in (back, rekeyed):
            self.assertEqual(version(later), version(alone))
        self.assertNotRegex(version(alone), r"[AP]M")
        self.assertNotEqual(version(early), version(late))
        with patch.multiple(sites, request=True, signed_in_director=lambda: True):
            self.assertEqual(alone["site_note"], WRITTEN_FOR_A_RELEASE)
            self.assertEqual(early["site_note"], WHAT_CHANGED)
            self.assertIn(alone["site_title"], back["site_note"])
            self.assertNotIn(WRITTEN_FOR_A_RELEASE, back["site_note"])
            self.assertIn("Dec 30", back["site_title"])
            done = back["site_note"]
            back.write({"stands": Stands.FAILED})
            back.invalidate_recordset(["site_note"])
            self.assertIn(alone["site_title"], back["site_note"])
            self.assertNotEqual(back["site_note"], done, "A release that failed didn't go back.")
            listed = self._request(self.bot, "production", saved_release_changes=f"- {WHAT_CHANGED}\n- More", ended_at=noon)
            self.assertEqual(listed["site_note"], WHAT_CHANGED)
            self.assertNotIn(WRITTEN_FOR_A_RELEASE, rekeyed["site_note"])
            tested = self._request(self.bot, "testing", ended_at=noon)
            # A date from an earlier year names its year.
            self.assertRegex(home.serving_name(tested), r"^Dec \d+(, \d{4})?, \d+:\d\d [AP]M$", "Two on one day read differently.")
            refreshed = self._request(self.bot, "testing", work=Work.REFRESH, build=False)
            self.assertTrue(refreshed["site_title"])

    def test_the_dialog_names_a_client_who_decides_and_nobody_under_standing_acceptance(self) -> None:
        client = self.people["client"]["partner_id"].display_name
        with self._live(self.site):
            asking = self._open(self.site)
            self.assertIn(client, asking["next_step"])
            self.assertNotIn("offline", asking["next_step"])
            self.assertTrue(asking["asks_client"])
            self.site.sudo().production_use = "prelaunch"
            pressing = self._open(self.site)
            self.assertNotIn(client, pressing["next_step"])
            self.assertFalse(pressing["asks_client"])

    def test_a_press_starts_nothing_once_the_window_is_no_longer_true(self) -> None:
        with self._live(self.bot):
            dialog = self._open(self.bot)
            dialog.write({"start": "pick", "pick_at": datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)})
            self.assertIn("error", self._press(dialog))
            dialog["start"] = "now"
            self.bot["client_id"] = self.people["client"]["partner_id"]
            self.assertIn("error", self._press(dialog))
        self.assertFalse(self._releases(self.bot))

    def test_two_versions_of_one_day_are_told_apart_even_when_one_failed_or_waits(self) -> None:
        noon = (
            datetime.now(ZoneInfo("America/New_York"))
            .replace(hour=12, minute=0, second=0, microsecond=0)
            .astimezone(UTC)
            .replace(tzinfo=None)
        )
        first = self._request(self.bot, "production", stands="failed", ended_at=noon)
        alone = version(first)
        for other in ({"stands": "failed", "ended_at": noon + timedelta(hours=1)}, {"stands": "waiting", "create_date": noon}):
            row = self._request(self.bot, "production", **other)
            with self.subTest(other=other["stands"]):
                self.assertNotEqual(version(first), version(row))
                self.assertNotEqual(version(first), alone)
            row.unlink()
        self.assertEqual(version(first), alone)

    def test_the_window_says_offline_only_for_a_site_that_goes_offline(self) -> None:
        self.site.sudo().production_use = "prelaunch"
        with self._live(self.site):
            self.assertIn("offline", self._open(self.site)["next_step"])
            plain = {name: value for name, value in self.bot["description"].items() if name != "single_instance"}
            self.site.sudo()["description"] = plain
            self.assertNotIn("offline", self._open(self.site)["next_step"])
        with self._live(self.bot):
            self.assertIn("offline", self._open(self.bot)["next_step"])

    def test_no_offer_while_nothing_can_start(self) -> None:
        with self._live(self.bot) as newest:
            for update in (None, Update(RUN, BUILD, newer=False), Update(RUN, BASELINE)):
                newest.return_value = update
                with self.subTest(update=update):
                    self._refuses_to_start(self.bot)
            newest.return_value = UPDATE
            self.bot.releases_held = True
            self._refuses_to_start(self.bot)
            self.bot.releases_held = False
            with patch.object(release_start, "read_from_host", side_effect=InventoryUnavailable("The host did not answer.")):
                self.assertIn("The host did not answer.", self._refuses_to_start(self.bot)["blocked"])
            working = self._request(self.bot, "production", stands="working")
            self._refuses_to_start(self.bot)
            self.assertEqual(self._top_line(self.bot)["site_update_request"], working.id)

    def _refuses_to_start(self, product: Product) -> models.BaseModel:
        dialog = self._open(product)
        self.assertTrue(dialog["blocked"])
        self.assertIn("error", self._press(dialog))
        self.assertFalse(self._releases(product))
        return dialog

    def _review(self, **values: object) -> models.BaseModel:
        review = {
            "product_id": self.site.id,
            "client_id": self.site["client_id"].id,
            "testing_id": values.get("testing_id") or self._request(self.site, "testing", build=BUILD).id,
            "build": BUILD,
            "changes": "Shipping totals",
            "invited_at": fields.Datetime.now(),  # pyright: ignore[reportUnknownMemberType]
            "baseline_id": records(self.env, MoveRequest)
            .search([("product_id", "=", self.site.id), ("lane", "=", "production")], order="id desc", limit=1)
            .id,
            "notice_id": self.env["mail.message"].create([{"body": "A new update is ready."}]).id,
        }
        return self.env["launchplane.release.review"].create([review | values])

    def test_a_client_who_has_or_rejected_this_build_is_not_asked_again(self) -> None:
        with self._live(self.site):
            asked = self._request(self.site, "testing", build=BUILD, saved_release_changes="Shipping totals")
            review = self._review()
            self._refuses_to_start(self.site)
            self.assertEqual(self._top_line(self.site)["site_update_request"], asked.id)
            review.write({"decision": "reject", "reason": "The prices are wrong."})
            self.assertIn("The prices are wrong.", self._refuses_to_start(self.site)["blocked"])

    def test_a_review_the_client_can_no_longer_accept_can_be_sent_again(self) -> None:
        with self._live(self.site):
            review = self._review()
            self.assertTrue(self._open(self.site)["blocked"])
            message = review["notice_id"]
            review["notice_id"] = False
            self.assertFalse(self._open(self.site)["blocked"])
            review["notice_id"] = message
            changed = datetime.now(UTC).replace(tzinfo=None)
            self._request(self.site, "production", release_verdict="committed", ended_at=changed - timedelta(days=1))
            self.assertFalse(self._open(self.site)["blocked"])
            self._request(self.site, "production", release_verdict="committed", ended_at=changed + timedelta(minutes=1))
            self.assertTrue(
                self._open(self.site, seen="any")["blocked"], "The version passed on data from before production changed."
            )

    def test_no_offer_while_any_work_waits_for_testing(self) -> None:
        with self._live(self.site):
            for work, build in ((Work.MOVE, BASELINE), (Work.REFRESH, False)):
                with self.subTest(work=work):
                    waiting = self._request(self.site, "testing", work=work, build=build, stands="waiting", agent_move=True)
                    self.assertEqual(self._not_ready(self.site)["site_update_request"], waiting.id)
                    waiting.stands = "done"
                    self.env.flush_all()
            self.assertFalse(self._open(self.site)["blocked"])

    def test_a_version_is_ready_only_when_testing_runs_that_build_and_passed(self) -> None:
        earlier = "fixture@sha256:" + "e" * 64
        with self._live(self.site, tested=earlier):
            stopped = self._request(self.site, "testing", build=BUILD, stands="cancelled")
            shown = {"not on Testing": self._not_ready(self.site)}
            stopped.stands = "replaced"
            review = self._review(build=earlier, testing_id=self._request(self.site, "testing", build=earlier).id)
            shown["reviewing the last one"] = self._not_ready(self.site)
            review["notice_id"] = False
            shown["not there yet"] = self._not_ready(self.site)
            self.site.sudo().testing_refused = "GitHub did not answer."
            shown["refused"] = self._not_ready(self.site)
            self.assertIn("GitHub did not answer.", shown["refused"]["site_update"])
            store.set_testing_hold(self.env, self.site, True)
            shown["on hold"] = self._not_ready(self.site)
            store.set_testing_hold(self.env, self.site, False)
            self.assertEqual(self._not_ready(self.site), shown["not there yet"], "The page repeats a refusal from the hold.")
            automatic = {"build": BUILD, "asked_by": EVENT_ACTOR, "agent_move": True}
            move = self._request(self.site, "testing", stands="waiting", **automatic)
            with patch.object(requests, "executor_running", return_value=True):
                waiting = self._not_ready(self.site)
            move.stands = "working"
            shown["worker stopped"] = self._not_ready(self.site)
            with patch.object(requests, "executor_running", return_value=True):
                shown["being tested"] = self._not_ready(self.site)
            self.assertEqual(shown["being tested"], waiting)
            self.assertEqual(waiting["site_update_request"], move.id)
            move.record_end(Stands.FAILED)
            shown["failed"] = self._not_ready(self.site)
            self.assertEqual(shown["failed"]["site_update_request"], move.id)
        with self._live(self.site):
            serving = records(self.env, MoveRequest).search(
                [("product_id", "=", self.site.id), ("lane", "=", "testing")], order="id desc", limit=1
            )
            serving.write({"work": Work.REFRESH, "stands": "failed"})
            move.stands = "replaced"
            shown["failed refresh"] = self._not_ready(self.site)
            self.assertEqual(shown["failed refresh"]["site_update_request"], serving.id)
        self.assertEqual(len({each["site_update"] for each in shown.values()}), len(shown))
        with self._live(self.site):
            self.assertTrue(self._top_line(self.site)["site_update_seen"])

    def test_a_version_is_not_ready_while_a_part_of_testing_is_wrong(self) -> None:
        with self._live(self.site, unfit="The background service is stopped"):
            self._not_ready(self.site)

    def test_a_version_is_offered_only_once_it_passed_on_fresh_live_data(self) -> None:
        with self._live(self.site, checked=False):
            shown = {"not checked yet": self._not_ready(self.site)}
            self.assertFalse(shown["not checked yet"]["site_update_check"])
            check = self._request(self.site, "testing", work=Work.CHECK, build=BUILD)
            check.record_end(Stands.FAILED)
            shown["failed"] = self._not_ready(self.site)
            self.assertEqual(shown["failed"]["site_update_request"], check.id)
            check.record_end(Stands.CANCELLED, {"cancel_asked_by_id": self.env.uid})
            shown["stopped"] = self._not_ready(self.site)
            passed = self._passed(self.site, hours_ago=25)
            shown["too old"] = self._not_ready(self.site)
            self.assertEqual(len({each["site_update"] for each in shown.values()}), len(shown))
            for name in ("failed", "stopped", "too old"):
                self.assertTrue(shown[name]["site_update_check"], name)

            answer = self._call("launchplane.product", "action_check_again", self.site.ids[0])
            self.env.invalidate_all()
            again = records(self.env, MoveRequest).browse(answer["result"]["res_id"])
            self.assertEqual((again.work, again.build, again.lane), (Work.CHECK, BUILD, "testing"))
            self.assertEqual(self._not_ready(self.site)["site_update_request"], again.id)
            again.stands = "failed"
            self.env.flush_all()
            passed["passed_backup_id"]["captured_at"] = datetime.now(UTC).replace(tzinfo=None)
            self.assertFalse(self._open(self.site)["blocked"])
            for ended in (Stands.CANCELLED, Stands.FAILED):
                passed.record_end(ended)
                self._not_ready(self.site)
            passed.record_end(Stands.DONE)
            self.env.flush_all()
            self.assertIn("error", self._call("launchplane.product", "action_check_again", self.site.ids[0]))

    def test_a_website_that_cleans_its_copies_is_offered_a_version_only_once_it_passed_on_fresh_live_data(self) -> None:
        cleaned = {"image": "postgres:18", "testing": {"clean": ["clean"], "check": ["check"]}}
        self.site.sudo().description = {"database": cleaned, "publisher": BOT_DESCRIPTION["publisher"]}
        with self._live(self.site, checked=False):
            self._not_ready(self.site)
            self._passed(self.site)
            self.env.flush_all()
            self.assertFalse(self._open(self.site)["blocked"])

    def test_a_website_that_cannot_clean_its_copies_says_so_instead_of_offering_a_release_or_a_check(self) -> None:
        self.site.sudo().description = {"database": {"image": "postgres:18"}, "publisher": BOT_DESCRIPTION["publisher"]}
        with self._live(self.site):
            line = self._not_ready(self.site)
            self.assertEqual((line["site_update"], line["site_update_check"]), (release_start.Why.CANNOT_TEST, False))

    def test_each_new_version_of_a_website_that_cleans_its_copies_is_due_a_check_and_no_other_website_is(self) -> None:
        cleaned = {"database": {"image": "postgres:18", "testing": {"clean": ["clean"], "check": ["check"]}}}
        for description, due in (({}, False), ({"database": {"image": "postgres:18"}}, False), (cleaned, True)):
            self.site.sudo().description = description
            with cast(TestCase, self).subTest(description=description):
                for released, tested in ((BASELINE, BUILD), (BUILD, f"fixture@sha256:{'c' * 64}")):
                    ended = datetime.now(UTC).replace(tzinfo=None)
                    self._request(self.site, "production", build=released, release_verdict="committed", ended_at=ended)
                    self._request(self.site, "testing", build=tested, release_verdict="committed", ended_at=ended)
                    asked = build_due_for_check(self.site, RequestStore.description(self.site))
                    self.assertEqual(asked, tested if due else None)

    def test_a_live_website_is_taken_over_first_and_its_versions_are_checked_on_fresh_data_only_after_that(self) -> None:
        cleaned = {"database": {"image": "postgres:18", "testing": {"clean": ["clean"], "check": ["check"]}}}
        self.site.sudo().write({"description": cleaned, "production_use": "live"})
        description, ended = RequestStore.description(self.site), datetime.now(UTC).replace(tzinfo=None)
        self._request(self.site, "testing", build=BUILD, release_verdict="committed", ended_at=ended)
        rules = [release_reviews.awaits_adoption(self.site, description), build_due_for_check(self.site, description)]
        self.assertEqual(rules, [True, None])
        self._request(self.site, "production", build=BASELINE, release_verdict="committed", ended_at=ended)
        rules = [release_reviews.awaits_adoption(self.site, description), build_due_for_check(self.site, description)]
        self.assertEqual(rules, [False, BUILD])

    def _not_ready(self, product: Product) -> dict[str, Any]:
        self.env.invalidate_all()
        line = self._top_line(product)
        self.assertFalse(line["site_update_seen"])
        self._refuses_to_start(product)
        return line

    def test_the_first_live_release_can_send_the_build_prelaunch_already_serves(self) -> None:
        with self._live(self.site, Update(RUN, BASELINE, newer=False), tested=BASELINE):
            self.site.sudo().production_use = "first_live_release"
            self.assertFalse(self._open(self.site)["blocked"])

    def test_progress_follows_a_review_that_the_client_rejects_reopens_and_accepts(self) -> None:
        review = self._review()
        testing = self._request(
            self.site,
            "testing",
            build=BUILD,
            ended_at=fields.Datetime.now(),  # pyright: ignore[reportUnknownMemberType]
            release_client_id=self.site["client_id"].id,
            saved_answer={"release_review": {"review": review.id}},
        )
        waiting = testing["work_progress"]
        self.assertIn(self.site["client_id"].display_name, waiting)
        self.assertTrue(testing["release_unsettled"])
        self.assertEqual(cast(Any, testing).action_follow_release()["res_id"], testing.id)
        with patch.object(boundary, "mask_history", return_value={}):
            testing.invalidate_recordset()
            self.assertTrue(testing.with_user(self.people["admin"])["release_unsettled"])
        testing.invalidate_recordset()
        review.write({"decision": "reject", "reason": "The prices are wrong."})
        testing.invalidate_recordset()
        self.assertIn("The prices are wrong.", testing["work_progress"])
        self.assertFalse(testing["release_unsettled"])
        reopened = self._review(decision="accept")
        review["reopened_review_id"] = reopened.id
        released = self._request(self.site, "production", build=BUILD, stands="working", release_review_id=reopened.id)
        testing.invalidate_recordset()
        self.assertEqual(testing["release_next_id"], released)
        self.assertNotEqual(testing["work_progress"], waiting)

    def test_an_admission_refusal_reaches_the_person_unchanged(self) -> None:
        with self._live(self.bot):
            dialog = self._open(self.bot)
            with patch.object(git_host, "published_build", side_effect=NotABuild("Run 5 published no image.")):
                refused = self._press(dialog)
        self.assertEqual(refused["error"]["data"]["message"], "Run 5 published no image.")
        self.assertFalse(self._releases(self.bot))

    def test_staff_and_clients_cannot_open_the_dialog(self) -> None:
        with self._live(self.site) as newest:
            for role in ("staff", "client"):
                self._sign_in(role)
                with self.subTest(role=role):
                    self.assertIn("error", self._call("launchplane.product", "action_release_update", self.site.ids[0]))
            newest.assert_not_called()

    def test_a_finished_testing_step_leads_to_the_production_release(self) -> None:
        released = self._request(self.bot, "production", stands="working")
        testing = self._request(
            self.bot,
            "testing",
            ended_at=fields.Datetime.now(),  # pyright: ignore[reportUnknownMemberType]
            saved_answer={"release_review": {"standing_acceptance": True, "request": released.id}},
        )
        alone = self._request(self.bot, "testing", ended_at=testing.ended_at)
        self.assertEqual(testing["release_next_id"], released)
        self.assertNotEqual(testing["work_progress"], alone["work_progress"])
        self.assertFalse(alone["release_next_id"])
        self.assertFalse(released["release_next_id"])

    def _box(self, product: Product) -> dict[str, Any]:
        self.env.flush_all()
        self.env.invalidate_all()
        names = [
            "site_release",
            "site_release_line",
            "site_release_kept",
            "site_release_changes",
            "site_release_request",
            "site_release_cancel",
            "site_release_time",
            "site_release_state",
            "site_release_busy",
            "site_step",
            "site_step_times",
            "site_step_request",
            "site_offline_since",
        ]
        params: dict[str, Any] = {"model": "launchplane.product", "method": "read", "args": [product.ids, names], "kwargs": {}}
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": "call", "id": 1, "params": params}
        with patch.object(requests, "executor_running", return_value=True):
            answer = self.url_open("/web/dataset/call_kw/launchplane.product/read", json=payload).json()  # pyright: ignore[reportUnknownMemberType]
        self.assertIn("result", answer, answer)
        return answer["result"][0]

    def test_a_pressed_release_is_followed_until_it_is_live(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
        release = self._releases(self.bot)
        going = self._box(self.bot)
        self.assertEqual((going["site_release_request"], going["site_release_busy"]), (release.id, True))
        self.assertIn(WHAT_CHANGED, going["site_release_changes"])
        self.assertFalse(going["site_release_kept"])
        release.stands = Stands.WORKING
        self.assertEqual(self._box(self.bot), going)
        release.release_pause_seconds = 72
        ended = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=5)
        release.record_end(Stands.DONE, {"release_verdict": "committed"}, at=ended)
        live = self._box(self.bot)
        self.assertIn(eastern(ended), live["site_release_line"])
        self.assertIn(minutes_and_seconds(72), live["site_release_line"])
        self.assertFalse(live["site_release_busy"])
        release.ended_at = ended - timedelta(days=2)
        self.assertFalse(self._box(self.bot)["site_release"])

    def test_the_steps_and_the_time_offline_belong_to_the_update_that_is_running(self) -> None:
        closed = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=6)
        started = {"attempt_ids": [fields.Command.create({})], "release_original": "old"}
        update = self._request(self.site, "production", stands="working", **started)
        self._request(self.site, "production", stands="failed", release_pause_observed_at=closed, **started)
        self._request(self.site, "production", stands="waiting")
        shown = self._box(self.site)
        self.assertEqual((shown["site_step_request"], shown["site_offline_since"]), (update.id, False))
        self.assertTrue(shown["site_step"])
        update.release_original = False
        self.assertFalse(self._box(self.site)["site_step"], "A first release closes nothing.")
        update.write({"release_original": "old", "release_pause_observed_at": closed})
        offline = self._box(self.site)
        self.assertNotEqual(offline["site_step"], shown["site_step"])
        self.assertEqual(offline["site_offline_since"], str(closed))
        self.assertRegex(offline["site_step_times"], rf"\d:\d\d:{closed.second:02d} ")
        update.write({"needs_operator": True, "waiting_for": "Storage operator", "error": "No answer."})
        stuck = self._box(self.site)
        self.assertEqual((stuck["site_step"], stuck["site_offline_since"]), (False, str(closed)))

    def test_a_release_that_ends_early_leaves_naming_the_version_to_the_servers(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
        release = self._releases(self.bot)
        release.record_end(Stands.FAILED, {"error": "The host did not answer.", "release_verdict": "none"})
        failed = self._box(self.bot)
        self.assertTrue(failed["site_release_line"])
        self.assertTrue(failed["site_release_kept"])
        self.assertEqual(failed["site_release_request"], release.id)
        self.assertFalse(failed["site_release_busy"])
        self.assertEqual(self._details(self.bot, failed)["res_id"], release.id)

    def _details(self, product: Product, box: dict[str, Any]) -> dict[str, Any]:
        shown = {"release": box["site_release_request"]}
        answer = self._call("launchplane.product", "action_release_details", product.ids[0], context=shown)
        self.assertIn("result", answer, answer)
        return answer["result"]

    def test_details_opens_the_release_the_page_showed_after_that_step_ended(self) -> None:
        with self._live(self.site):
            self._press(self._open(self.site))
        asked = self._releases(self.site)
        box = self._box(self.site)
        self.assertEqual(box["site_release_request"], asked.id)
        asked.record_end(Stands.DONE, {"answer": {"release_review": {"review": self._review(testing_id=asked.id).id}}})
        self.env.flush_all()
        self.assertEqual(self._details(self.site, box)["res_id"], asked.id)

    def test_the_box_says_who_decides_and_then_follows_the_release_they_accepted(self) -> None:
        client = self.people["client"]["partner_id"]
        with self._live(self.site):
            self._press(self._open(self.site))
        question = self._releases(self.site)
        review = self._review(testing_id=question.id)
        answer = {"release_review": {"review": review.id, "waiting": CHECKING_REVIEW, "next_actor": "Testing operator"}}
        question.record_end(Stands.DONE, {"answer": answer})
        asking = self._box(self.site)
        self.assertIn(client.display_name, asking["site_release_line"])
        self.assertTrue(asking["site_release_busy"])
        notice = review["notice_id"]
        review["notice_id"] = False
        self.assertFalse(self._box(self.site)["site_release_busy"])
        review["notice_id"] = notice
        review.write({"decision": "accept", "decided_by_id": self.people["client"].id, "decided_at": fields.Datetime.now()})  # pyright: ignore[reportUnknownMemberType]
        accepted = self._request(self.site, "production", build=BUILD, stands="working", release_review_id=review.id)
        going = self._box(self.site)
        self.assertEqual(going["site_release_request"], accepted.id)
        self.assertNotIn(client.display_name, going["site_release_line"])

    def test_a_planned_release_says_when_from_the_press_on(self) -> None:
        opens = datetime.now(UTC).replace(tzinfo=None, second=0, microsecond=0) + timedelta(hours=3)
        with self._live(self.bot):
            dialog = self._open(self.bot)
            dialog.write({"start": "pick", "pick_at": opens})
            self.assertNotIn("error", self._press(dialog))
        planned = eastern(opens, show_date=True)
        release = self._releases(self.bot)
        self.assertEqual(release.release_at, opens)
        self.assertIn(planned, self._box(self.bot)["site_release_line"])
        release.write({"release_review_id": self._review(product_id=self.bot.id, decision="accept").id})
        release.write({"waiting_for": "Release window", "retry_at": opens, "error": "After hours."})
        self.assertIn(planned, self._box(self.bot)["site_release_line"])

    def test_going_back_ends_in_the_same_box(self) -> None:
        with self._live(self.bot):
            live = records(self.env, MoveRequest).search(
                [("product_id", "=", self.bot.id), ("lane", "=", "production")], order="id desc", limit=1
            )
        earlier = self._request(self.bot, "production", build=BUILD)
        back = self._request(self.bot, "production", stands="working", rollback_of_id=live.id, rollback_to_id=earlier.id)
        going = self._box(self.bot)
        self.assertEqual((going["site_release_request"], going["site_release_busy"]), (back.id, True))
        ended = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        back.record_end(Stands.DONE, {"release_verdict": "committed"}, at=ended)
        done = self._box(self.bot)
        self.assertIn(eastern(ended), done["site_release_line"])
        self.assertFalse(done["site_release_busy"])
        # The page drops a live release once a newer version is ready. After going back, one always is.
        self.assertNotEqual(done["site_release"], "live")

    def test_a_rejection_shows_the_clients_words_and_which_version_they_mean(self) -> None:
        with self._live(self.site):
            self._press(self._open(self.site))
        question = self._releases(self.site)
        earlier = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=30)
        refresh = self._request(self.site, "testing", work=Work.REFRESH, build=False, ended_at=earlier)
        review = self._review(testing_id=refresh.id, decision="reject", reason="The prices are wrong.")
        question.record_end(Stands.DONE, {"answer": {"release_review": {"review": review.id}}})
        line = self._box(self.site)["site_release_line"]
        for told in ("The prices are wrong.", version(question), self.site["client_id"].display_name):
            self.assertIn(told, line)

    def test_a_question_that_ended_without_an_answer_leaves_release_on_offer(self) -> None:
        with self._live(self.site):
            self._press(self._open(self.site))
        question = self._releases(self.site)
        ended = {"release_review": {"waiting": "Production changed. Request it again.", "next_actor": "Release requester"}}
        question.record_end(Stands.DONE, {"answer": ended})

        def shown_unmasked(_row: MoveRequest, diagnostics: dict[str, Any], _checks: object) -> dict[str, Any]:
            return diagnostics

        with patch.object(boundary, "mask_history", side_effect=shown_unmasked):
            box = self._box(self.site)
            self.assertIn(ended["release_review"]["waiting"], box["site_release_line"])
            self.assertFalse(box["site_release_busy"])
            question.retry_at = datetime.now(UTC).replace(tzinfo=None)
            self.assertTrue(self._box(self.site)["site_release_busy"])

    def test_other_work_on_the_live_site_never_takes_the_place_of_a_release(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
        release = self._releases(self.bot)
        self._request(self.bot, "production", settings_source_id=release.id, stands="working")
        self._request(self.bot, "production", stands="failed")
        self.assertEqual(self._box(self.bot)["site_release_request"], release.id)

    def test_a_release_that_cannot_go_on_is_never_shown_as_going_live(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
        release = self._releases(self.bot)
        going = self._box(self.bot)["site_release_line"]
        now = datetime.now(UTC).replace(tzinfo=None)
        self.bot.releases_held = True
        lines = [self._box(self.bot)["site_release_line"]]
        self.bot.releases_held = False
        release.write({"stands": "working", "cancel_asked_at": now})
        lines.append(self._box(self.bot)["site_release_line"])
        release.write({"cancel_asked_at": False, "needs_operator": True, "waiting_for": "Storage operator", "error": "No answer."})
        lines.append(self._box(self.bot)["site_release_line"])
        self.assertEqual(len({going, *lines}), 4)

    def test_home_shows_a_pressed_release_before_it_opens(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
        surface = home.move_surface(self._releases(self.bot))
        self.assertEqual(surface and surface.label, "Deploying")

    def test_a_failed_release_says_why_in_short_and_offers_the_same_version_again(self) -> None:
        raw = "candidate: the heartbeat shows no recent Discord acknowledgement."
        with self._live(self.bot) as newest:
            self._press(self._open(self.bot))
            release = self._releases(self.bot)
            release.record_end(Stands.FAILED, {"error": raw, "release_verdict": "none"})
            unknown = self._box(self.bot)["site_release_line"]
            release.write({"answer": {"outcome": Outcome.CHECK_FAILED, "error": raw}})
            known = self._box(self.bot)["site_release_line"]
            self.assertNotEqual(known, unknown)
            self.assertNotIn(raw, known + unknown)
            self.assertNotIn(home.REASON_UNKNOWN, unknown)
            self.assertTrue(self._top_line(self.bot)["site_update_again"])
            self.bot.releases_held = True
            self.assertTrue(self._open(self.bot)["blocked"])
            self.bot.releases_held = False
            newest.return_value = replace(UPDATE, build="fixture@sha256:" + "d" * 64)
            with patch.object(release_start, "passed_on_testing", return_value=True):
                offered = self._top_line(self.bot)
            self.assertTrue(offered["site_update_seen"])
            self.assertFalse(offered["site_update_again"])

    def _scheduled(self, at: datetime | None = None) -> MoveRequest:
        release = self._releases(self.bot)
        release["release_review_id"] = self._review(product_id=self.bot.id, client_id=self.bot["client_id"].id, decision="accept")
        later = (at or datetime.now(UTC).replace(microsecond=0) + timedelta(hours=3)).replace(tzinfo=None)
        release.release_at = later
        RequestStore.wait_for_release_time(release, datetime.now(UTC).replace(tzinfo=None))
        return release

    def test_the_director_moves_a_waiting_release_from_the_site_page(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
            self.assertFalse(self._box(self.bot)["site_release_time"])
            release = self._scheduled()
            shown = self._box(self.bot)
            self.assertTrue(shown["site_release_time"])
            context = {"release": release.id}
            opened = self._call("launchplane.product", "action_change_time", self.bot.ids[0], context=context)["result"]
            window = self.env[opened["res_model"]].browse(opened["res_id"])
            self.assertEqual(window["pick_at"], release.release_at)
            later = cast(datetime, release.release_at) + timedelta(hours=1)
            window["pick_at"] = later
            self.assertNotIn("error", self._call(opened["res_model"], "action_save", opened["res_id"]))
            self.env.invalidate_all()
            self.assertEqual((release.release_at, release.retry_at), (later, later))
            self.assertNotEqual(self._box(self.bot)["site_release_line"], shown["site_release_line"])

    def test_a_newer_version_is_offered_the_time_of_a_planned_one(self) -> None:
        with self._live(self.bot) as newest:
            self._press(self._open(self.bot))
            planned = self._scheduled()
            self.assertFalse(self._top_line(self.bot)["site_update_seen"], "The planned version itself is offered again.")
            build = "fixture@sha256:" + "d" * 64
            newest.return_value = replace(UPDATE, run=RUN + 1, build=build)
            with (
                patch.object(release_start, "passed_on_testing", return_value=True),
                patch.object(git_host, "published_build", return_value=git_host.VerifiedBuild(build, COMMIT)),
            ):
                dialog = self._open(self.bot)
                self.assertFalse(dialog["blocked"])
                self.assertEqual((dialog["start"], dialog["pick_at"]), ("pick", planned.release_at))
                self.assertIn("replaces", dialog["next_step"])
                self.assertNotIn("error", self._press(dialog))
        newer = records(self.env, MoveRequest).search([("run", "=", str(RUN + 1))]).ensure_one()
        self.assertEqual(newer.release_at, planned.release_at)
        self.assertEqual((planned.stands, planned["replaced_by_id"]), (Stands.REPLACED, newer))
        self.assertEqual(self._box(self.bot)["site_release_request"], newer.id)

    def test_the_page_and_home_say_when_another_backup_is_in_the_way(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
            release = self._scheduled()
        now = datetime.now(UTC).replace(tzinfo=None)
        release.write(
            {"stands": "working", "error": OTHER_BACKUP, "waiting_for": "Launchplane", "waiting_since": now - timedelta(hours=1)}
        )
        release.retry_at = now + timedelta(seconds=30)
        with patch.object(requests, "executor_running", return_value=True):
            self.assertEqual(self._box(self.bot)["site_release_line"], OTHER_BACKUP)
            surface = home.move_surface(release)
            self.assertEqual(surface and (surface.label, surface.reason), ("Waiting", OTHER_BACKUP))
            release.write({"release_pause_observed_at": now, "retry_at": False})
            self.assertNotIn(OTHER_BACKUP, self._box(self.bot)["site_release_line"])

    def test_the_director_cancels_but_never_moves_a_release_the_client_accepted(self) -> None:
        with self._live(self.site):
            review = self._review(decision="accept", decided_by_id=self.people["client"].id)
            release = self._request(self.site, "production", build=BUILD, stands="waiting", release_review_id=review.id)
            release.release_at = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=3)
            RequestStore.wait_for_release_time(release, datetime.now(UTC).replace(tzinfo=None))
            box = self._box(self.site)
            self.assertEqual((box["site_release_cancel"], box["site_release_time"]), (True, False))
            moved = self._call("launchplane.product", "action_change_time", self.site.ids[0], context={"release": release.id})
            self.assertIn("error", moved)

    def test_a_waiting_release_is_cancelled_through_the_existing_cancel_and_offered_again(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
            self.assertFalse(self._box(self.bot)["site_release_cancel"])
            release = self._scheduled()
            self.assertTrue(self._box(self.bot)["site_release_cancel"])

            with patch.object(moves, "forward_operation", side_effect=self._cancel_on_server):
                self.assertNotIn("error", self._cancel(release))
            self.env.invalidate_all()
            self.assertEqual(release.stands, Stands.CANCELLED)
            self.assertFalse(self._box(self.bot)["site_release"])
            self.assertFalse(self._open(self.bot)["blocked"])

    def _cancel(self, release: MoveRequest) -> dict[str, Any]:
        return self._call("launchplane.product", "action_cancel_release", self.bot.ids[0], context={"release": release.id})

    def _cancel_on_server(self, env: api.Environment, operation: str, values: dict[str, Any]) -> http.Response:
        self.assertEqual(operation, "cancel")
        store = RequestStore(self.env.registry, Gate(process_secrets))
        with patch.object(moves, "execution") as execution:
            execution.return_value.__enter__.return_value = (Mock(), store, Mock())
            row = records(env, MoveRequest).browse(values["number"])
            return moves.cancel_on_host(env, row, unless_started=values.get("unless_started") is True)

    def test_a_release_that_started_is_never_cancelled_or_reported_so(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
        changes: tuple[dict[str, Any], ...] = ({"stands": Stands.WORKING}, {"attempt_ids": [fields.Command.create({})]})
        for started in changes:
            with self.subTest(started=started):
                self._check_it_goes_on(started)

    def _check_it_goes_on(self, started: dict[str, Any]) -> None:
        release = self._scheduled()
        release.stands = Stands.WAITING
        self.env.flush_all()

        def start_first(env: api.Environment, operation: str, values: dict[str, Any]) -> http.Response:
            release.write(started)
            self.env.flush_all()
            reply = self._cancel_on_server(env, operation, values)
            self.assertNotEqual(release.stands, Stands.CANCELLED)
            self.assertFalse(release.cancel_asked_at)
            return reply

        with patch.object(moves, "forward_operation", side_effect=start_first):
            refused = self._cancel(release)
        self.assertEqual(refused["error"]["data"]["message"], moves.ALREADY_STARTED)

    def _cancel_testing(self, row: MoveRequest) -> str:
        reply = self._call("launchplane.request", "action_cancel", row.ids[0])
        self.env.invalidate_all()
        return str(reply["result"]["params"]["message"]) if reply["result"] else ""

    def test_testing_work_that_started_after_the_page_opened_goes_on_and_says_so(self) -> None:
        refresh = self._request(self.site, "testing", work=Work.REFRESH, stands="working", build=False)
        with patch.object(moves, "forward_operation", side_effect=self._cancel_on_server):
            self.assertEqual(self._cancel_testing(refresh), moves.ALREADY_STARTED)
            refresh.record_end(Stands.REPLACED)
            self.assertNotIn(self._cancel_testing(refresh), ("", moves.ALREADY_STARTED))
        self.assertFalse(refresh.cancel_asked_at)

    def test_the_testing_cancel_never_reaches_production(self) -> None:
        release = self._request(self.bot, "production", build=BUILD, stands="waiting", saved_release_changes="Next")
        with patch.object(moves, "forward_operation", side_effect=self._cancel_on_server) as forward:
            self.assertIn("error", self._call("launchplane.request", "action_cancel", release.ids[0]))
            forward.assert_not_called()
        self.env.invalidate_all()
        self.assertEqual(release.stands, Stands.WAITING)

    def test_waiting_testing_work_is_cancelled_from_its_page_only_by_someone_who_already_may(self) -> None:
        waiting = {"stands": "waiting", "waiting_for": "Storage operator", "build": False}
        refresh = self._request(self.site, "testing", work=Work.REFRESH, **waiting)
        with patch.object(moves, "forward_operation", side_effect=self._cancel_on_server):
            for role in ("client", "staff"):
                self._sign_in(role)
                self.assertTrue(self._cancel_testing(refresh))
                self.assertEqual(refresh.stands, Stands.WAITING)
            self._sign_in("admin")
            self.assertFalse(self._cancel_testing(refresh))
        self.env.invalidate_all()
        self.assertEqual(refresh.stands, Stands.CANCELLED)
        self.assertEqual(refresh["cancel_asked_by_id"], self.people["admin"])

    def test_an_old_page_never_cancels_a_newer_release(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
        shown = self._releases(self.bot)
        shown.record_end(Stands.CANCELLED)
        newer = self._request(self.bot, "production", build=BUILD, stands="waiting", saved_release_changes="Next")
        newer.write({"waiting_for": "Release window", "retry_at": datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=3)})
        with patch.object(moves, "forward_operation", side_effect=self._cancel_on_server) as forward:
            self.assertIn("error", self._cancel(shown))
            forward.assert_not_called()
        self.assertEqual(newer.stands, Stands.WAITING)

    def test_a_rejected_version_is_not_offered_after_another_one_was_reviewed(self) -> None:
        with self._live(self.site):
            self._review(decision="reject", reason="The prices are wrong.")
            self._review(build=BASELINE)
            self.assertIn("The prices are wrong.", self._refuses_to_start(self.site)["blocked"])

    def test_trying_an_accepted_release_again_asks_nobody(self) -> None:
        with self._live(self.site):
            decided = {"decided_by_id": self.people["client"].id, "decided_at": fields.Datetime.now()}  # pyright: ignore[reportUnknownMemberType]
            review = self._review(decision="accept", **decided)
            accepted = self._request(self.site, "production", build=BUILD, stands="failed", release_verdict="none")
            accepted.write(
                {
                    "release_review_id": review.id,
                    "asked_by_id": self.people["client"].id,
                    "accepted_build": BUILD,
                    "invited_at": review["invited_at"],
                    "accepted_description": self.site["description"],
                    "accepted_testing_settings": "testing",
                }
            )
            self.assertFalse(self._open(self.site)["asks_client"])
            review["production_use"] = "first_live_release"
            self.assertTrue(self._open(self.site)["asks_client"])
            review["production_use"] = "live"
            accepted["release_switch_sent"] = True
            self.assertTrue(self._open(self.site)["asks_client"])

    def test_a_release_that_has_to_wait_says_so_from_the_press_and_can_be_cancelled(self) -> None:
        opens = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=3)
        with self._live(self.bot):
            dialog = self._open(self.bot)
            dialog.write({"start": "pick", "pick_at": opens})
            self._press(dialog)
            release = self._releases(self.bot)
            self.assertTrue(requests.is_unopened_release(release))
            pressed = self._box(self.bot)
            self.assertIn(eastern(opens, show_date=True), pressed["site_release_line"])
            self.assertTrue(pressed["site_release_cancel"])
            surface = home.move_surface(release)
            self.assertEqual(surface and surface.label, "Scheduled")
            release.write({"waiting_for": "Launchplane", "error": "Checking it on fresh data."})
            checking = self._box(self.bot)
            self.assertTrue(checking["site_release_cancel"])
            self.assertNotEqual(checking["site_release_line"], pressed["site_release_line"])
            self._scheduled(opens)
            self.assertEqual(self._box(self.bot)["site_release_line"], pressed["site_release_line"])
            release.write({"release_review_id": False, "waiting_for": False, "retry_at": False, "error": False})
            self.env.flush_all()
            with patch.object(moves, "forward_operation", side_effect=self._cancel_on_server):
                self.assertNotIn("error", self._cancel(release))
        self.env.invalidate_all()
        self.assertEqual(release.stands, Stands.CANCELLED)
        self.assertFalse(self._box(self.bot)["site_release"])

    def test_the_list_says_working_whenever_the_box_says_it_is_going(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
        release = self._releases(self.bot)
        self.assertEqual(self._box(self.bot)["site_release_state"], "Working")
        release.release_review_id = self._review(product_id=self.bot.id, client_id=self.bot["client_id"].id, decision="accept")
        going_back = {"saved_release_changes": False, "rollback_to_id": self._request(self.bot, "production").id}
        release.write(going_back)
        self.assertEqual(self._box(self.bot)["site_release_state"], "Working")
        self.bot.write({"releases_held": True})
        self.assertEqual(self._box(self.bot)["site_release_state"], "Waiting")

    def _went_back(self, product: Product, **values: object) -> MoveRequest:
        earlier = self._request(product, "production", release_verdict="committed")
        left = self._request(product, "production", build=BUILD, release_verdict="committed")
        returned = {"rollback_of_id": left.id, "rollback_to_id": earlier.id, "release_verdict": "committed"}
        ended = {"ended_at": fields.Datetime.now()}  # pyright: ignore[reportUnknownMemberType]
        return self._request(product, "production", **(returned | ended | values))

    def test_the_version_just_left_is_offered_but_never_called_new(self) -> None:
        for product in (self.bot, self.site):
            with self.subTest(product=product.name), self._live(product, serving=self._went_back(product)) as newest:
                offered = self._top_line(product)
                self.assertTrue(offered["site_update_left"])
                self.assertIn(WHAT_CHANGED, offered["site_update"])
                self.assertFalse(self._open(product)["blocked"])
                newer = "fixture@sha256:" + "d" * 64
                newest.return_value = replace(UPDATE, build=newer)
                if product == self.site:
                    self._passed(product, build=newer)
                with patch.object(release_start, "passed_on_testing", return_value=True):
                    offered = self._top_line(product)
                self.assertTrue(offered["site_update_seen"])
                self.assertFalse(offered["site_update_left"])

    def test_a_key_change_after_going_back_does_not_make_the_left_version_new(self) -> None:
        switched = {"outcome": Outcome.SWITCHED, "build": BASELINE, "data_set": "production"}
        returned = self._went_back(self.bot, answer=switched)
        changed = self._request(self.bot, "production", settings_source_id=returned.id, release_verdict="committed", answer=switched)
        with self._live(self.bot, serving=changed):
            self.assertTrue(self._top_line(self.bot)["site_update_left"])

    def test_a_go_back_that_did_not_finish_changes_nothing_about_the_offer(self) -> None:
        for stands, verdict in ((Stands.FAILED, "committed"), (Stands.FAILED, "none"), (Stands.CANCELLED, "abandoned")):
            with self.subTest(stands=stands, verdict=verdict):
                returned = self._went_back(self.bot, stands=stands, release_verdict=verdict)
                self.assertFalse(release_start.build_left(returned))
