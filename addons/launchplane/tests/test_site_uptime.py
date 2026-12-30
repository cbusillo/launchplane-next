import re
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest import TestCase
from unittest.mock import MagicMock, patch

from lxml import etree
from odoo import fields, models
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase

from launchplane.down_alert import Outcome

from .. import home, site_uptime
from ..reports import LIVE, PRELAUNCH
from ..requests import LaneRegistration, records

UP, DOWN, UNCHECKED = "up", "down", "unchecked"


class TestSiteUptime(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.admin = self.env.ref("base.user_admin")
        self.client = self._person("launchplane.group_client")
        self.site: Any = self.env["launchplane.product"].create(
            [
                {
                    "name": "example",
                    "client_id": self.client["partner_id"].id,
                    "responsible_id": self.admin.id,
                    "public_address": "https://site.example.com",
                }
            ]
        )
        host = self.env["launchplane.host"].search([], limit=1)
        records(self.env, LaneRegistration).create([{"product_id": self.site.id, "name": "production", "host_id": host.id}])
        self.start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=3)

    def _person(self, group: str) -> models.BaseModel:
        values = {"name": group, "login": group, "group_ids": [fields.Command.set(self.env.ref(group).ids)]}
        return self.env["res.users"].create(values)

    def _check(self, seconds: int, outcome: Outcome, reason: str = "") -> None:
        result = home.ManagedCheck(outcome, reason, self.start + timedelta(seconds=seconds))
        home.save_public_checks(self.env, home.production_targets(self.env), {self.site.id: result}, result.at)

    def _shown(self) -> list[tuple[str, str]]:
        return [(row.state, row.reason or "") for row in reversed(self.site.with_user(self.admin).site_uptime)]

    def test_a_pause_a_release_and_a_lost_server_in_a_row_are_three_rows(self) -> None:
        steps = [
            (Outcome.HEALTHY, ""),
            (Outcome.STUCK, home.PAUSED_CHECK),
            (Outcome.STUCK, home.PAUSED_CHECK),
            (Outcome.STUCK, home.WORK_UNDER_WAY),
            (Outcome.STUCK, home.HOST_UNREAD),
            (Outcome.STUCK, home.HOST_UNREAD),
            (Outcome.DOWN, "Site returned HTTP 502"),
            (Outcome.DOWN, "Site returned HTTP 503"),
            (Outcome.HEALTHY, ""),
        ]
        for number, step in enumerate(steps):
            self._check(number * home.PUBLIC_CHECK_INTERVAL, *step)
        self.assertEqual(
            self._shown(),
            [
                (UP, ""),
                (UNCHECKED, home.PAUSED_CHECK),
                (UNCHECKED, home.WORK_UNDER_WAY),
                (UNCHECKED, home.HOST_UNREAD),
                (DOWN, "Site returned HTTP 502"),
                (UP, ""),
            ],
        )

    def test_a_site_whose_scheduled_jobs_are_off_still_counts_as_up(self) -> None:
        self._check(0, Outcome.STUCK, home.JOBS_OFF)
        self.assertEqual(self._shown(), [(UP, home.JOBS_OFF)])

    def _checks(self, start: int, minutes: int, outcome: Outcome, reason: str = "") -> None:
        for seconds in range(start * 60, (start + minutes) * 60, home.PUBLIC_CHECK_INTERVAL):
            self._check(seconds, outcome, reason)

    def _lasted(self) -> list[tuple[str, str]]:
        return [(row.state, row.lasted) for row in reversed(self.site.with_user(self.admin).site_uptime)]

    def test_each_row_lasts_until_the_next_change(self) -> None:
        self._checks(0, 75, Outcome.HEALTHY)
        self._checks(75, 4, Outcome.DOWN, "No answer")
        self._checks(79, 3, Outcome.HEALTHY)
        self._check(82 * 60, Outcome.HEALTHY)
        self.assertEqual(self._lasted(), [(UP, "1 hr 15 min"), (DOWN, "4 min"), (UP, "3 min")])

    def test_time_nobody_checked_is_never_part_of_how_long_something_lasted(self) -> None:
        address = self.site.public_address
        for outcome, reason, state in (
            (Outcome.HEALTHY, "", UP),
            (Outcome.DOWN, "No answer", DOWN),
            (Outcome.STUCK, home.JOBS_OFF, UP),
            (Outcome.STUCK, home.HOST_UNREAD, UNCHECKED),
        ):
            for moved in (False, True):
                with self.subTest(state=state, reason=reason, moved=moved):
                    self.site.public_address = address
                    self.env["launchplane.public.check"].search([("product_id", "=", self.site.id)]).unlink()
                    self._checks(0, 3, outcome, reason)
                    if moved:
                        self.site.public_address = "https://moved.example.com"
                    self._checks(120, 2, outcome, reason)
                    self.assertEqual(self._lasted(), [(state, "2 min"), (state, "1 min")])

    def _week(self, seconds: int) -> tuple[str, dict[str, str]]:
        now = self.start + timedelta(seconds=seconds)
        with patch.object(site_uptime, "datetime", MagicMock(now=MagicMock(return_value=now))):
            shown = self.site.with_user(self.admin).home_dashboard()
        return shown["week"], next(row.get("week", {}) for row in shown["rows"] if row["id"] == self.site.id)

    def test_the_week_drops_for_an_outage_and_not_for_an_ordinary_update(self) -> None:
        self.site.production_use = LIVE
        day, up, down = 86400, Outcome.HEALTHY, Outcome.DOWN
        for minutes, lasts, dropped, share in ((2, True, 0, "99.93%"), (10, True, 1, "99.65%"), (2, False, 1, "99.93%")):
            with (
                self.subTest(minutes=minutes, over=lasts),
                patch.object(home, "CHECK_FRESHNESS", timedelta(days=2)),
                patch.object(site_uptime, "CHECK_FRESHNESS", timedelta(days=2)),
            ):
                self.env["launchplane.public.check"].search([("product_id", "=", self.site.id)]).unlink()
                began = day if lasts else 2 * day - minutes * 60
                self._check(0, up)
                self._check(began, down, "No answer")
                self._check(began + minutes * 60, up if lasts else down, "" if lasts else "No answer")
                if lasts:
                    self._check(2 * day, up)
                every, week = self._week(2 * day)
                self.assertEqual(every, share)
                self.assertIn(every, week["label"])
                heights = [float(height) for height in re.findall(r",([\d.]+)", week["line"])]
                self.assertEqual((len(heights), sum(height > min(heights) for height in heights)), (4, dropped))
                self.assertEqual(week["line"].count("M"), 1)

    def test_time_nobody_checked_is_left_out_of_the_week_and_a_site_that_is_not_live_has_none(self) -> None:
        self.site.production_use = LIVE
        self._check(0, Outcome.HEALTHY)
        self._check(home.PUBLIC_CHECK_INTERVAL, Outcome.HEALTHY)
        self._check(86400, Outcome.STUCK, home.HOST_UNREAD)
        self._check(86400 + home.PUBLIC_CHECK_INTERVAL, Outcome.HEALTHY)
        self._check(86400 + 2 * home.PUBLIC_CHECK_INTERVAL, Outcome.HEALTHY)
        every, week = self._week(2 * 86400)
        self.assertEqual((every, week["line"].count("M")), ("100%", 2), "Unchecked days must leave a break in the line.")
        self.site.production_use = PRELAUNCH
        self.assertEqual(self._week(2 * 86400), ("", {}))

    def test_an_administrator_reads_the_history_and_nobody_changes_it(self) -> None:
        self._check(0, Outcome.HEALTHY)
        checks = self.env["launchplane.public.check"]
        row = checks.search([("product_id", "=", self.site.id), ("latest", "=", False)])
        mine: Any = row.with_user(self.admin)
        self.assertEqual(mine.state, UP)
        self.assertEqual(
            {name: mine.has_access(name) for name in ("create", "write", "unlink")},
            dict.fromkeys(("create", "write", "unlink"), False),
        )
        for group in (
            "launchplane.group_client",
            "launchplane.group_staff",
            "launchplane.group_agent",
            "launchplane.group_watch_viewer",
        ):
            person = self.client if group == "launchplane.group_client" else self._person(group)
            with self.subTest(group=group):
                self.assertFalse(checks.with_user(person).has_access("read"))
                with cast(TestCase, self).assertRaises(AccessError):
                    row.with_user(person).read(["state"])

    def test_only_an_administrator_gets_the_tab(self) -> None:
        form = self.env.ref("launchplane.product_form").id
        for person, shown in ((self.admin, True), (self.client, False)):
            sent = cast(Any, self.env["launchplane.product"].with_user(person)).get_views([(form, "form")])
            tabs = etree.fromstring(sent["views"]["form"]["arch"]).xpath("//page[@name='uptime']")
            self.assertEqual(bool(tabs), shown)
