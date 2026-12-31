import re
from datetime import date
from html import unescape
from typing import Any, cast

from odoo import fields, models
from odoo.tests import HttpCase, new_test_user  # pyright: ignore[reportUnknownVariableType]

SIGNATURE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


class BillingCase(HttpCase):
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

    def _email_button(self, paper: Any) -> str:  # noqa: ANN401 Odoo's own records
        if paper._name == "sale.order":
            composer: Any = self.env["mail.compose.message"].with_context(**paper.action_quotation_send()["context"])  # pyright: ignore[reportUnknownMemberType]
            composer.create([{}]).action_send_mail()
        else:
            wizard: Any = self.env["account.move.send.wizard"].create([{"move_id": paper.id, "sending_methods": ["email"]}])
            wizard.action_send_and_print()
        self.env.invalidate_all()
        (button,) = re.findall(r'href="([^"]*)"', str(paper.launchplane_email_id.body))
        return unescape(button)
