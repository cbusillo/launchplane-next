import os
import re
from collections import ChainMap
from datetime import date
from html import unescape
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from odoo import fields, models
from odoo.addons.base_report_wkhtmltox.models.ir_actions_report import IrActionsReport  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from odoo.addons.mail.tests.common import MockEmail  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, new_test_user  # pyright: ignore[reportUnknownVariableType]
from odoo.tools import config

from .. import billing

SIGNATURE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
SITE = re.compile(r'href="([^"]*/mail/view[^"]*)"')


class TestBillingPapers(HttpCase, MockEmail):  # pyright: ignore[reportUntypedBaseClass]
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        company = cls.env.ref("base.main_company")
        if not company["chart_template"]:
            chart: Any = cls.env["account.chart.template"]
            chart.try_loading("generic_coa", company, install_demo=False)
        cls.clients = {name: cls._client(name) for name in ("first", "second")}
        cls.papers = {name: cls._papers(user["partner_id"], name) for name, user in cls.clients.items()}

    @classmethod
    def _client(cls, name: str) -> models.BaseModel:
        user = cast(models.BaseModel, new_test_user(cls.env, login=f"billing-{name}", groups="launchplane.group_client"))
        cls._product(user["partner_id"])
        return user

    @classmethod
    def _product(cls, contact: models.BaseModel) -> None:
        responsible = cls.env.ref("base.user_admin").ids[0]
        cls.env["launchplane.product"].create(
            [{"name": f"site-{contact.ids[0]}", "client_id": contact.ids[0], "responsible_id": responsible}]
        )

    @classmethod
    def _papers(cls, contact: models.BaseModel, name: str) -> dict[str, Any]:
        service = cls.env["product.product"].create([{"name": "Invented work", "type": "service"}])
        line = {"product_id": service.ids[0], "name": f"Week for {name}", "price_unit": 100}
        agreement: Any = cls.env["sale.order"].create(
            [{"partner_id": contact.ids[0], "require_signature": True, "order_line": [fields.Command.create(line)]}]
        )
        agreement.action_quotation_sent()
        week = line | {"quantity": 1, "tax_ids": [fields.Command.clear()]}
        invoice: Any = cls.env["account.move"].create(
            [
                {
                    "move_type": "out_invoice",
                    "partner_id": contact.ids[0],
                    "invoice_date": date(2026, 12, 31),
                    "invoice_line_ids": [fields.Command.create(week)],
                }
            ]
        )
        invoice.action_post()
        for paper in (agreement, invoice):
            files = [("statement.pdf", f"%PDF-1.4\nStatement for {name}".encode()), ("notes.txt", b"Invented notes")]
            paper.message_post(body=f"Note to {name}", message_type="comment", subtype_xmlid="mail.mt_comment", attachments=files)
            costs = [("costs.pdf", f"%PDF-1.4\nCosts for {name}".encode())]
            paper.message_post(
                body=f"Internal about {name}", message_type="comment", subtype_xmlid="mail.mt_note", attachments=costs
            )
        return {"agreement": agreement, "invoice": invoice}

    def _call(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        sent = {"jsonrpc": "2.0", "method": "call", "id": 1, "params": params}
        return self.url_open(path, json=sent).json()  # pyright: ignore[reportUnknownMemberType]

    def _sign_in(self, name: str) -> None:
        self.env.invalidate_all()
        login = self.clients[name]["login"]
        self.authenticate(login, login)  # pyright: ignore[reportUnknownMemberType]

    def _shows(self, path: str, words: str) -> bool:
        answer = self.url_open(path)  # pyright: ignore[reportUnknownMemberType]
        return answer.ok and words in answer.text

    def _sign(self, agreement: models.BaseModel) -> dict[str, Any]:
        signed = {"order_id": agreement.ids[0], "name": "Invented signature", "signature": SIGNATURE}
        answer = self._call(f"/my/orders/{agreement.ids[0]}/accept", signed)
        self.env.invalidate_all()
        return answer

    def _messages(self, paper: Any) -> str:  # noqa: ANN401 Odoo's own records
        thread: dict[str, Any] = {"thread_model": paper._name, "thread_id": paper.id, "fetch_params": {}, "access_params": {}}
        return str(self._call("/mail/store", {"fetch_params": [["/mail/chatter_fetch", thread]]}))

    def test_each_client_opens_and_signs_only_their_own(self) -> None:
        for reader, other in (("first", "second"), ("second", "first")):
            self._sign_in(reader)
            own, theirs = self.papers[reader], self.papers[other]
            for papers, opens, words in ((own, True, reader), (theirs, False, other)):
                agreement, invoice = papers["agreement"], papers["invoice"]
                with self.subTest(reader=reader, words=words):
                    self.assertEqual(self._shows(f"/my/orders/{agreement.id}", f"Week for {words}"), opens)
                    self.assertEqual(self._shows(f"/my/invoices/{invoice.id}?report_type=html", f"Week for {words}"), opens)
                    self.assertEqual(self._shows("/my/quotes", agreement.name), opens)
                    self.assertEqual(self._shows("/my/invoices", invoice.name), opens)
                    self.assertEqual(f"Note to {words}" in self._messages(invoice), opens)
                    self.assertNotIn(f"Internal about {words}", self._messages(invoice))
            self.assertIn("error", self._sign(theirs["agreement"])["result"])
            self.assertFalse(theirs["agreement"].signature)
            self.assertNotIn("error", self._sign(own["agreement"])["result"])
            self.assertTrue(own["agreement"].signature)
            own["agreement"].write({"signature": False, "state": "sent"})
            own["agreement"].flush_recordset()

    def test_a_client_sees_no_draft_no_cost_and_no_colleagues_papers(self) -> None:
        company = self.env["res.partner"].create([{"name": "Shared company", "is_company": True}])
        colleague = self._client("colleague")
        (self.clients["first"]["partner_id"] | colleague["partner_id"]).write({"parent_id": company.ids[0]})
        theirs = self._papers(colleague["partner_id"], "colleague")
        draft = self.papers["first"]["agreement"].copy()
        self._sign_in("first")
        for path in (f"/my/orders/{draft.id}", f"/my/orders/{theirs['agreement'].id}", f"/my/invoices/{theirs['invoice'].id}"):
            with self.subTest(path=path):
                self.assertEqual(urlsplit(str(self.url_open(path).url)).path, "/my")  # pyright: ignore[reportUnknownMemberType]
        line: Any = self.papers["first"]["agreement"].order_line
        for hidden in ("purchase_price", "margin"):
            with TestCase.assertRaises(self, AccessError):
                line.with_user(self.clients["first"]).read([hidden])
        draft.action_quotation_sent()
        self.env.flush_all()
        self.assertTrue(self._shows(f"/my/orders/{draft.id}", draft.name))

    def _opened(self, files: dict[str, tuple[str, str]]) -> set[tuple[str, str]]:
        return {file for link, file in files.items() if self.url_open(link).ok}  # pyright: ignore[reportUnknownMemberType]

    def test_no_link_to_a_paper_or_its_files_opens_for_whoever_holds_it(self) -> None:
        papers: list[str] = []
        files: dict[str, tuple[str, str]] = {}
        for kind, paper in self.papers["first"].items():
            papers += [paper.get_portal_url(), paper._get_share_url(redirect=True), paper._get_share_url(pid=paper.partner_id.id)]
            self.assertFalse(paper.access_token)
            for file in paper.message_ids.attachment_ids:
                for key in (file._get_raw_access_token(), file.generate_access_token()[0]):
                    files[f"/web/content/{file.id}?access_token={key}"] = (kind, file.name)
        self.env.flush_all()
        self._sign_in("first")
        sent = {(kind, name) for kind in self.papers["first"] for name in ("statement.pdf", "notes.txt")}
        self.assertEqual(self._opened(files), sent)
        self._sign_in("second")
        self.assertFalse([link for link in papers if self._shows(link, "Week for first")])
        self.assertFalse(self._opened(files))
        self.authenticate(None, None)  # pyright: ignore[reportUnknownMemberType]
        self.assertFalse([link for link in papers if self._shows(link, "Week for first")])
        self.assertFalse(self._opened(files))

    def test_a_paper_with_a_pdf_opens_without_an_error_for_its_client_alone(self) -> None:
        files = self.papers["first"]["agreement"].message_ids.attachment_ids
        (statement,) = [file for file in files if file.name == "statement.pdf"]
        for reader, fails in (("first", False), ("second", True)):
            self._sign_in(reader)
            answer = self._call("/mail/attachment/update_thumbnail", {"attachment_id": statement.id, "thumbnail": SIGNATURE})
            self.env.invalidate_all()
            self.assertEqual(("error" in answer, statement.has_thumbnail), (fails, False))

    def _email_button(self, paper: Any) -> str:  # noqa: ANN401 Odoo's own records
        outbox: Any = self
        with outbox.mock_mail_gateway():
            if paper._name == "sale.order":
                composer: Any = self.env["mail.compose.message"].with_context(**paper.action_quotation_send()["context"])  # pyright: ignore[reportUnknownMemberType]
                composer.create([{}])._action_send_mail()
            else:
                wizard: Any = self.env["account.move.send.wizard"].create([{"move_id": paper.id, "sending_methods": ["email"]}])
                wizard.action_send_and_print()
        (sent,) = [mail["body"] for mail in outbox._mails if paper.partner_id.email in str(mail["email_to"])]
        (button,) = set(SITE.findall(sent))
        return unescape(button)

    def _first_visit(self, address: str, email: str) -> Any:  # noqa: ANN401 Odoo's own response
        self.authenticate(None, None)  # pyright: ignore[reportUnknownMemberType]
        users = type(self.env["res.users"])
        claims = {"sub": email, "name": "Invented", "groups": ["Launchplane Clients"], "email": email, "email_verified": True}

        def signs_in(model: Any, provider: int, params: dict[str, str]) -> tuple[str, str, str]:  # noqa: ANN401
            login = model._auth_oauth_signin(provider, claims | {"user_id": email}, params)
            return self.env.cr.dbname, login, params["access_token"]

        asked = urlsplit(address)
        with patch.dict(os.environ, {"PLATFORM_INSTANCE": "prod"}), patch.object(users, "auth_oauth", signs_in):
            back = {"X-Launchplane-Return-Path": f"{asked.path}?{asked.query}"}
            entry = self.url_open("/authentik/login", headers=back, allow_redirects=False)  # pyright: ignore[reportUnknownMemberType]
            company = self.url_open(entry.headers["Location"], allow_redirects=False).headers["Location"]  # pyright: ignore[reportUnknownMemberType]
            state = parse_qs(urlsplit(company).query)["state"][0]
            return self.url_open("/auth_oauth/signin", params={"state": state, "access_token": "invented-token"})  # pyright: ignore[reportUnknownMemberType, reportCallIssue]

    def test_the_emails_button_leads_through_a_first_sign_in_to_that_paper(self) -> None:
        self.env["auth.oauth.provider"].search([]).write({"enabled": False})
        endpoint = "https://id.example.test"
        self.env["auth.oauth.provider"].create(
            [
                {
                    "name": "Authentik",
                    "enabled": True,
                    "client_id": "invented",
                    "scope": "openid email profile",
                    "auth_endpoint": f"{endpoint}/authorize",
                    "validation_endpoint": f"{endpoint}/userinfo",
                    "body": "Company sign-in",
                }
            ]
        )
        for kind, page in (("agreement", "/my/orders/"), ("invoice", "/my/invoices/")):
            email = f"new-{kind}@example.test"
            contact = self.env["res.partner"].create([{"name": f"New {kind} Client", "email": email}])
            self._product(contact)
            paper = self._papers(contact, "newcomer")[kind]
            button = self._email_button(paper)
            with self.subTest(kind=kind):
                self.assertNotIn("access_token", button)
                landed = self._first_visit(button, email)
                address: str = landed.url
                self.assertEqual((landed.status_code, urlsplit(address).path), (200, f"{page}{paper.id}"))
                self.assertIn(paper.name, landed.text)
                self.assertEqual(contact["user_ids"]["partner_id"], contact)
                emailed = next(file for file in paper.message_ids.attachment_ids if paper.name.replace("/", "_") in file.name)
                self.assertEqual(self.url_open(f"/web/content/{emailed.id}").content, bytes(emailed.raw))  # pyright: ignore[reportUnknownMemberType]
                if kind == "agreement":
                    self.assertNotIn("error", self._sign(paper)["result"])
                    self.assertTrue(paper.signature)
                self._sign_in("second")
                self.assertFalse(self._shows(button, paper.name))

    def test_a_paper_nobody_could_open_is_not_sent(self) -> None:
        company = self.env["res.partner"].create([{"name": "Invented company", "is_company": True, "email": "office@example.test"}])
        for paper, send in (("agreement", "action_quotation_send"), ("invoice", "action_send_and_print")):
            for contact, sends in ((company, False), (self.clients["first"]["partner_id"], True)):
                contact["email"] = contact["email"] or "first@example.test"
                sent = self._papers(contact, "sending")[paper]
                with self.subTest(paper=paper, contact=contact["name"]):
                    if sends:
                        self.assertTrue(getattr(sent, send)())
                    else:
                        with TestCase.assertRaisesRegex(self, UserError, "Nobody could open this"):
                            getattr(sent, send)()

    def test_several_invoices_are_sent_at_once_without_a_scheduled_job(self) -> None:
        invoices: Any = self.env["account.move"].union(*(papers["invoice"] for papers in self.papers.values()))
        for user in self.clients.values():
            user["partner_id"]["email"] = f"{user['login']}@example.test"
        invoices.partner_id.invoice_sending_method = "email"
        outbox: Any = self
        with outbox.mock_mail_gateway():
            self.env["account.move.send.batch.wizard"].create(
                [{"move_ids": [fields.Command.set(invoices.ids)]}]
            ).action_send_and_print()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        self.assertEqual((invoices.mapped("is_move_sent"), len(outbox._mails)), ([True, True], 2))

    def test_an_invoice_offers_no_payment_while_nothing_is_connected(self) -> None:
        self._sign_in("first")
        invoice = self.papers["first"]["invoice"]
        self.assertTrue(self._shows(f"/my/invoices/{invoice.id}", invoice.name))
        for path in ("/my/invoices", f"/my/invoices/{invoice.id}"):
            self.assertFalse(self._shows(path, "Pay Now"))

    def test_the_director_can_bill(self) -> None:
        director = cast(models.BaseModel, new_test_user(self.env, login="billing-director", groups="launchplane.group_director"))
        for paper in self.papers["first"].values():
            self.assertTrue(paper.with_user(director).has_access("write"))

    def test_a_pdf_never_waits_on_the_only_web_worker(self) -> None:
        reports: Any = self.env["ir.actions.report"]
        options: Any = config.options  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        for workers, part in ((1, "gevent_port"), (5, "http_port")):
            chosen: dict[str, Any] = {"workers": workers}
            with self.subTest(workers=workers), patch.object(billing, "config", ChainMap[str, Any](chosen, options)):
                self.assertEqual(reports._get_report_url(), f"http://127.0.0.1:{config[part]}")
        with patch.object(IrActionsReport, "get_pdf_engine_state", return_value="workers"):
            self.assertEqual(reports.get_pdf_engine_state("wkhtmltopdf"), "ok")

    def test_a_new_line_starts_without_the_sample_tax(self) -> None:
        company = self.env["res.company"].create([{"name": "Fresh books", "country_id": self.env.ref("base.us").ids[0]}])
        chart: Any = self.env["account.chart.template"].with_company(company.ids[0])  # pyright: ignore[reportUnknownMemberType]
        chart.try_loading("generic_coa", company, install_demo=False)
        self.assertFalse(company["account_sale_tax_id"] | company["account_purchase_tax_id"])
        tax = self.env["account.tax"].search([("company_id", "=", company.ids[0]), ("type_tax_use", "=", "sale")], limit=1)
        company.write({"account_sale_tax_id": tax.ids[0]})
        chart.try_loading("generic_coa", company, install_demo=False)
        self.assertEqual(company["account_sale_tax_id"], tax, "A tax set later must stay.")

    def test_a_seats_key_opens_no_billing_paper(self) -> None:
        seat = self.env["res.users"].create(
            [
                {
                    "name": "Seat",
                    "login": "billing-seat",
                    "group_ids": [fields.Command.set(self.env.ref("launchplane.group_agent").ids)],
                }
            ]
        )
        until = fields.Datetime.add(fields.Datetime.now(), hours=1)  # pyright: ignore[reportUnknownMemberType]
        key = cast(Any, self.env["res.users.apikeys"].with_user(seat))._generate("launchplane", "billing", until)
        for model in ("sale.order", "sale.order.line", "account.move", "account.move.line", "account.payment", "ir.attachment"):
            with self.subTest(model=model):
                answer = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                    f"/json/2/{model}/search_read", json={"domain": []}, headers={"Authorization": f"Bearer {key}"}
                )
                TestCase.assertEqual(self, answer.status_code, 403)
