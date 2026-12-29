from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest import TestCase

from lxml import etree
from odoo import fields, models
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase

from launchplane.down_alert import Outcome

from .. import home
from ..requests import LaneRegistration, records
from ..site_uptime import how_long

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

    def test_each_row_lasts_until_the_next_change_but_not_through_time_nobody_checked(self) -> None:
        interval = home.PUBLIC_CHECK_INTERVAL
        for seconds in range(0, 5 * 60, interval):
            self._check(seconds, Outcome.HEALTHY)
        self._check(5 * 60, Outcome.DOWN, "No answer")
        self._check(5 * 60 + interval, Outcome.HEALTHY)
        after_two_hours = 2 * 60 * 60
        self._check(after_two_hours, Outcome.HEALTHY)
        self._check(after_two_hours + interval, Outcome.HEALTHY)
        self.assertEqual(
            [(row.state, row.lasted) for row in self.site.with_user(self.admin).site_uptime],
            [(UP, "Under a minute"), (UP, "Under a minute"), (DOWN, "Under a minute"), (UP, "5 min")],
        )

    def test_long_times_read_in_two_units(self) -> None:
        for span, text in (
            (timedelta(minutes=75), "1 hr 15 min"),
            (timedelta(days=1, hours=3, minutes=9), "1 day 3 hr"),
            (timedelta(days=12), "12 days"),
        ):
            self.assertEqual(how_long(span), text)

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
