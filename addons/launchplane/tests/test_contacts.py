from typing import cast
from unittest import TestCase

from odoo import fields, models
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase

NOTES = "launchplane_private_notes"
PROFILE = "launchplane_profile_url"


class TestContacts(TransactionCase):
    def _user(self, login: str, *groups: str) -> models.BaseModel:
        return self.env["res.users"].create(
            {
                "name": login,
                "login": login,
                "group_ids": [fields.Command.set([group_id for group in groups for group_id in self.env.ref(group).ids])],
            }
        )

    def _form(self, user: models.BaseModel) -> str:
        contacts = self.env["res.partner"].with_user(user)
        # noinspection PyUnresolvedReferences
        return cast(
            str,
            contacts.get_view(self.env.ref("base.view_partner_form").id, "form")["arch"],  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        )

    def test_contact_form_loads_external_ids_and_the_github_profile_link(self) -> None:
        director = self._user("contact.director", "base.group_system", "launchplane.group_director")
        contact = self.env["res.partner"].with_user(director).create({"name": "Contact fixture"})
        github, people = (
            self.env["external.id"]
            .with_user(director)
            .create(
                [
                    {
                        "res_model": "res.partner",
                        "res_id": contact.id,
                        "system_id": self.env.ref(f"launchplane.external_system_{system}").id,
                        "external_id": identifier,
                    }
                    for system, identifier in (("github", "sample-handle"), ("people", "sample-person"))
                ]
            )
        )
        form = self._form(director)
        self.assertIn('name="external_ids"', form)
        self.assertIn(f'name="{PROFILE}" widget="url"', form)
        contact.invalidate_recordset(["external_ids"])
        self.assertEqual(contact["external_ids"], github | people)
        self.assertEqual(contact["external_ids"].mapped("external_id"), ["sample-handle", "sample-person"])
        self.assertEqual(github[PROFILE], "https://github.com/sample-handle")
        self.assertFalse(people[PROFILE])

    def test_private_notes_do_not_reach_other_users_through_the_form_or_contact_api(self) -> None:
        director = self._user("notes.director", "base.group_system", "launchplane.group_director")
        portal = self._user("notes.portal", "base.group_portal")
        staff = self._user("notes.staff", "launchplane.group_staff")
        agent = self._user("notes.agent", "launchplane.group_agent")
        admin = self._user("notes.admin", "base.group_system")
        contact = portal["partner_id"].with_user(director)
        contact.write({NOTES: "Private fixture", "comment": "Shared fixture"})
        self.assertIn(f'name="{NOTES}"', self._form(director))
        self.assertEqual(contact.read([NOTES])[0][NOTES], "Private fixture")
        self.assertNotIn('name="external_ids"', self._form(portal))
        for user in (staff, portal, admin):
            with self.subTest(user=user["login"]):
                visible = contact.with_user(user)
                self.assertNotIn(NOTES, self._form(user))
                self.assertNotIn(NOTES, visible.fields_get([NOTES]))
                self.assertIn("Shared fixture", visible.read(["comment"])[0]["comment"])
                with cast(TestCase, self).assertRaises(AccessError):
                    visible.read([NOTES])
                with cast(TestCase, self).assertRaises(AccessError):
                    visible.write({NOTES: "Rejected update"})
                with cast(TestCase, self).assertRaises(AccessError):
                    visible.search([(NOTES, "=", "Private fixture")])
        with cast(TestCase, self).assertRaises(AccessError):
            self._form(agent)
        with cast(TestCase, self).assertRaises(AccessError):
            contact.with_user(agent).read([NOTES])
        with cast(TestCase, self).assertRaises(AccessError):
            contact.with_user(agent).write({NOTES: "Rejected update"})

    def test_client_access_to_contacts_does_not_expose_the_external_id_directory(self) -> None:
        client = self._user("ids.client", "launchplane.group_client")
        staff = self._user("ids.staff", "launchplane.group_staff")
        other = self.env["res.partner"].create({"name": "Outside the Client workspace"})
        entry = self.env["external.id"].create(
            {
                "res_model": "res.partner",
                "res_id": other.id,
                "system_id": self.env.ref("launchplane.external_system_people").id,
                "external_id": "outside-contact",
            }
        )
        self.assertNotIn('name="external_ids"', self._form(client))
        self.assertNotIn("external_ids_count", client["partner_id"].with_user(client).fields_get(["external_ids_count"]))
        with cast(TestCase, self).assertRaises(AccessError):
            entry.with_user(client).read(["external_id"])
        self.assertEqual(entry.with_user(staff).read(["external_id"])[0]["external_id"], "outside-contact")
