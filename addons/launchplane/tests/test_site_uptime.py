import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import TestCase
from unittest.mock import MagicMock, patch

from lxml import etree
from odoo import fields, models
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase

import launchplane.host_backup as host_backup
import launchplane.outside_watch as outside_watch
from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.down_alert import Outcome

from .. import home, site_uptime
from ..recovery import eastern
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
        up, unread = (Outcome.HEALTHY, ""), (Outcome.STUCK, home.HOST_UNREAD)
        for minutes, after, drops in ((2, up, False), (10, up, True), (2, unread, False), (2, None, True)):
            with self.subTest(minutes=minutes, after=after):
                self.env["launchplane.public.check"].search([("product_id", "=", self.site.id)]).unlink()
                self._checks(0, 10, Outcome.HEALTHY)
                self._checks(10, minutes, Outcome.DOWN, "No answer")
                if after:
                    self._checks(10 + minutes, 5, *after)
                every, week = self._week((10 + minutes + (5 if after else 0)) * 60)
                self.assertNotIn(every, ("", "100%"), "The percentage counts every time down.")
                self.assertIn(every, week["label"])
                self.assertEqual(max(map(float, re.findall(r",([\d.]+)", week["line"]))) > 13, drops)

    def test_time_nobody_checked_is_left_out_of_the_week_and_a_site_that_is_not_live_has_none(self) -> None:
        self.site.production_use = LIVE
        self._check(0, Outcome.HEALTHY)
        self._check(home.PUBLIC_CHECK_INTERVAL, Outcome.HEALTHY)
        self._check(86400, Outcome.STUCK, home.HOST_UNREAD)
        self._check(86400 + home.PUBLIC_CHECK_INTERVAL, Outcome.HEALTHY)
        self._check(86400 + 2 * home.PUBLIC_CHECK_INTERVAL, Outcome.HEALTHY)
        every, week = self._week(2 * 86400)
        self.assertEqual((every, week["line"].count("M")), ("100%", 2), "Unchecked days must leave a break in the line.")
        steps = [point.split("h0")[0] for point in re.split(r"[ML]", week["line"]) if point]
        self.assertEqual(week["breaks"].count("L") + week["line"].count("L"), site_uptime.HALF_DAYS - 1)
        self.assertTrue(week["breaks"].startswith("M0.0,13.0L"), "The days before the first check must not just be missing.")
        self.assertIn(f"L{steps[0]}", week["breaks"], "The dotted line must reach the first check.")
        self.site.production_use = PRELAUNCH
        self.assertEqual(self._week(2 * 86400), ("", {}))

    def test_a_site_says_since_when_it_is_watched_only_during_its_first_week(self) -> None:
        self.site.production_use = LIVE
        never = self._week(0)[1]
        self.assertEqual((never["line"], never["breaks"].count("L")), ("", site_uptime.HALF_DAYS - 1), "All of it is dotted.")
        self.assertEqual(never["label"], "Not checked in the last 7 days")
        self._checks(0, 10, Outcome.STUCK, home.HOST_UNREAD)
        self._checks(10, 10, Outcome.HEALTHY)
        started = eastern(self.start, show_date=True).partition(" at ")[0]
        for days, said in ((1, f". Watched since {started}"), (7, "")):
            self._check(days * 86400, Outcome.HEALTHY)
            self._check(days * 86400 + 30, Outcome.HEALTHY)
            self.assertEqual(self._week(days * 86400 + 30)[1]["label"], f"100% up in the last 7 days{said}")

    def test_launchplanes_own_week_comes_from_outside_and_a_missing_or_broken_history_is_no_line(self) -> None:
        self.env["launchplane.product"].search([("name", "=", CONTROL_PRODUCT)]).write({"name": "another"})
        # What was recorded before it had this name is no look from outside.
        self._checks(0, 10, Outcome.HEALTHY)
        self.site.write({"name": CONTROL_PRODUCT, "production_use": LIVE})
        began = int(self.start.timestamp())
        seen = [[began, "up"], [began + 86400, "updating"], [began + 90000, "up"], [began + 129600, "down"], [began + 130200, "up"]]
        watched = f"Watched since {eastern(self.start, show_date=True).partition(' at ')[0]}"
        with TemporaryDirectory() as folder, patch.object(host_backup, "STATUS_DIRECTORY", Path(folder)):
            file = Path(folder) / outside_watch.HISTORY
            for age, late in ((179, False), (181, True)):
                file.write_text(json.dumps({"looked": began + 172800 - age, "seen": seen}))
                every, week = self._week(172800)
                self.assertEqual((week["unsure"], "Last checked" in week["label"]), (late, late))
                self.assertIn(f"{every} up in the last 7 days. {watched}", week["label"])
                self.assertRegex(every, r"^99\.\d+%$", "Ten minutes down count, and the hour of an update doesn't.")
                self.assertGreater(max(map(float, re.findall(r",([\d.]+)", week["line"]))), 13)
            file.write_text(json.dumps({"looked": began + 172800, "seen": [*seen, [began + 172700, "down"]]}))
            self.assertTrue(self._week(172800)[1]["unsure"], "It must not be green when the last word from outside is down.")
            ahead, behind = {"looked": began + 999999, "seen": seen}, {"looked": began, "seen": seen}
            early, in_milliseconds = {"looked": began, "seen": [[-(10**15), "up"]]}, {"looked": began * 1000, "seen": seen}
            odd = [json.dumps(each) for each in (ahead, behind, early, in_milliseconds)]
            for content in ("", "[]", "{}", *odd, " " * (outside_watch.LARGEST + 1), None):
                file.write_text(content) if content is not None else file.unlink()
                self.assertEqual(self._week(172800)[1]["line"], "")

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
