from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo import fields, models
from odoo.tests import HttpCase, new_test_user  # pyright: ignore[reportUnknownVariableType]

import launchplane.git_host as git_host
from launchplane.git_host import MergedChange, NotABuild, Update
from launchplane.judge import Work
from launchplane.record import Gate, Stands

from .. import boundary, moves, release_start
from ..boundary import process_secrets
from ..home import Observed
from ..inventory import InventoryUnavailable
from ..reports import Product
from ..requests import MoveRequest, records
from ..reviews import RELEASE_REJECTED
from ..store import RequestStore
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
    datetime.now(UTC),
    changes=(
        MergedChange("Fix #12", "## Client test notes\nOrder totals include shipping.\nTry one."),
        MergedChange("Faster search", ""),
    ),
)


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
    def _live(self, product: Product, update: Update | None = UPDATE) -> Generator[Mock]:
        live = self._request(product, "production", release_verdict="committed", ended_at=fields.Datetime.now())  # pyright: ignore[reportUnknownMemberType]
        self._request(product, "testing", run="77")
        active = SimpleNamespace(
            product=product.name, lane="production", is_update=False, generation=live.generation, build=live.build
        )
        observed = Observed(checks=cast(Any, {(product.ids[0], "production"): SimpleNamespace(active=active)}))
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

    def _call(self, model: str, method: str, number: int, *args: object) -> dict[str, Any]:
        params: dict[str, Any] = {"model": model, "method": method, "args": [[number], *args], "kwargs": {}}
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": "call", "id": 1, "params": params}
        return self.url_open(f"/web/dataset/call_kw/{model}/{method}", json=payload).json()  # pyright: ignore[reportUnknownMemberType]

    def _open(self, product: Product) -> models.BaseModel:
        action = self._call("launchplane.product", "action_release_update", product.ids[0])
        self.assertIn("result", action, action)
        self.env.invalidate_all()
        return self.env[action["result"]["res_model"]].browse(action["result"]["res_id"])

    def _press(self, dialog: models.BaseModel) -> dict[str, Any]:
        return self._call("launchplane.release.start", "action_start", dialog.ids[0])

    def _releases(self, product: Product) -> MoveRequest:
        self.env.invalidate_all()
        return records(self.env, MoveRequest).search([("product_id", "=", product.id), ("run", "=", str(RUN))])

    def test_every_press_on_one_offer_lands_on_the_same_release(self) -> None:
        for product in (self.bot, self.site):
            with self.subTest(product=product.name), self._live(product) as newest:
                dialog, other_tab = self._open(product), self._open(product)
                newest.assert_called_with(RequestStore.description(product).publishing_source, 77)
                self.assertTrue(dialog["live"] and dialog["newest"] and dialog["next_step"])
                self.assertFalse(dialog["blocked"])
                pressed = [self._press(each)["result"] for each in (dialog, dialog, other_tab)]
                release = self._releases(product).ensure_one()
                self.assertEqual(
                    {(action["res_model"], action["res_id"]) for action in pressed}, {("launchplane.request", release.id)}
                )
                self.assertEqual((release.lane, release.work, release.build), ("testing", Work.MOVE, BUILD))
                self.assertEqual(release.saved_release_changes, dialog["changes"])
                self.assertEqual(release["asked_by_id"], self.people["admin"])
                self.assertEqual(release["release_client_id"], product["client_id"])
                again = self._open(product)
                self.assertTrue(again["blocked"])
                self.assertEqual(again["request_id"], release)
                self.assertIn("error", self._press(again))

    def test_a_failed_release_can_be_started_again(self) -> None:
        with self._live(self.bot):
            self._press(self._open(self.bot))
            self._releases(self.bot).record_end(Stands.FAILED)
            self._press(self._open(self.bot))
        self.assertEqual(len(self._releases(self.bot)), 2)

    def test_an_edited_summary_is_what_the_release_says(self) -> None:
        with self._live(self.site):
            dialog = self._open(self.site)
            self.assertEqual(dialog["changes"].splitlines(), ["Order totals include shipping.", "Faster search"])
            self._call("launchplane.release.start", "write", dialog.ids[0], {"changes": "Shipping totals"})
            self._press(dialog)
        self.assertEqual(self._releases(self.site).saved_release_changes, "Shipping totals")

    def test_the_dialog_names_a_client_who_decides_and_nobody_under_standing_acceptance(self) -> None:
        client = self.people["client"]["partner_id"].display_name
        with self._live(self.site):
            self.assertIn(client, self._open(self.site)["next_step"])
            self.site.sudo().production_use = "prelaunch"
            self.assertNotIn(client, self._open(self.site)["next_step"])

    def test_no_offer_while_nothing_can_start(self) -> None:
        with self._live(self.bot) as newest:
            for update in (None, Update(RUN, BUILD, UPDATE.ready_at, newer=False), Update(RUN, BASELINE, UPDATE.ready_at)):
                newest.return_value = update
                with self.subTest(update=update):
                    self._refuses_to_start(self.bot)
            newest.return_value = UPDATE
            self.bot.releases_held = True
            self._refuses_to_start(self.bot)
            self.bot.releases_held = False
            with patch.object(release_start, "read_from_host", side_effect=InventoryUnavailable("The host did not answer.")):
                self.assertEqual(self._refuses_to_start(self.bot)["blocked"], "The host did not answer.")
            working = self._request(self.bot, "production", stands="working")
            self.assertEqual(self._refuses_to_start(self.bot)["request_id"], working)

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
            "testing_id": self._request(self.site, "testing", build=BUILD).id,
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
            self.assertEqual(self._refuses_to_start(self.site)["request_id"], asked)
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
            self._request(self.site, "production", release_verdict="committed", ended_at=fields.Datetime.now())  # pyright: ignore[reportUnknownMemberType]
            self.assertFalse(self._open(self.site)["blocked"])

    def test_a_parked_automatic_testing_move_gives_way_to_a_person(self) -> None:
        with self._live(self.site):
            parked = self._request(self.site, "testing", stands="waiting", agent_move=True)
            self.assertFalse(self._open(self.site)["blocked"])
            parked.saved_release_changes = "A seat asked for this one"
            self.assertEqual(self._open(self.site)["request_id"], parked)

    def test_the_first_live_release_can_send_the_build_prelaunch_already_serves(self) -> None:
        with self._live(self.site, Update(RUN, BASELINE, UPDATE.ready_at, newer=False)):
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
