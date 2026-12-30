from datetime import UTC, datetime, timedelta
from typing import cast
from unittest import TestCase
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase

from launchplane.judge import Work

from .. import release_time
from ..release_time import ReleaseTime, business_hours, next_night, suggested_time


class TestReleaseTime(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        shift = {"hour_from": 9, "hour_to": 17}
        self.calendar = self.env["resource.calendar"].create(
            {"name": "Weekdays", "attendance_ids": [fields.Command.create({"dayofweek": str(day), **shift}) for day in range(5)]}
        )
        self.client = self.env["res.partner"].create({"name": "Client", "tz": "America/New_York"})
        self.product = self.env["launchplane.product"].create(
            {
                "name": "timed",
                "client_id": self.client.id,
                "responsible_id": self.env.uid,
                "description": {},
                "production_use": "live",
            }
        )

    def test_two_in_the_morning_is_the_next_one_on_the_clients_clock_through_both_clock_changes(self) -> None:
        for now, night in (
            (datetime(2027, 1, 5, 6, 59, tzinfo=UTC), datetime(2027, 1, 5, 7, tzinfo=UTC)),
            (datetime(2027, 1, 5, 7, tzinfo=UTC), datetime(2027, 1, 6, 7, tzinfo=UTC)),
            # March 14 has no 2:00 AM. The clock goes from 1:59 to 3:00.
            (datetime(2027, 3, 13, 20, tzinfo=UTC), datetime(2027, 3, 14, 7, tzinfo=UTC)),
            (datetime(2027, 3, 14, 7, tzinfo=UTC), datetime(2027, 3, 15, 6, tzinfo=UTC)),
            # November 7 has 1:00 AM twice and 2:00 AM once.
            (datetime(2027, 11, 6, 20, tzinfo=UTC), datetime(2027, 11, 7, 7, tzinfo=UTC)),
            (datetime(2027, 11, 7, 5, 30, tzinfo=UTC), datetime(2027, 11, 7, 7, tzinfo=UTC)),
            (datetime(2027, 11, 7, 6, 30, tzinfo=UTC), datetime(2027, 11, 7, 7, tzinfo=UTC)),
        ):
            with self.subTest(now=now):
                self.assertEqual(next_night(self.client, now), night)

    def test_the_client_without_a_time_zone_is_on_eastern_time(self) -> None:
        self.client["tz"] = False
        now = datetime(2027, 1, 5, 12, tzinfo=UTC)
        self.assertEqual(next_night(self.client, now), datetime(2027, 1, 6, 7, tzinfo=UTC))

    def test_an_hour_on_each_side_of_business_hours_is_kept_clear(self) -> None:
        self.client["launchplane_release_calendar_id"] = self.calendar
        expected = {
            (7, 59): "outside",
            (8, 0): "near",
            (8, 59): "near",
            (9, 0): "during",
            (16, 59): "during",
            (17, 0): "near",
            (17, 59): "near",
            (18, 0): "outside",
        }
        # A Monday before and a Monday after each clock change.
        for day, offset in ((datetime(2027, 3, 8), 5), (datetime(2027, 3, 15), 4), (datetime(2027, 11, 8), 5)):  # noqa: DTZ001
            for (hour, minute), kind in expected.items():
                at = day.replace(tzinfo=UTC) + timedelta(hours=hour + offset, minutes=minute)
                with self.subTest(at=at):
                    self.assertEqual(business_hours(self.client, at), kind)
        self.assertEqual(business_hours(self.client, datetime(2027, 3, 13, 17, tzinfo=UTC)), "outside", "A Saturday.")

    def test_a_time_is_suggested_only_while_the_site_is_busy(self) -> None:
        noon, evening = datetime(2027, 3, 8, 17, tzinfo=UTC), datetime(2027, 3, 8, 23, tzinfo=UTC)
        self.assertIsNone(suggested_time(self.product, noon), "No hours are set.")
        self.client["launchplane_release_calendar_id"] = self.calendar
        self.assertEqual(suggested_time(self.product, noon), datetime(2027, 3, 9, 7))  # noqa: DTZ001
        self.assertIsNone(suggested_time(self.product, evening))
        self.product["production_use"] = "prelaunch"
        self.assertIsNone(suggested_time(self.product, noon), "Nobody uses the site yet.")

    def _window(self, **values: object) -> ReleaseTime:
        request = self.env["launchplane.request"].create(
            {"product": "timed", "lane": "production", "work": Work.MOVE, "stands": "done"}
        )
        window = {"product_id": self.product.id, "request_id": request.id}
        return cast(ReleaseTime, self.env["launchplane.release.schedule"].create({**window, **values}))

    def test_the_window_says_when_and_what_kind_of_time_it_is(self) -> None:
        monday_noon = datetime(2027, 3, 8, 17)  # noqa: DTZ001
        window = self._window(start="pick", pick_at=monday_noon)
        self.assertIn("Monday, Mar 8 at 12:00", str(window.starts))
        self.assertFalse(window.hours, "No hours are set, so nothing is said about them.")
        self.client["launchplane_release_calendar_id"] = self.calendar
        busy = self._window(start="pick", pick_at=monday_noon)
        self.assertEqual(busy.hours, "during")
        busy.pick_at = monday_noon + timedelta(hours=12)
        self.assertEqual(busy.hours, "outside")

    def test_a_time_that_passed_while_the_window_was_open_is_refused_and_never_moves_a_day(self) -> None:
        opened = datetime(2027, 1, 5, 6, 30, tzinfo=UTC)
        window = self._window(start="night", night_at=datetime(2027, 1, 5, 7))  # noqa: DTZ001
        with patch.object(release_time, "datetime", wraps=datetime) as clock:
            clock.now.return_value = opened
            self.assertEqual(window._release_at(), window.night_at)  # pyright: ignore[reportPrivateUsage]
            clock.now.return_value = opened + timedelta(hours=1)
            for start in ("night", "pick"):
                window.start = start
                with self.subTest(start=start), cast(TestCase, self).assertRaises(UserError):
                    window._release_at()  # pyright: ignore[reportPrivateUsage]
            window.start = "now"
            self.assertIsNone(window._release_at())  # pyright: ignore[reportPrivateUsage]
