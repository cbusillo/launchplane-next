from typing import cast

from odoo.tests import TransactionCase

from ..models import HomeTrial


class TestHomeTrial(TransactionCase):
    @property
    def home(self) -> HomeTrial:
        return cast(HomeTrial, self.env["launchplane.home.trial"])

    def test_needs_you_tile_counts_the_rows_its_filter_shows(self) -> None:
        for day in ("good", "bad"):
            shown = self.home.search([("day", "=", day), ("look", "=", "attention")])
            self.assertTrue(shown)
            self.assertEqual(self.home.retrieve_dashboard(day)["needs_you"], len(shown))
            self.assertEqual(shown, self.home.search([("day", "=", day), ("ask_count", ">", 0)]))

    def test_down_site_comes_before_earlier_trouble(self) -> None:
        calm, stuck, down = self.home.create(
            [
                {"day": "good", "name": state, "production_state": state, "sequence": place}
                for place, state in enumerate(("Healthy", "Stuck", "Down"))
            ]
        )
        self.assertEqual(self.home.search([("id", "in", (calm + stuck + down).ids)]), down + stuck + calm)

    def test_only_a_phone_groups_the_rows(self) -> None:
        phone, _ = self.home._get_view(view_type="kanban", mobile=True)  # pyright: ignore[reportPrivateUsage]
        computer, _ = self.home._get_view(view_type="kanban")  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(phone.get("default_group_by"), "look")
        self.assertIsNone(computer.get("default_group_by"))
