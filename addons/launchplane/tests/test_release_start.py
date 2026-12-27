from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo import fields, models
from odoo.tests import HttpCase, new_test_user  # pyright: ignore[reportUnknownVariableType]

import launchplane.git_host as git_host
from launchplane.backup import BackupFacts, Snapshot
from launchplane.git_host import GitHostError, MergedChange, NotABuild, Update
from launchplane.judge import Work
from launchplane.record import Gate, Stands

from .. import boundary, moves, release_start, requests, sites, store
from ..backups import Backup, receipt
from ..boundary import process_secrets
from ..home import Observed
from ..inventory import InventoryUnavailable
from ..recovery import version
from ..reports import Product
from ..requests import MoveRequest, records
from ..reviews import RELEASE_REJECTED
from ..store import EVENT_ACTOR, RequestStore
from .test_release_reviews import BASELINE, BUILD, ODOO_DESCRIPTION, transaction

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
        self, product: Product, update: Update | None = UPDATE, *, tested: str = BUILD, unfit: str = "", checked: bool = True
    ) -> Generator[Mock]:
        switched = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=2)
        live = self._request(product, "production", release_verdict="committed", ended_at=switched)
        self._request(product, "testing", run="77")
        if checked and product == self.site:
            self._passed(product, build=tested)
        testing = self._request(product, "testing", build=tested, release_verdict="committed", ended_at=switched)
        checks = {
            (product.ids[0], row.lane): SimpleNamespace(
                serving=True,
                lane=SimpleNamespace(unfit=[unfit] if unfit else []),
                active=SimpleNamespace(
                    product=product.name,
                    lane=row.lane,
                    is_update=False,
                    generation=row.generation,
                    build=row.build,
                    other_image=None,
                    data_set=row.lane,
                    settings_revision="live",
                ),
            )
            for row in (live, testing)
        }
        observed = Observed(checks=cast(Any, checks))
        with (
            patch.object(release_start, "lane_host", return_value=Mock()),
            patch.object(release_start, "read_from_host"),
            patch.object(release_start, "observe", return_value=observed),
            patch.object(release_start, "newest_update", return_value=update) as newest,
            patch.object(moves, "lane_host", return_value=Mock(id=None, is_default=True)),
            patch.object(moves, "read_admission_gate", return_value=Gate(process_secrets)),
            patch.object(git_host, "published_build", return_value=BUILD),
        ):
            yield newest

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
                self.assertEqual(
                    {(action["res_model"], action["res_id"]) for action in pressed}, {("launchplane.request", release.id)}
                )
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

    def test_a_version_published_again_after_the_window_opened_is_not_released(self) -> None:
        with self._live(self.bot):
            dialog = self._open(self.bot)
            with patch.object(git_host, "published_build", return_value="fixture@sha256:" + "d" * 64):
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
            "args": [product.ids, ["site_update", "site_update_seen", "site_update_request", "site_update_check"]],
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
            self.assertEqual(self._top_line(self.bot)["site_update_request"], self._releases(self.bot).id)
            opened = self._call("launchplane.product", "action_update_progress", self.bot.ids[0])["result"]
            self.assertEqual(opened["res_id"], self._releases(self.bot).id)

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
            self.assertIn(WRITTEN_FOR_A_RELEASE, back["site_note"])
            self.assertNotIn(WRITTEN_FOR_A_RELEASE, rekeyed["site_note"])
            refreshed = self._request(self.bot, "testing", work=Work.REFRESH, build=False)
            self.assertTrue(refreshed["site_title"])

    def test_the_dialog_names_a_client_who_decides_and_nobody_under_standing_acceptance(self) -> None:
        client = self.people["client"]["partner_id"].display_name
        with self._live(self.site):
            self.assertIn(client, self._open(self.site)["next_step"])
            self.site.sudo().production_use = "prelaunch"
            self.assertNotIn(client, self._open(self.site)["next_step"])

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
            review["decision"] = "reject"
            self.assertEqual(self._refuses_to_start(self.site)["blocked"], RELEASE_REJECTED)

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
        review["decision"] = "reject"
        testing.invalidate_recordset()
        self.assertIn(RELEASE_REJECTED, testing["work_progress"])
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
