from typing import cast
from unittest import TestCase

from odoo import fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tests import Form, TransactionCase
from odoo.tools import mute_logger
from psycopg2.errors import CheckViolation

NOTES = "launchplane_private_notes"
PROFILE = "launchplane_profile_url"


class TestContacts(TransactionCase):
    def test_contact_form_switches_release_hours_in_one_save_each_way(self) -> None:
        calendar = self.env.company["resource_calendar_id"]
        contact = self.env["res.partner"].create({"name": "Client", "launchplane_release_calendar_id": calendar.id})
        with Form(contact, view="base.view_partner_form") as form:
            form.launchplane_release_calendar_id = self.env["resource.calendar"]
            form.launchplane_release_any_time = True
        self.assertTrue(contact["launchplane_release_any_time"])
        self.assertFalse(contact["launchplane_release_calendar_id"])
        with Form(contact, view="base.view_partner_form") as form:
            form.launchplane_release_any_time = False
            form.launchplane_release_calendar_id = calendar
        self.assertEqual(contact["launchplane_release_calendar_id"], calendar)
        self.assertFalse(contact["launchplane_release_any_time"])

    def test_release_any_time_cannot_override_a_business_calendar(self) -> None:
        contact = self.env["res.partner"].create(
            {"name": "Scheduled Client", "launchplane_release_calendar_id": self.env.company["resource_calendar_id"].id}
        )
        with cast(TestCase, self).assertRaises(CheckViolation), mute_logger("odoo.sql_db"):
            contact.write({"launchplane_release_any_time": True})
            contact.flush_recordset()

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

    def _merge(self, destination: models.BaseModel, sources: models.BaseModel, operator: models.BaseModel) -> None:
        wizard = (
            self.env["base.partner.merge.automatic.wizard"]
            .with_user(operator)
            .create(
                [
                    {
                        "partner_ids": [fields.Command.set((destination | sources).ids)],
                        "dst_partner_id": destination.id,
                    }
                ]
            )
        )
        # noinspection PyUnresolvedReferences
        wizard.action_merge()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]

    @staticmethod
    def _add_id(contact: models.BaseModel, system: str, identifier: str) -> models.BaseModel:
        return contact.env["external.id"].create(
            [
                {
                    "res_model": "res.partner",
                    "res_id": contact.id,
                    "system_id": contact.env.ref(f"launchplane.external_system_{system}").id,
                    "external_id": identifier,
                }
            ]
        )

    def test_native_contact_merge_keeps_all_private_notes_and_external_ids_on_the_survivor(self) -> None:
        director = self._user("merge.director", "base.group_system", "launchplane.group_director")
        operator = self._user("merge.operator", "base.group_system")
        destination, first, second = self.env["res.partner"].create(
            [
                {"name": "Survivor"},
                {"name": "First duplicate", NOTES: "First private detail"},
                {"name": "Second duplicate", NOTES: "Second private detail"},
            ]
        )
        github = self._add_id(first, "github", "merged-handle")
        people = self._add_id(second, "people", "merged-person")
        self._merge(destination, first | second, operator)
        survivor = destination.with_user(director)
        self.assertFalse((first | second).exists())
        self.assertEqual(survivor[NOTES], "First private detail\n\nSecond private detail")
        self.assertEqual(set(survivor["external_ids"].ids), set((github | people).ids))
        self.assertEqual(github[PROFILE], "https://github.com/merged-handle")

    def test_contact_merge_preserves_both_contacts_when_an_archived_id_conflicts(self) -> None:
        director = self._user("merge.conflict", "base.group_system", "launchplane.group_director")
        destination, source = self.env["res.partner"].create(
            [{"name": "Survivor", NOTES: "Destination detail"}, {"name": "Duplicate", NOTES: "Source detail"}]
        )
        original = self._add_id(destination, "github", "original-handle")
        incoming = self._add_id(source, "github", "incoming-handle")
        incoming.write({"active": False})
        with cast(TestCase, self).assertRaises(UserError), self.env.cr.savepoint():
            self._merge(destination, source, director)
        self.assertTrue(source.exists())
        self.assertEqual(destination[NOTES], "Destination detail")
        self.assertEqual(source[NOTES], "Source detail")
        self.assertEqual(original["res_id"], destination.id)
        self.assertEqual(incoming["res_id"], source.id)
        incoming.write({"resource": "alternate"})
        self._merge(destination, source, director)
        self.assertFalse(source.exists())
        self.assertEqual(destination[NOTES], "Destination detail\n\nSource detail")
        self.assertEqual(original["res_id"], destination.id)
        self.assertEqual(incoming["res_id"], destination.id)
        self.assertFalse(incoming["active"])

    def test_contact_form_loads_external_ids_and_the_github_profile_link(self) -> None:
        director = self._user("contact.director", "base.group_system", "launchplane.group_director")
        contact = self.env["res.partner"].with_user(director).create({"name": "Contact fixture"})
        github = self._add_id(contact, "github", "sample-handle")
        people = self._add_id(contact, "people", "sample-person")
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
        contact.write({NOTES: "Private fixture", "function": "Shared fixture"})
        self.assertIn(f'name="{NOTES}"', self._form(director))
        self.assertEqual(contact.read([NOTES])[0][NOTES], "Private fixture")
        self.assertNotIn('name="external_ids"', self._form(portal))
        for user in (staff, portal, admin):
            with self.subTest(user=user["login"]):
                visible = contact.with_user(user)
                self.assertNotIn(NOTES, self._form(user))
                self.assertNotIn(NOTES, visible.fields_get([NOTES]))
                self.assertEqual("Shared fixture", visible.read(["function"])[0]["function"])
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
        entry = self._add_id(other, "people", "outside-contact")
        self.assertNotIn('name="external_ids"', self._form(client))
        self.assertNotIn("external_ids_count", client["partner_id"].with_user(client).fields_get(["external_ids_count"]))
        with cast(TestCase, self).assertRaises(AccessError):
            entry.with_user(client).read(["external_id"])
        self.assertEqual(entry.with_user(staff).read(["external_id"])[0]["external_id"], "outside-contact")
