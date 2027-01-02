from html import unescape
from typing import Any

from odoo.fields import Command

from ..billing import WEEKS
from .cases import SIGNATURE, BillingCase

WEEKLY = "$\N{NO-BREAK SPACE}120.00 a week, billed once a month"


class TestAgreementWords(BillingCase):
    def _agreement(self, *lines: dict[str, Any]) -> Any:  # noqa: ANN401 Odoo's own record
        care = {"name": "Website care", "price_unit": 120, "product_uom_id": self.env.ref(WEEKS).id}
        rows = [Command.create(care | line | {"tax_ids": [Command.clear()]}) for line in lines]
        contact = self.clients["first"]["partner_id"]
        contact["email"] = "billing-first@example.test"
        return self.env["sale.order"].create([{"partner_id": contact.id, "require_signature": True, "order_line": rows}])

    def test_the_price_says_what_is_weekly_and_what_is_paid_once(self) -> None:
        page = {"name": "New page", "price_unit": 300, "product_uom_id": self.env.ref("uom.product_uom_unit").id}
        once = "$\N{NO-BREAK SPACE}300.00"
        full, part = "$\N{NO-BREAK SPACE}120.00", "$\N{NO-BREAK SPACE}90.00"
        cases: list[tuple[list[dict[str, Any]], str]] = [
            ([{}], WEEKLY),
            ([{"product_uom_qty": 4}], WEEKLY),
            ([{}, page], f"{once} once, and {WEEKLY}"),
            ([page], once),
            ([page, {"product_uom_qty": 0}], once),
            ([{"price_unit": 0.1}, {"price_unit": 0.2}], WEEKLY.replace("120.00", "0.30")),
            ([{"discount": 100}], f"{full} a week, free of charge"),
            ([{"discount": 25}], f"{full} a week, 25% off: {part}, billed once a month"),
            ([{"discount": 25, "product_uom_qty": 4}], f"{full} a week, 25% off: {part}, billed once a month"),
            ([{"discount": 100}, {}], f"{full.replace('120', '240')} a week, less discounts: {full}, billed once a month"),
            ([page | {"discount": 100}, {}], f"{once} once, free of charge, and {WEEKLY}"),
            ([page | {"discount": 10}], f"{once}, 10% off: {once.replace('300', '270')}"),
            (
                [{"product_uom_qty": 4, "discount": 50}, {"price_unit": -60}],
                f"{once.replace('300', '180')} in all, billed once a month",
            ),
        ]
        for lines, words in cases:
            with self.subTest(words=words):
                self.assertEqual(self._agreement(*lines).launchplane_price, words)

    def test_the_price_includes_tax_before_and_after_a_discount(self) -> None:
        for included, unit in (("tax_excluded", 100), ("tax_included", 110)):
            tax = {"name": included, "amount": 10, "price_include_override": included}
            taxes = self.env["account.tax"].create([tax])
            for discount, words in (
                (0, "110.00 a week, billed"),
                (50, "110.00 a week, 50% off: "),
                (100, "110.00 a week, free of charge"),
            ):
                agreement = self._agreement({"price_unit": unit, "discount": discount})
                agreement.order_line.tax_ids = taxes
                with self.subTest(included=included, discount=discount):
                    self.assertIn(words, agreement.launchplane_price)

    def test_the_price_follows_an_edit_and_a_signature_is_asked_for_only_when_needed(self) -> None:
        agreement = self._agreement({})
        self.assertEqual(agreement.launchplane_price, WEEKLY)
        agreement.order_line.price_unit = 130
        self.assertEqual(agreement.launchplane_price, WEEKLY.replace("120", "130"))
        for needed in (True, False):
            agreement.require_signature = needed
            self._email_button(agreement)
            self.assertEqual("sign it" in str(agreement.launchplane_email_id.body), needed)

    def test_the_paper_names_the_price_of_weekly_work_and_only_that(self) -> None:
        page = {"name": "New page", "price_unit": 300, "product_uom_id": self.env.ref("uom.product_uom_unit").id}
        reports: Any = self.env["ir.actions.report"]
        cases: list[tuple[list[dict[str, Any]], str, int]] = [([{}], WEEKLY, 1), ([page], "week", 0)]
        for lines, words, shown in cases:
            agreement = self._agreement(*lines)
            paper, _kind = reports._render_qweb_html("sale.action_report_saleorder", agreement.ids)
            with self.subTest(words=words):
                self.assertEqual(unescape(paper.decode()).count(words), shown)

    def test_a_signature_only_shows_on_the_paper_that_was_signed(self) -> None:
        agreement = self._agreement({})
        reports: Any = self.env["ir.actions.report"].with_context(force_report_rendering=True)  # pyright: ignore[reportUnknownMemberType]

        def paper() -> bytes:
            content, _kind = reports._render_qweb_pdf("sale.action_report_saleorder", agreement.ids)
            self.assertTrue(content.startswith(b"%PDF"))
            return content

        agreement.write({"state": "sale", "signature": SIGNATURE, "signed_by": "Invented", "signed_on": "2027-01-04 12:00:00"})
        html, _kind = reports._render_qweb_html("sale.action_report_saleorder", agreement.ids)
        self.assertIn(b'name="signature"', html)
        signed = paper()
        agreement.order_line.price_unit = 999
        self.assertEqual(paper(), signed, "A new price must not look signed.")
        agreement.signed_on = "2027-01-05 12:00:00"
        self.assertNotEqual(paper(), signed, "A new signature is for the new paper.")

    def test_the_email_the_page_and_the_signing_window_name_the_same_price(self) -> None:
        agreement = self._agreement({})
        self._email_button(agreement)
        self.assertIn(WEEKLY, unescape(str(agreement.launchplane_email_id.body)))
        self.assertEqual(len(agreement.launchplane_email_id.file_ids), 1)
        self._sign_in("first")
        answer = self.url_open(f"/my/orders/{agreement.id}")  # pyright: ignore[reportUnknownMemberType]
        self.assertGreaterEqual(unescape(answer.text).count(WEEKLY), 3)
        self.assertIn("By signing, you agree to this", answer.text)
        self.assertNotIn("Down payment", answer.text)
