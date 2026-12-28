from contextlib import nullcontext
from dataclasses import replace
from typing import Any, cast
from unittest import TestCase
from unittest.mock import Mock, patch

from odoo.exceptions import AccessError
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]

from launchplane.git_host import Commit, MergeHost, MergeReadiness, NoMergeKey, OpenChange
from launchplane.secret_boundary import JsonValue

from .. import merges, site_changes
from ..operations import Reply
from ..preview_idle import PreviewReading, preview_link
from ..reports import PRELAUNCH
from ..requests import LaneRegistration, records
from .test_merges import BASE, BUILD, CHANGE, HEAD, LANDED, PRODUCT, TREE, MergeFixture

OPENED = OpenChange(CHANGE.number, "Internal fix", "## Client test notes\n\nOrder totals include shipping.", HEAD)


class TestSiteChanges(MergeFixture):
    def setUp(self) -> None:
        super().setUp()
        self.host.open_changes.return_value = [OPENED]
        self.reader = Mock(spec=MergeHost)
        self.reader.open_changes.return_value = [OPENED]
        self.reader.change.return_value = CHANGE
        for target, value in (
            ("merge_host", Mock(return_value=nullcontext(self.host))),
            ("review_host", Mock(return_value=nullcontext(self.reader))),
            ("call_operation", self._list_in_worker),
        ):
            TestCase.enterContext(self, patch.object(site_changes, target, value))
        self.site: Any = self.product.with_user(self.admin)

    def _list_in_worker(self, _env: object, _operation: str, arguments: dict[str, JsonValue], **_options: float) -> Reply:
        return site_changes.read_open_changes(self.env(user=self.admin.ids[0], su=False), arguments)

    def _row(self) -> Any:  # noqa: ANN401 its computed fields have no static type
        self.request.session.uid = self.admin.ids[0]
        self.assertEqual(self.site.read_changes(), "")
        self.site.invalidate_recordset()
        row = self.site["site_changes"]
        row.invalidate_recordset()
        self.assertEqual(len(row), 1)
        return row

    def _shown(self) -> tuple[str, str, bool, bool]:
        row = self._row()
        return row.status, row.who, row.can_ask or row.can_ask_again, row.can_merge

    def test_a_change_says_who_acts_next_from_asking_until_the_client_agrees(self) -> None:
        client = self._assign_client()
        name = self.product["client_id"].display_name
        row = self._row()
        self.assertEqual((row.title, row.status), ("Order totals include shipping.", "Not asked yet."))
        self.assertEqual((row.who, row.can_ask, row.can_ask_again, row.can_merge), ("You", True, False, False))
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.assertIsNone(row.action_ask())
            review = self.receipts.search([("change", "=", CHANGE.number)], order="id desc", limit=1)
            self.assertEqual(self._shown(), (f"Waiting for {name}.", name, True, False))
            self._decide(client, review, approve=False)
            self.assertEqual(self._shown(), (f"{name} said it isn't right.", "An agent", False, False))
            self.host.open_changes.return_value = [replace(OPENED, head=LANDED)]
            self.assertEqual(self._shown(), ("Changed since you asked.", "You", True, False))
            self.host.open_changes.return_value = [OPENED]
            self.assertIsNone(self._row().action_ask())
            self.assertEqual(self._shown()[0], f"{name} said it isn't right.")
            self._decide(client, self._open_review())
            self.host.open_changes.return_value = [replace(OPENED, head=LANDED)]
            self.assertEqual(self._shown(), (f"{name} said an earlier version looks right.", "You", True, True))
            self.host.open_changes.return_value = [OPENED]
        self.assertEqual(self._shown(), (f"{name} said it looks right.", "You", False, True))
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.BEHIND)
        waits = f"{name} said it looks right. The change is behind the default branch."
        self.assertEqual(self._shown(), (waits, "An agent", False, False))

    def test_a_refused_ask_keeps_its_wake_up_and_shows_the_same_reason_as_the_check(self) -> None:
        self._assign_client()
        self.host.change.return_value = replace(CHANGE, readiness=MergeReadiness.REQUIREMENTS)
        self.host.checks_passed.return_value = False
        row = self._row()
        self.assertEqual((row.status, row.who, row.can_ask), (merges.CHECKS_WAIT, "CI or an agent", False))
        action = row.action_ask()
        self.assertEqual((action or {})["target"], "new")
        self.assertIn(merges.CHECKS_WAIT, str(row.blocked))
        self.assertFalse(self.receipts.search_count([("change", "=", CHANGE.number)]))

    def test_an_internal_merge_needs_its_reason_and_lands_only_the_change_the_window_showed(self) -> None:
        self.product.production_use = PRELAUNCH
        self.host.open_changes.return_value = [replace(OPENED, body="## Client test notes\n\nNothing for the Client to test.")]
        row = self._row()
        self.assertEqual(row.title, OPENED.title)
        self.assertEqual((row.status, row.can_ask, row.can_merge), ("Ready to merge.", False, True))
        row.action_merge()
        self.assertEqual((row.blocked, row.asks_reason, row.ready_head), (False, True, HEAD))
        window = row.with_context(head=row.ready_head)
        window.action_confirm_merge()
        self.assertIn("Give the reason", str(row.blocked))
        self.host.change.return_value = replace(CHANGE, head=LANDED)
        row.action_merge()
        row.reason = "Only agents use this page."
        window.action_confirm_merge()
        self.assertIn("Changed head", str(row.blocked))
        self.host.submit_merge.assert_not_called()
        self.host.change.return_value = CHANGE
        row.action_merge()
        self.assertFalse(row.reason)
        row.reason = "Only agents use this page."
        self.host.change.side_effect = [CHANGE, replace(CHANGE, merged=True, candidate=LANDED)]
        self.host.landed.return_value = Commit(LANDED, TREE, (BASE, HEAD))
        self.assertEqual(window.action_confirm_merge()["tag"], "display_notification")
        self.assertEqual(self.receipts.search([("landed", "=", LANDED)]).reason, "Only agents use this page.")
        self.site.invalidate_recordset()
        self.assertFalse(self.site["site_changes"])

    def test_one_press_asks_once_the_preview_serves_but_never_for_a_newer_version(self) -> None:
        self._assign_client()
        name = self.product["client_id"].display_name
        row = self._row()
        starting = merges.waiting("Waiting for the preview to serve the tested change.", "Preview worker")
        with patch.object(site_changes, "prepare_client_review", return_value=starting) as prepare:
            self.assertIsNone(row.action_ask())
            status, who, can_ask, _ = self._shown()
            self.assertEqual((who, can_ask), ("Launchplane", False))
            self.assertIn(f"then {name} is asked.", status)
            self.host.open_changes.return_value = [replace(OPENED, head=LANDED)]
            prepare.reset_mock()
            self.assertEqual(self._shown(), ("Not asked yet.", "You", True, False))
            prepare.assert_not_called()
            self.host.open_changes.return_value = [OPENED]
            self._row().action_ask()
        self.host.change.return_value = replace(CHANGE, head=LANDED)
        self.assertEqual(self._shown()[0], "Changed head. Ask again about the current change.")
        self.assertFalse(self.receipts.search_count([("change", "=", CHANGE.number)]))
        self.host.change.return_value = CHANGE
        with patch.object(site_changes, "prepare_client_review", return_value=starting):
            row.action_ask()
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.assertEqual(self._shown(), (f"Waiting for {name}.", name, True, False))

    def test_a_preview_without_a_server_says_so_and_asks_after_one_is_picked(self) -> None:
        self._assign_client()
        row = self._row()
        self.assertEqual((row.action_ask() or {})["target"], "new")
        self.assertEqual((row.blocked, row.needs_server), ("This change's preview has no server.", True))
        row.host_id = self.env["launchplane.host"].new({"name": "spare"})
        with patch.object(type(self.product), "assign_lane_host") as assign:
            row.action_assign_server()
        assign.assert_called_once_with(f"preview-{CHANGE.number}", row["host_id"].name)
        with patch.object(merges, "read_preview", return_value=PreviewReading(BUILD)):
            self.assertTrue(self._shown()[0].startswith("Waiting for"))

    def test_a_site_without_the_merge_app_still_lists_its_changes(self) -> None:
        self._assign_client()
        with patch.object(site_changes, "merge_host", side_effect=NoMergeKey):
            self.assertEqual(self._shown(), ("Not asked yet.", "You", True, False))
            self.reader.change.return_value = replace(CHANGE, readiness=MergeReadiness.BEHIND)
            self.assertIn("can't read this change's checks", self._shown()[0])
        self.reader.checks_passed.assert_not_called()

    def test_a_change_launchplane_may_not_touch_shows_why_and_no_buttons(self) -> None:
        self.product.public_address = "https://shop.example.com"
        self.assertEqual(self._shown(), ("Direct merges need a preview-only product.", "You", False, False))

    def test_a_closed_change_leaves_the_list_and_a_failed_read_says_so(self) -> None:
        self._row()
        self.host.open_changes.side_effect = merges.GitHostError("GitHub did not answer.")
        self.assertEqual(self.site.read_changes(), "GitHub did not answer.")
        self.host.open_changes.side_effect = None
        self.host.open_changes.return_value = []
        self.assertEqual(self.site.read_changes(), "")
        self.site.invalidate_recordset()
        self.assertFalse(self.site["site_changes"])

    def test_only_a_registered_preview_gets_a_link(self) -> None:
        self.assertFalse(self._row().preview)
        records(self.env(su=True), LaneRegistration).create([{"product_id": self.product.id, "name": f"preview-{CHANGE.number}"}])
        self.assertEqual(self._row().preview, preview_link(PRODUCT, CHANGE.number))

    def test_one_administrators_window_never_reaches_another_and_a_client_reads_nothing(self) -> None:
        row = self._row()
        other: Any = new_test_user(self.env, login="second-admin", groups="base.group_system")  # pyright: ignore[reportUnknownVariableType]
        with cast(TestCase, self).assertRaises(AccessError):
            row.with_user(other).read(["title"])
        client = self._assign_client()
        self.request.session.uid = client
        with cast(TestCase, self).assertRaises(AccessError):
            self.site.with_user(client).read_changes()
        with cast(TestCase, self).assertRaises(AccessError):
            self.site.with_user(client).read(["site_changes"])
