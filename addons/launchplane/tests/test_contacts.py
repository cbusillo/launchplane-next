from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from odoo import fields, models
from odoo.addons.iap.tools import iap_tools  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.modules import module
from odoo.tests import TransactionCase

NOTES = "launchplane_private_notes"
PROFILE = "launchplane_profile_url"
# No real account has an ID that starts with zero.
DISCORD = "000000000000000042"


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
        discord = self._add_id(second, "discord", DISCORD)
        self._merge(destination, first | second, operator)
        survivor = destination.with_user(director)
        self.assertFalse((first | second).exists())
        self.assertEqual(survivor[NOTES], "First private detail\n\nSecond private detail")
        self.assertEqual(set(survivor["external_ids"].ids), set((github | discord).ids))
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

    def test_contact_form_loads_external_ids_and_their_profile_links(self) -> None:
        director = self._user("contact.director", "base.group_system", "launchplane.group_director")
        contact = self.env["res.partner"].with_user(director).create({"name": "Contact fixture"})
        github = self._add_id(contact, "github", "sample-handle")
        discord = self._add_id(contact, "discord", f" {DISCORD} ")
        form = self._form(director)
        self.assertIn('name="external_ids"', form)
        self.assertIn(f'name="{PROFILE}" widget="url"', form)
        contact.invalidate_recordset(["external_ids"])
        self.assertEqual(contact["external_ids"], github | discord)
        self.assertEqual(contact["external_ids"].mapped("external_id"), [DISCORD, "sample-handle"])
        self.assertEqual(github[PROFILE], "https://github.com/sample-handle")
        self.assertEqual(discord[PROFILE], f"https://discord.com/users/{DISCORD}")

    def test_a_discord_user_name_is_refused_with_the_way_to_find_the_id(self) -> None:
        contact = self.env["res.partner"].create({"name": "Contact fixture"})
        for typed in (" ", "sample.name", "@sample", DISCORD[:16], f"{DISCORD}000", f"<@{DISCORD}>"):
            with self.subTest(typed=typed), cast(TestCase, self).assertRaisesRegex(ValidationError, "not the user name"):
                self._add_id(contact, "discord", typed)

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
        entry = self._add_id(other, "discord", DISCORD)
        self.assertNotIn('name="external_ids"', self._form(client))
        self.assertNotIn("external_ids_count", client["partner_id"].with_user(client).fields_get(["external_ids_count"]))
        with cast(TestCase, self).assertRaises(AccessError):
            entry.with_user(client).read(["external_id"])
        self.assertEqual(entry.with_user(staff).read(["external_id"])[0]["external_id"], DISCORD)

    def test_a_contact_never_tells_a_client_its_ids_whichever_call_they_make(self) -> None:
        director = self._user("calls.director", "base.group_system", "launchplane.group_director")
        client = self._user("calls.client", "launchplane.group_client")
        contact = client["partner_id"]
        self._add_id(contact, "discord", DISCORD)
        calls: dict[str, tuple[object, ...]] = {
            "get_external_id_record": ("discord",),
            "get_external_system_id": ("discord",),
            "get_external_url": ("discord", "profile", "default"),
            "search_by_external_id": ("discord", DISCORD),
            "map_by_external_id": ("discord", [DISCORD]),
            "domain_by_external_id": ("discord", DISCORD),
            "domain_by_external_ids": ("discord", [DISCORD]),
        }
        for name, arguments in calls.items():
            with self.subTest(call=name):
                self.assertTrue(getattr(contact.with_user(director), name)(*arguments))
                with cast(TestCase, self).assertRaises(AccessError):
                    getattr(contact.with_user(client), name)(*arguments)

    def test_a_typed_name_never_leaves_for_odoos_servers(self) -> None:
        contacts: Any = self.env["res.partner"]
        with patch.object(module, "current_test", new=False), patch.object(iap_tools, "iap_jsonrpc") as asked:
            self.assertEqual(contacts.autocomplete_by_name("Example Client", False), [])
            self.assertEqual(contacts.autocomplete_by_vat("US123456789", False), [])
            self.assertEqual(contacts.enrich_by_domain("client.example"), {})
        asked.assert_not_called()
        self.assertFalse(self.env["iap.account"].search_count([("service_name", "=", "partner_autocomplete")]))
