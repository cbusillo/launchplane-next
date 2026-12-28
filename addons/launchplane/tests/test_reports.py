import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from lxml.html import document_fromstring
from odoo import fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tests import Form, HttpCase
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]
from requests import Response

from launchplane.control_release import PRODUCT as CONTROL_PRODUCT
from launchplane.down_alert import CONTROL_PRODUCT_PAGE
from launchplane.judge import Work
from launchplane.public_check import Outcome
from launchplane.record import Refused

from .. import home, inventory
from ..reports import product_named


class TestReports(HttpCase):
    @classmethod
    def _make_user(cls, login: str, group: str) -> models.BaseModel:
        return new_test_user(cls.env, login=login, groups=group)  # pyright: ignore[reportUnknownVariableType]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        users: list[models.BaseModel] = [
            cls._make_user(login, group)
            for login, group in (
                ("reports.staff", "launchplane.group_staff"),
                ("reports.first", "launchplane.group_client"),
                ("reports.second", "launchplane.group_client"),
            )
        ]
        cls.staff, *clients = users
        products = cls.env["launchplane.product"].create(
            [
                {"name": name, "client_id": user["partner_id"].id, "responsible_id": cls.staff.id}
                for name, user in zip(("CM test product", "Second test product"), clients, strict=True)
            ]
        )
        cls.accounts = list(zip(clients, products, strict=True))

    def _open(self, path: str, *, data: object = None, files: object = None, json: object = None) -> Response:
        return self.url_open(path, data=data, files=files, json=json)  # pyright: ignore[reportUnknownMemberType]

    def _json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        return self._open(path, json={"jsonrpc": "2.0", "method": "call", "id": 1, "params": params}).json()

    def _rpc(self, model: str, method: str, args: list[Any]) -> dict[str, Any]:
        return self._json("/web/dataset/call_kw", {"model": model, "method": method, "args": args, "kwargs": {}})

    def _sign_in(self, user: models.BaseModel) -> None:
        self.authenticate(user["login"], user["login"])  # pyright: ignore[reportUnknownMemberType]

    def test_bed_session_keeps_the_environment_banner(self) -> None:
        self._sign_in(self.staff)
        session = self._json("/web/session/get_session_info", {})
        self.assertTrue(session["result"]["show_environment_banner"])

    def test_control_notice_link_finds_the_form_under_the_viewers_product_access(self) -> None:
        products = self.env["launchplane.product"]
        product = products.search([("name", "=", CONTROL_PRODUCT)], limit=1) or products.create(
            [{"name": CONTROL_PRODUCT, "client_id": self.staff["partner_id"].id, "responsible_id": self.staff.id}]
        )
        self._sign_in(self.accounts[0][0])
        self.assertEqual(self._open(CONTROL_PRODUCT_PAGE).status_code, 404)
        self._sign_in(self.staff)
        landing = self._open(CONTROL_PRODUCT_PAGE)
        landing.raise_for_status()
        action = self.env.ref("launchplane.action_products")
        self.assertEqual(urlsplit(landing.url).path, f"/odoo/{action['path']}/{product.id}")

    def _file_report(self, product: models.BaseModel) -> models.BaseModel:
        screenshot = (Path(__file__).parents[1] / "static/description/icon.png").read_bytes()
        values = {
            "subject": f"Report about {product['name']}",
            "description": "See screenshot",
            "team": product["team_id"].id,
            "filing_key": uuid4().hex,
            "csrf_token": self.csrf_token(),
        }
        response = self._open("/submitted/ticket", data=values, files={"attachment": ("screenshot.png", screenshot, "image/png")})
        response.raise_for_status()
        retry = self._open("/submitted/ticket", data=values)
        self.assertEqual(retry.url, response.url)
        report: Any = self.env["helpdesk.ticket"].search([("team_id", "=", product["team_id"].id)])
        self.assertEqual(len(report), 1)
        self.assertIn(f"/my/ticket/{report.id}", response.url)
        self.assertEqual(report.partner_id, product["client_id"])
        self.assertEqual(report.activity_ids.user_id, self.staff)
        self.assertEqual(bytes(report.attachment_ids.raw), screenshot)
        return report

    def test_naming_a_customer_on_an_unregistered_team_does_not_make_it_a_product(self) -> None:
        client, product = self.accounts[0]
        teams = self.env["helpdesk.ticket.team"]
        other = teams.create({"name": "Unregistered support", "portal_partner_id": client["partner_id"].id})
        ticket = self.env["helpdesk.ticket"].create([{"name": "Unregistered ticket", "description": "Fixture", "team_id": other.id}])
        self.assertFalse(ticket.with_user(client).has_access("read"))
        self.assertEqual(teams.with_user(client).search([]), product["team_id"])

    def test_product_team_cannot_be_reassigned_through_the_form_or_rpc(self) -> None:
        client, product = self.accounts[0]
        other, _ = self.accounts[1]
        team = product["team_id"]
        original = (team["name"], team["portal_partner_id"], team["user_id"])
        self._sign_in(client)
        for name, value in (("name", "New product slug"), ("portal_partner_id", other["partner_id"].id), ("user_id", other.id)):
            with self.subTest(field=name):
                denied = self._json(
                    "/web/dataset/call_kw",
                    {
                        "model": "helpdesk.ticket.team",
                        "method": "web_save",
                        "args": [team.ids, {name: value}],
                        "kwargs": {"specification": {}},
                    },
                )
                self.assertIn("error", denied)
                self.assertIn("error", self._rpc("helpdesk.ticket.team", "write", [team.ids, {name: value}]))
        team.invalidate_recordset()
        self.assertEqual((team["name"], team["portal_partner_id"], team["user_id"]), original)

    def test_the_director_adds_and_changes_sites_and_finishes_a_clients_ticket(self) -> None:
        director = self._make_user("reports.site-director", "base.group_system,launchplane.group_director")
        (client, product), (other, _) = self.accounts
        self._sign_in(client)
        ticket = self._file_report(product)
        sites = self.env["launchplane.product"].with_user(director)
        with Form(sites, "launchplane.registration_form") as form:
            form.name = "Added site"
            form.client_id = client["partner_id"]
            form.responsible_id = director
        self.assertEqual(sites.search([("name", "=", "Added site")])["team_id"]["portal_partner_id"], client["partner_id"])
        with Form(product.with_user(director), "launchplane.registration_form") as form:
            with TestCase.assertRaises(self, AssertionError):
                form.name = "Another name"
            form.label = "Shown name"
            form.client_id = other["partner_id"]
            form.responsible_id = director
        team = product["team_id"]
        self.assertEqual(
            (product["label"], team["portal_partner_id"], team["user_id"]), ("Shown name", other["partner_id"], director)
        )
        ticket.with_user(director).write({"stage_id": self.env.ref("helpdesk_mgmt.helpdesk_ticket_stage_done").id})
        self.assertTrue(ticket["closed"])

    def test_a_client_cannot_read_another_products_backup_metadata_over_rpc(self) -> None:
        when = fields.Datetime.now()  # pyright: ignore[reportUnknownMemberType]
        backups = self.env["launchplane.backup"].create(
            [
                {
                    "product_id": product.id,
                    "snapshot": f"replica/{product['name']}@snapshot",
                    "guid": str(product.id),
                    "facts": {"product": product["name"]},
                    "captured_at": when,
                    "received_at": when,
                }
                for _, product in self.accounts
            ]
        )
        self._sign_in(self.accounts[0][0])
        self.assertEqual(self._rpc("launchplane.backup", "search", [[]])["result"], backups[:1].ids)
        refused = self._rpc("launchplane.backup", "read", [backups[1:].ids, ["snapshot", "facts"]])
        self.assertIn("error", refused)

    def test_only_staff_can_read_or_search_contact_notes_and_to_do_titles(self) -> None:
        client, product = self.accounts[0]
        cards = client["partner_id"] | self.staff["partner_id"]
        cards.write({"comment": "Staff note"})
        ticket = self.env["helpdesk.ticket"].create([{"name": "Report", "description": "Shared", "team_id": product["team_id"].id}])
        move = self.env["launchplane.request"].create(
            {"product": product["name"], "product_id": product.id, "lane": "testing", "work": Work.MOVE.value, "asked_by": "Staff"}
        )
        with_to_dos: tuple[Any, ...] = (ticket, move, cards)
        for records in with_to_dos:
            records.activity_schedule(
                "mail.mail_activity_data_todo", summary="Staff title", note="Staff detail", user_id=self.staff.id
            )
        administrator = self._make_user("reports.administrator", "base.group_system")
        for reader, is_staff in ((client, False), (self.staff, True), (administrator, True)):
            self._sign_in(reader)
            for model, people in (("res.partner", cards), ("res.users", client | self.staff)):
                with self.subTest(reader=reader["login"], model=model):
                    for answer in (
                        self._rpc(model, "read", [people.ids, ["comment"]]),
                        self._rpc(model, "search_read", [[["comment", "ilike", "Staff note"]], ["comment"]]),
                    ):
                        if is_staff:
                            self.assertEqual([row["comment"] for row in answer["result"]], ["<p>Staff note</p>"] * 2)
                        else:
                            self.assertEqual(answer["error"]["data"]["name"], "odoo.exceptions.AccessError")
            for records in with_to_dos:
                with self.subTest(reader=reader["login"], model=records._name):
                    shown = ["activity_summary", "activity_type_id", "activity_type_icon", "activity_state"]
                    for to_do in self._rpc(records._name, "read", [records.ids, shown])["result"]:
                        self.assertEqual(to_do["activity_summary"], is_staff and "Staff title")
                        self.assertEqual([bool(to_do[name]) for name in shown], [is_staff] * len(shown))
                    for field, text in (
                        ("activity_summary", "Staff title"),
                        ("activity_ids.summary", "Staff title"),
                        ("activity_ids.note", "Staff detail"),
                    ):
                        found = self._rpc(records._name, "search", [[[field, "ilike", text]]])["result"]
                        self.assertCountEqual(found, records.ids if is_staff else [])

    def test_client_cannot_replace_its_products_backup_binding(self) -> None:
        client, product = self.accounts[0]
        product["backup_binding"] = "assigned-by-admin"
        self._sign_in(client)
        refused = self._rpc("launchplane.product", "write", [product.ids, {"backup_binding": "another-host"}])
        self.assertIn("error", refused)
        self.assertEqual(product["backup_binding"], "assigned-by-admin")

    def test_ticket_form_rejects_malformed_report_ids(self) -> None:
        self._sign_in(self.accounts[0][0])
        for parameter in ("move_request", "product"):
            with self.subTest(parameter=parameter):
                self.assertEqual(self._open(f"/new/ticket?{parameter}=not-a-number").status_code, 400)

    def test_request_links_file_and_find_only_tickets_for_that_request(self) -> None:
        client, product = self.accounts[0]
        self._sign_in(client)
        ordinary = self._file_report(product)
        row = self.env["launchplane.request"].create(
            {
                "product_id": product.id,
                "product": product["name"],
                "lane": "testing",
                "work": "moving",
                "asked_by": "fixture",
                "stands": "done",
            }
        )
        action = self._rpc("launchplane.request", "action_file_issue", [row.ids])["result"]
        form = self._open(action["url"])
        form.raise_for_status()
        self.assertIn('name="move_request"', form.text)
        self.assertIn(product["name"], form.text)
        self.assertNotIn(self.accounts[1][1]["name"], form.text)
        response = self._open(
            "/submitted/ticket",
            data={
                "subject": "Report from a request",
                "description": "Testing",
                "team": product["team_id"].id,
                "move_request": row.id,
                "filing_key": uuid4().hex,
                "csrf_token": self.csrf_token(),
            },
        )
        response.raise_for_status()
        ticket = self.env["helpdesk.ticket"].search([("launchplane_request_id", "=", row.id)])
        self.assertEqual(ticket["launchplane_product_id"], product)
        self.assertIn(f'href="/odoo/launchplane-requests/{row.id}"', response.text)
        related = self._rpc("launchplane.request", "action_issues", [row.ids])["result"]
        listing = self._open(related["url"])
        listing.raise_for_status()
        self.assertIn(ticket["name"], listing.text)
        self.assertNotIn(ordinary["name"], listing.text)
        ticket.with_user(self.staff).write({"team_id": self.accounts[1][1]["team_id"].id})
        self.assertFalse(ticket["launchplane_request_id"])

    def test_client_reads_kept_actors_and_the_request_survives_their_deletion(self) -> None:
        client, product = self.accounts[0]
        operator = self._make_user("request.other-admin", "base.group_system")
        row = self.env["launchplane.request"].create(
            {
                "product_id": product.id,
                "product": product["name"],
                "lane": "testing",
                "work": "moving",
                "asked_by_id": operator.id,
                "asked_by": operator["login"],
                "cancel_asked_by_id": operator.id,
                "cancel_asked_by": operator["login"],
                "stands": "cancelled",
            }
        )
        self.assertFalse(operator.with_user(client).has_access("read"))
        self._sign_in(client)
        view = self._rpc("launchplane.request", "get_views", [[(False, "form")]])["result"]["views"]["form"]["arch"]
        self.assertIn('name="asked_by"', view)
        self.assertIn('name="cancel_asked_by"', view)
        self.assertNotIn('name="asked_by_id"', view)
        self.assertNotIn('name="cancel_asked_by_id"', view)
        specification: dict[str, dict[str, object]] = {"asked_by": {}, "cancel_asked_by": {}, "stands": {}}
        before = self._rpc("launchplane.request", "web_read", [row.ids, specification])["result"]
        self.assertEqual(
            before, [{"id": row.id, "asked_by": operator["login"], "cancel_asked_by": operator["login"], "stands": "cancelled"}]
        )
        self._sign_in(operator)
        director_fields: dict[str, Any] = {name: {"fields": {"display_name": {}}} for name in ("asked_by_id", "cancel_asked_by_id")}
        internal = self._rpc("launchplane.request", "web_read", [row.ids, director_fields])["result"][0]
        self.assertEqual(internal["asked_by_id"]["display_name"], operator["name"])
        self.assertEqual(internal["cancel_asked_by_id"]["display_name"], operator["name"])
        self._sign_in(client)
        operator.unlink()
        self.assertFalse(row["asked_by_id"] or row["cancel_asked_by_id"])
        self.assertEqual(self._rpc("launchplane.request", "web_read", [row.ids, specification])["result"], before)

    def test_authentik_client_claim_opens_the_restricted_backend(self) -> None:
        caller = self._make_user("company.watch", "base.group_user")
        provider = self.env["auth.oauth.provider"].create(
            [
                {
                    "name": "Authentik",
                    "auth_endpoint": "https://id.example.test/authorize",
                    "body": "Test sign-in",
                    "validation_endpoint": "https://id.example.test/userinfo",
                }
            ]
        )
        product = self.env["launchplane.product"].create(
            [{"name": "Existing assignment", "client_id": caller["partner_id"].id, "responsible_id": self.staff.id}]
        )
        caller.write({"oauth_provider_id": provider.id, "oauth_uid": caller["login"]})
        users: Any = self.env["res.users"]
        login = users._auth_oauth_signin(
            provider.id, {"sub": caller["login"], "groups": ["Launchplane Clients"]}, {"access_token": "fixture-only", "state": "{}"}
        )
        self.assertEqual(login, caller["login"])
        self.assertIn(self.env.ref("launchplane.group_client"), caller["all_group_ids"])
        self.assertFalse(caller["share"])
        self._sign_in(caller)
        self.assertEqual(self._rpc("launchplane.product", "search", [[]])["result"], product.ids)
        self.assertCountEqual(self._rpc("res.users", "search", [[]])["result"], (caller | self.staff).ids)

    def test_the_ticket_form_lists_a_site_under_the_name_the_client_sees(self) -> None:
        for (user, product), label in zip(self.accounts, (False, "Corner Shop"), strict=True):
            product["label"] = label
            self._sign_in(user)
            choices = document_fromstring(self._open("/new/ticket").text).xpath("//select[@name='team']/option[@value!='']")
            self.assertEqual([choice.text_content().strip() for choice in choices], [product["display_name"]])

    def test_clients_only_see_and_file_against_their_named_products(self) -> None:
        for user, product in self.accounts:
            self._sign_in(user)
            other = next(record for _, record in self.accounts if record != product)
            listing = self._open("/my/tickets")
            listing.raise_for_status()
            self.assertIn("/new/ticket", listing.text)
            form = self._open("/new/ticket")
            form.raise_for_status()
            self.assertIn(product["name"], form.text)
            self.assertNotIn(other["name"], form.text)
            self.assertNotIn(self.env.ref("base.group_portal"), user["all_group_ids"])
            self.assertIn(self.env.ref("base.group_user"), user["all_group_ids"])
            self.assertEqual(self._rpc("launchplane.product", "search", [[]])["result"], product.ids)
            self.assertEqual(
                self._rpc("launchplane.product", "read", [other.ids, ["name"]])["error"]["data"]["name"],
                "odoo.exceptions.AccessError",
            )
            for model, allowed in (("res.partner", user["partner_id"] | self.staff["partner_id"]), ("res.users", user | self.staff)):
                self.assertCountEqual(self._rpc(model, "search", [[]])["result"], allowed.ids)
                other_user = next(account for account, record in self.accounts if record == other)
                other_ids = other_user["partner_id"].ids if model == "res.partner" else other_user.ids
                self.assertEqual(
                    self._rpc(model, "read", [other_ids, ["name"]])["error"]["data"]["name"], "odoo.exceptions.AccessError"
                )
            for collection in ("discuss.channel", "discuss.channel.member"):
                self.assertEqual(self._rpc(collection, "search", [[]])["result"], [])
            for model in ("document.page", "helpdesk.ticket.tag", "ir.module.module"):
                self.assertEqual(self._rpc(model, "search", [[]])["error"]["data"]["name"], "odoo.exceptions.AccessError")
            menus = self._rpc("ir.ui.menu", "load_menus", [False])["result"]
            launchplane = self.env.ref("launchplane.menu_launchplane")
            self.assertCountEqual(
                menus["root"]["children"], (launchplane | self.env.ref("helpdesk_mgmt.helpdesk_ticket_main_menu")).ids
            )
            self.assertEqual(menus[str(launchplane.id)]["children"], self.env.ref("launchplane.menu_products").ids)
        observer = self._make_user("reports.unassigned", "base.group_user")
        self._sign_in(observer)
        team_ids = [product["team_id"].id for _, product in self.accounts]
        self.assertEqual(self._rpc("helpdesk.ticket.team", "search", [[["id", "in", team_ids]]])["result"], [])
        self.authenticate(None, None)  # pyright: ignore[reportUnknownMemberType]
        for model in ("launchplane.product", "helpdesk.ticket"):
            result = self._rpc(model, "search", [[]])
            self.assertIn("error", result)
            self.assertNotIn("result", result)

    def test_reports_screenshots_and_replies_stay_with_the_named_client_even_if_another_follows(self) -> None:
        reports: list[Any] = []
        for user, product in self.accounts:
            self._sign_in(user)
            reports.append(self._file_report(product))

        self._sign_in(self.staff)
        report_ids = [record.id for record in reports]
        self.assertCountEqual(self._rpc("helpdesk.ticket", "search", [[["id", "in", report_ids]]])["result"], report_ids)
        responder = self._make_user("reports.responder", "launchplane.group_staff")
        reports[0].with_user(responder).message_post(body="Staff follow-up", message_type="comment", subtype_xmlid="mail.mt_comment")
        for (user, _product), report in zip(self.accounts, reports, strict=True):
            self._sign_in(user)
            visible_users = self._rpc("res.users", "search", [[]])["result"]
            self.assertEqual(responder.id in visible_users, report == reports[0])
            other = next(item for item in reports if item != report)
            other.message_subscribe(partner_ids=user["partner_id"].ids)
            reply = other.with_user(self.staff).message_post(
                body="Checking your screenshot",
                partner_ids=user["partner_id"].ids,
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
            )
            self.assertIn(user["partner_id"], reply.partner_ids)
            note = report.with_user(self.staff).message_post(
                body="Staff note", subtype_xmlid="mail.mt_note", message_type="comment", partner_ids=user["partner_id"].ids
            )
            self.assertNotIn(user["partner_id"], note.notified_partner_ids)
            self.assertEqual(
                self._rpc("mail.message", "read", [note.ids, ["body"]])["error"]["data"]["name"], "odoo.exceptions.AccessError"
            )
            denied_reply = self._rpc("mail.message", "read", [reply.ids, ["body"]])
            self.assertEqual(denied_reply["error"]["data"]["name"], "odoo.exceptions.AccessError")
            self.assertEqual(self._rpc("mail.message", "search", [[["id", "=", reply.id]]])["result"], [])
            self.assertIn(other.partner_id, reply.notified_partner_ids)
            self.assertNotIn(user["partner_id"], reply.notified_partner_ids)
            self.assertEqual(
                self._rpc("helpdesk.ticket", "search", [[["id", "in", [record.id for record in reports]]]])["result"], report.ids
            )
            denied = self._rpc("helpdesk.ticket", "read", [other.ids, ["name"]])
            self.assertEqual(denied["error"]["data"]["name"], "odoo.exceptions.AccessError")
            self.assertEqual(self._rpc("helpdesk.ticket", "search", [[]])["result"], report.ids)
            posted = self._json(
                "/mail/message/post",
                {
                    "thread_model": "helpdesk.ticket",
                    "thread_id": report.id,
                    "post_data": {"body": "Client follow-up", "message_type": "comment", "subtype_xmlid": "mail.mt_comment"},
                },
            )
            self.assertNotIn("error", posted)
            self.assertTrue(
                report.message_ids.filtered_domain(
                    [("author_id", "=", user["partner_id"].id), ("body", "ilike", "Client follow-up")]
                )
            )

    def test_screenshot_link_and_rpc_follow_report_access_for_each_viewer(self) -> None:
        (client, product), (other, _) = self.accounts
        self._sign_in(client)
        report = self._file_report(product)
        file = report["attachment_ids"]
        screenshot = bytes(file.raw)
        # noinspection PyProtectedMember
        token = file._get_raw_access_token()
        links = [
            f"/web/content/{file.id}?access_token={token}&download=true",
            f"/web/content/{file.id}?access_token={file.generate_access_token()[0]}",
        ]
        for reader in (client, self.staff):
            self._sign_in(reader)
            self.assertEqual(self._rpc("ir.attachment", "read", [file.ids, ["name"]])["result"][0]["name"], file.name)
            for link in links:
                response = self._open(link)
                self.assertEqual(response.content, screenshot)
                self.assertIn("no-store", response.headers["Cache-Control"])
        self._sign_in(other)
        denied = self._rpc("ir.attachment", "read", [file.ids, ["raw"]])
        self.assertEqual(denied["error"]["data"]["name"], "odoo.exceptions.AccessError")
        for link in links:
            self.assertEqual(self._open(link).status_code, 404)
        ticket: Any = report
        message = ticket.message_post(
            body="Shared screenshot", message_type="comment", subtype_xmlid="mail.mt_comment", attachment_ids=file.ids
        )
        file.write({"res_model": "mail.message", "res_id": message.id})
        self.assertEqual(self._open(links[0]).status_code, 404)
        self._sign_in(client)
        self.assertEqual(self._open(links[0]).content, screenshot)
        self.authenticate(None, None)  # pyright: ignore[reportUnknownMemberType]
        for link in links:
            self.assertEqual(self._open(link).status_code, 404)

    def test_internal_note_file_requires_staff_access_even_when_attached_to_the_ticket(self) -> None:
        (client, product), _ = self.accounts
        self._sign_in(client)
        task: Any = self._file_report(product)
        note = task.with_user(self.staff).message_post(
            body="Staff fixture",
            message_type="comment",
            subtype_xmlid="mail.mt_note",
            attachments=[("staff-fixture.txt", b"staff fixture")],
        )
        file = note.attachment_ids
        self.assertEqual((file.res_model, file.res_id), ("helpdesk.ticket", task.id))
        self.assertFalse(file.with_user(client).has_access("read"), "A note file must require the note's read permission")
        self.assertTrue(file.with_user(self.staff).has_access("read"))
        pane_args = {
            "fetch_params": [
                ["mail.thread", {"thread_model": "helpdesk.ticket", "thread_id": task.id, "request_list": ["attachments"]}]
            ]
        }

        def pane_files() -> list[int]:
            data = self._json("/mail/store", pane_args)["result"]
            return [record["id"] for record in data.get("ir.attachment", [])]

        portal = self._open(f"/my/ticket/{task.id}")
        portal.raise_for_status()
        self.assertIn("screenshot.png", portal.text)
        self.assertNotIn(file.name, portal.text)
        visible = pane_files()
        self.assertIn((task.attachment_ids - file).id, visible)
        self.assertNotIn(file.id, visible)
        self.assertNotIn(file.id, self._rpc("ir.attachment", "search", [[["res_id", "=", task.id]]])["result"])
        for model, ids, columns in (("mail.message", note.ids, ["body"]), ("ir.attachment", file.ids, ["raw"])):
            self.assertEqual(self._rpc(model, "read", [ids, columns])["error"]["data"]["name"], "odoo.exceptions.AccessError")
        # noinspection PyProtectedMember
        tokens = (file.generate_access_token()[0], file._get_raw_access_token())
        urls = [f"/web/content/{file.id}?access_token={token}" for token in tokens]
        for url in urls:
            self.assertEqual(self._open(url).status_code, 404)
        self._sign_in(self.staff)
        self.assertIn(file.id, pane_files())
        for url in urls:
            self.assertEqual(self._open(url).content, b"staff fixture")

    def test_a_site_goes_with_its_team_only_while_nothing_belongs_to_it(self) -> None:
        director = self._make_user("reports.deleting-director", "base.group_system,launchplane.group_director")
        client = self.accounts[0][0]["partner_id"]
        now = fields.Datetime.now()  # pyright: ignore[reportUnknownMemberType]
        history: dict[str, dict[str, Any]] = {
            "launchplane.request": {"product": "x", "lane": "testing", "work": "moving", "asked_by": "x", "stands": "done"},
            "launchplane.lane.registration": {"name": "testing"},
            "launchplane.public.check": {
                "address": "https://x.example.com",
                "health_path": "/",
                "outcome": Outcome.HEALTHY.value,
                "observed": now,
            },
        }
        for model, values in history.items():
            with self.subTest(model=model):
                site = self.env["launchplane.product"].create(
                    [{"name": "Mistake", "client_id": client.id, "responsible_id": director.id}]
                )
                team = site["team_id"]
                record = self.env[model].create([values | {"product_id": site.id}])
                with TestCase.assertRaises(self, UserError):
                    site.with_user(director).unlink()
                self.assertEqual(record["product_id"], site)
                record.unlink()
                site.with_user(director).unlink()
                self.assertFalse(site.exists() or team.exists())

    def test_an_archived_site_takes_no_work_and_comes_back_as_it_was(self) -> None:
        director = self._make_user("reports.archiving-director", "base.group_system,launchplane.group_director")
        client, site = self.accounts[0]
        host = self.env["launchplane.host"].search([], limit=1)
        site.write({"public_address": "https://archived.example.com"})
        self.env["launchplane.lane.registration"].create([{"product_id": site.id, "name": "production", "host_id": host.id}])
        work = {
            "product_id": site.id,
            "product": site["name"],
            "lane": "testing",
            "work": "moving",
            "asked_by": "x",
            "stands": "done",
        }
        requests = self.env["launchplane.request"]
        self.assertIn(site.id, home.production_targets(self.env))
        self.assertIn(site.display_name, cast(Any, site).with_user(director).archive_notice())

        site.with_user(director).action_archive()
        self.assertNotIn(site.id, home.production_targets(self.env))
        with TestCase.assertRaises(self, Refused):
            requests.create([work])
        self.assertEqual(product_named(self.env, site["name"]), site)
        self._sign_in(client)
        self.assertEqual(self._rpc("launchplane.product", "search", [[]])["result"], [])
        self.assertEqual(self._file_report(site)["launchplane_product_id"], site)
        self.assertEqual(self._open(f"/new/ticket?product={site.id}").status_code, 200)
        address = {"public_address": "https://archived.example.com"}
        other = self.env["launchplane.product"].create(
            [{"name": "Takes the address", "client_id": client["partner_id"].id, "responsible_id": self.staff.id} | address]
        )
        with TestCase.assertRaises(self, ValidationError), self.env.cr.savepoint():
            site.with_user(director).action_unarchive()

        other.write({"public_address": False})
        site.with_user(director).action_unarchive()
        self.assertIn(site.id, home.production_targets(self.env))
        self.assertTrue(requests.create([work]))

    def test_archiving_asks_plainly_unless_the_site_may_be_on_a_server(self) -> None:
        site = cast(Any, self.accounts[0][1])
        body: dict[str, object] = {"lanes": [], "instances": [], "web_addresses": [], "read_at": datetime.now(UTC).isoformat()}

        def notice(*, seen: bool = False, unread: bool = False) -> str:
            errors = {"host_errors": {"server": "No answer"}} if unread else {}
            lanes = {(str(site.name), "testing"): site.id} if seen else {}
            snapshot = inventory.Snapshot(json.dumps(body | errors).encode(), {}, lanes, {}, {}, {})
            with patch.object(inventory, "read_snapshot", return_value=snapshot):
                return site.archive_notice()

        self.assertEqual(notice(), "")
        self.assertEqual(notice(unread=True), "")
        self.assertTrue(notice(seen=True))
        self.env["launchplane.lane.registration"].create([{"product_id": site.id, "name": "testing"}])
        self.assertEqual(notice(), "")
        self.assertTrue(notice(unread=True))

    def test_product_removal_cannot_turn_a_private_ticket_into_an_ordinary_ticket(self) -> None:
        (client, product), _ = self.accounts
        self._sign_in(client)
        ticket = self._file_report(product)
        self.assertEqual(ticket["launchplane_product_id"], product)
        with TestCase.assertRaises(self, ValidationError):
            ticket.write({"team_id": False})
        with TestCase.assertRaises(self, UserError):
            product.unlink()
        self.assertTrue(product.exists())
        self.assertEqual(ticket["launchplane_product_id"], product)

    def test_staff_and_admin_keep_their_grants_as_named_clients(self) -> None:
        client_group = self.env.ref("launchplane.group_client")
        other_client, other = self.accounts[1]
        self._sign_in(other_client)
        other_report = self._file_report(other)
        team = other["team_id"]
        for actor, model, record in (
            (self.staff, "helpdesk.ticket.team", team),
            (
                self._make_user("reports.director", "base.group_system"),
                "ir.config_parameter",
                self.env["ir.config_parameter"].search([], limit=1),
            ),
        ):
            self._sign_in(actor)
            self.assertEqual(self._rpc(model, "read", [record.ids, ["id"]])["result"], [{"id": record.id}])
            actor.write({"group_ids": [fields.Command.link(client_group.ids[0])]})
            self.env["launchplane.product"].create(
                [{"name": f"Product for {actor.id}", "client_id": actor["partner_id"].id, "responsible_id": actor.id}]
            )
            self._sign_in(actor)
            self.assertEqual(self._rpc(model, "read", [record.ids, ["id"]])["result"], [{"id": record.id}])
            self.assertEqual(self._rpc("launchplane.product", "read", [other.ids, ["name"]])["result"][0]["name"], other["name"])
            self.assertEqual(
                self._rpc("helpdesk.ticket", "read", [other_report.ids, ["name"]])["result"][0]["name"], other_report["name"]
            )
            self.assertIn(self.accounts[0][0]["partner_id"].id, self._rpc("res.partner", "search", [[]])["result"])
