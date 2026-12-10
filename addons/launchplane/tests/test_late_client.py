from typing import Any
from unittest import TestCase

from odoo import models
from odoo.exceptions import AccessDenied
from odoo.tests import TransactionCase
from odoo.tools import SQL

from ..contact_references import reference_fields, reference_tables


class TestLateClient(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        self.provider = self.env["auth.oauth.provider"].create(
            {
                "name": "Authentik",
                "auth_endpoint": "https://id.example.test/authorize",
                "validation_endpoint": "https://id.example.test/userinfo",
                "body": "Company sign-in",
            }
        )
        self.email = "late-client@example.test"
        self.products = self.env["launchplane.product"]
        self.users: Any = self.env["res.users"]
        self.contacts: Any = self.env["res.partner"]
        self.user: Any = self._signin(client=False)
        self.old = self.user.partner_id

    def _signin(self, *, client: bool = True, verified: bool = True, email: str | None = None) -> models.BaseModel:
        login = self.users._auth_oauth_signin(
            self.provider.id,
            {
                "sub": "late-company-account",
                "name": "Login name",
                "groups": ["Launchplane Clients"] if client else [],
                "email": email or self.email,
                "email_verified": verified,
            },
            {"state": "{}", "access_token": "fixture-client" if client else "fixture-before-group"},
        )
        return self.users.search([("login", "=", login)])

    def _product(self, email: str) -> models.BaseModel:
        contact = self.contacts.create({"name": "Named Client", "email": email, "phone": "5550100"})
        return self.products.create(
            {"name": f"Product for {contact.id}", "client_id": contact.id, "responsible_id": self.env.ref("base.user_admin").id}
        )

    def _release_fixture_references(self) -> None:
        self.old.image_1920 = False
        self.env["discuss.channel.member"].search([("partner_id", "=", self.old.id)]).unlink()
        self.env["mail.followers"].search([("partner_id", "=", self.old.id)]).unlink()
        self.env["mail.message"].search([("model", "=", "res.partner"), ("res_id", "=", self.old.id)]).unlink()

    def test_late_claim_links_same_login_and_removes_unreferenced_fallback_contact(self) -> None:
        self.env.cr.execute(SQL("LOCK TABLE %s IN SHARE MODE", reference_tables(reference_fields(self.env))))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        product = self._product(self.email.upper())
        self._release_fixture_references()
        before = self.users.search_count([])
        signed_in: Any = self._signin()
        self.assertEqual(signed_in, self.user)
        self.assertEqual(signed_in.partner_id, product["client_id"])
        self.assertEqual(self.products.with_user(signed_in).search([]), product)
        self.assertEqual(self.users.search_count([]), before)
        self.assertFalse(self.old.exists())
        self.assertEqual((product["client_id"].name, product["client_id"].phone), ("Named Client", "5550100"))

    def _assert_denied(self, verified: bool = True) -> None:
        before = (self.contacts.search_count([]), self.users.search_count([]), self.user.oauth_access_token)
        with TestCase.assertRaises(self, AccessDenied):
            self._signin(verified=verified)
        self.assertEqual(self.user.partner_id, self.old)
        self.assertNotIn(self.env.ref("launchplane.group_client"), self.user.all_group_ids)
        self.assertEqual((self.contacts.search_count([]), self.users.search_count([]), self.user.oauth_access_token), before)

    def test_late_claim_without_a_named_match_cannot_link_or_create(self) -> None:
        self._assert_denied()

    def test_late_claim_with_two_named_matches_cannot_link_or_create(self) -> None:
        self._product(self.email)
        self._product(self.email.upper())
        self._assert_denied()

    def test_late_claim_with_unverified_email_cannot_link_or_create(self) -> None:
        self._product(self.email)
        self._assert_denied(verified=False)

    def test_late_claim_never_moves_named_client_on_a_later_signin(self) -> None:
        original = self._product(self.email)
        other = self._product("changed@example.test")
        self.assertEqual(self._signin()["partner_id"], original["client_id"])
        self.assertEqual(self._signin(email=other["client_id"].email)["partner_id"], original["client_id"])
        self.assertEqual(self._signin(email=other["client_id"].email, verified=False)["partner_id"], original["client_id"])
        self.assertEqual(self.products.with_user(self.user).search([]), original)
        previous = self.user.partner_id
        original.write({"client_id": other["client_id"].id})
        self.assertEqual(self._signin(email=other["client_id"].email)["partner_id"], previous)

    def test_late_claim_keeps_contact_with_a_business_reference(self) -> None:
        product = self._product(self.email)
        self._release_fixture_references()
        child = self.contacts.create({"name": "Business reference", "parent_id": self.old.id})
        self.assertEqual(self._signin()["partner_id"], product["client_id"])
        self.assertEqual(child.parent_id, self.old)
        self.assertTrue(self.old.exists())

    def test_late_claim_keeps_contact_with_an_attachment(self) -> None:
        product = self._product(self.email)
        self._release_fixture_references()
        file = self.env["ir.attachment"].create(
            {"name": "contact.txt", "raw": b"contact evidence", "res_model": "res.partner", "res_id": self.old.id}
        )
        self.assertEqual(self._signin()["partner_id"], product["client_id"])
        self.assertTrue(self.old.exists())
        self.assertEqual(file["res_id"], self.old.id)
        self.assertEqual(bytes(file["raw"]), b"contact evidence")

    def test_late_claim_keeps_contact_used_by_an_odoo_action(self) -> None:
        product = self._product(self.email)
        self._release_fixture_references()
        action = self.env["ir.actions.act_window"].create(
            {"name": "Open contact", "res_model": "res.partner", "res_id": self.old.id}
        )
        self.assertEqual(self._signin()["partner_id"], product["client_id"])
        self.assertTrue(self.old.exists())
        self.assertEqual(action["res_id"], self.old.id)

    def test_late_claim_keeps_contact_selected_in_a_ticket_property(self) -> None:
        product = self._product(self.email)
        self._release_fixture_references()
        team = self.env["helpdesk.ticket.team"].create(
            {
                "name": "Property test",
                "ticket_properties": [
                    {"name": "school", "type": "many2one", "string": "School contact", "comodel": "res.partner"},
                ],
            }
        )
        ticket = self.env["helpdesk.ticket"].create(
            {"name": "School repair", "description": "Fixture", "team_id": team.id, "properties": {"school": self.old.id}}
        )
        self.assertEqual(self._signin()["partner_id"], product["client_id"])
        self.assertTrue(self.old.exists())
        self.assertEqual(ticket["properties"]["school"], self.old)

    def test_late_claim_keeps_contact_selected_as_a_default(self) -> None:
        product = self._product(self.email)
        self._release_fixture_references()
        defaults: Any = self.env["ir.default"]
        defaults.set("helpdesk.ticket", "partner_id", self.old.id)
        self.assertEqual(self._signin()["partner_id"], product["client_id"])
        self.assertTrue(self.old.exists())

    def test_late_claim_leaves_a_manually_assigned_contact_intact(self) -> None:
        product = self._product(self.email)
        manual = self.contacts.create({"name": "Manually assigned contact"})
        self.user.write({"partner_id": manual.id})
        self.old = manual
        self._release_fixture_references()
        self.assertEqual(self._signin()["partner_id"], product["client_id"])
        self.assertTrue(manual.exists())
