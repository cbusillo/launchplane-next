# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from typing import Any

from lxml import html
from odoo import fields, models
from odoo.tests import HttpCase
from odoo.tests.common import new_test_user  # pyright: ignore[reportUnknownVariableType]


class TestTeamPortalScope(HttpCase):
    def _user(self, login: str, groups: str) -> models.BaseModel:
        return new_test_user(self.env, login=login, groups=groups)  # pyright: ignore[reportUnknownVariableType]

    def test_another_teams_customer_cannot_follow_its_private_conversation(self) -> None:
        customer = self._user("scope.customer", "base.group_portal")
        other = self._user("scope.other", "base.group_portal")
        staff = self._user("scope.agent", "helpdesk_mgmt.group_helpdesk_user")
        teams = self.env["helpdesk.ticket.team"]
        team = teams.create({"name": "Customer support", "portal_partner_id": customer["partner_id"].id})
        tickets: Any = self.env["helpdesk.ticket"]
        ticket = tickets.create({"name": "Customer ticket", "description": "Details", "team_id": team.id})
        ticket.message_subscribe(other["partner_id"].ids)
        self.assertIn(ticket, tickets.with_user(customer).search([]))
        self.assertNotIn(ticket, tickets.with_user(other).search([]))
        self.assertNotIn(team, teams.with_user(other).search([]))
        note = ticket.with_user(staff).message_post(
            body="Private staff conversation", subtype_xmlid="mail.mt_note", attachments=[("internal.txt", b"staff only")]
        )
        self.assertFalse(note.with_user(customer).has_access("read"))
        self.assertFalse(note.attachment_ids.with_user(customer).has_access("read"))
        self.assertTrue(note.attachment_ids.with_user(staff).has_access("read"))
        self.authenticate(customer["login"], customer["login"])  # pyright: ignore[reportUnknownMemberType]
        page = self.url_open(f"/my/ticket/{ticket.id}")  # pyright: ignore[reportUnknownMemberType]
        self.assertIn("Customer ticket", page.text)
        self.assertNotIn("internal.txt", page.text)
        link = f"/web/content/{note.attachment_ids.id}?download=true"
        self.assertEqual(self.url_open(link).status_code, 404)  # pyright: ignore[reportUnknownMemberType]
        self.authenticate(staff["login"], staff["login"])  # pyright: ignore[reportUnknownMemberType]
        self.assertEqual(self.url_open(link).content, b"staff only")  # pyright: ignore[reportUnknownMemberType]
        ordinary = teams.create({"name": "General support", "show_in_portal": True})
        self.assertIn(ordinary, teams.with_user(other).search([]))

    def test_signed_in_customers_cannot_read_a_tickets_internal_notes(self) -> None:
        customer = self._user("scope.noted", "base.group_user,helpdesk_mgmt_team_portal_scope.group_team_customer")
        portal = self._user("scope.portal", "base.group_portal")
        agent = self._user("scope.own", "helpdesk_mgmt.group_helpdesk_user_own")
        administrator = self._user("scope.admin", "base.group_user,base.group_system")
        teams = self.env["helpdesk.ticket.team"]
        tickets: Any = self.env["helpdesk.ticket"]
        for reader, sees_notes in ((customer, False), (portal, False), (agent, True), (administrator, True)):
            partner = (portal if reader == portal else customer)["partner_id"]
            team = teams.create({"name": "Noted", "portal_partner_id": partner.id, "user_ids": agent.ids})
            ticket = tickets.create(
                {"name": "Noted", "description": "Shared", "notes": "Staff only", "team_id": team.id, "user_id": agent.id}
            )
            self.authenticate(reader["login"], reader["login"])  # pyright: ignore[reportUnknownMemberType]
            for field, text, readable in (("description", "Shared", True), ("notes", "Staff only", sees_notes)):
                with self.subTest(reader=reader["login"], field=field):
                    params: dict[str, Any] = {
                        "model": "helpdesk.ticket",
                        "method": "read",
                        "args": [ticket.ids, [field]],
                        "kwargs": {},
                    }
                    answer = self.url_open(  # pyright: ignore[reportUnknownMemberType]
                        "/web/dataset/call_kw", json={"jsonrpc": "2.0", "method": "call", "id": 1, "params": params}
                    )
                    self.assertEqual(text in answer.text, readable)
                    self.assertEqual("odoo.exceptions.AccessError" in answer.text, not readable)

    def test_new_from_ticket_list_offers_only_customer_teams_and_retries_one_ticket(self) -> None:
        customer = self._user("scope.filing", "base.group_user,helpdesk_mgmt_team_portal_scope.group_team_customer")
        other = self._user("scope.separate", "base.group_portal")
        teams = self.env["helpdesk.ticket.team"]
        leader = self.env.ref("base.user_admin")
        own = teams.create({"name": "Support team", "portal_partner_id": customer["partner_id"].id, "user_id": leader.id})
        teams.create({"name": "Separate team", "portal_partner_id": other["partner_id"].id})
        self.env.company.write({"helpdesk_mgmt_portal_select_team": True})
        self.authenticate(customer["login"], customer["login"])  # pyright: ignore[reportUnknownMemberType]
        listing = self.url_open("/my/tickets")  # pyright: ignore[reportUnknownMemberType]
        entry = html.fromstring(listing.content).xpath("//form[button[@name='create_new_ticket']]/@action")
        self.assertEqual(len(entry), 1)
        page = self.url_open(entry[0])  # pyright: ignore[reportUnknownMemberType]
        form = html.fromstring(page.content).xpath("//form[.//select[@name='team']]")[0]
        choices = form.xpath(".//select[@name='team']/option[@value!='']/@value")
        self.assertEqual(choices, [str(own.id)])
        values = dict(form.form_values(), team=str(own.id), subject="New ticket", description="Filed in Helpdesk")
        first = self.url_open(form.action, data=values)  # pyright: ignore[reportUnknownMemberType]
        retry = self.url_open(form.action, data=values)  # pyright: ignore[reportUnknownMemberType]
        first.raise_for_status()
        self.assertEqual(first.url, retry.url)
        tickets: Any = self.env["helpdesk.ticket"].search([("team_id", "=", own.id)])
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets.user_id, leader)
        self.assertEqual(tickets.activity_ids.user_id, leader)
        group = self.env.ref("helpdesk_mgmt_team_portal_scope.group_team_customer")
        customer.write({"group_ids": [fields.Command.unlink(group.ids[0])]})
        self.assertFalse(teams.with_user(customer).search([("id", "=", own.id)]))
        self.assertFalse(tickets.with_user(customer).search([("team_id", "=", own.id)]))
