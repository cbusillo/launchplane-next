from typing import Any, cast
from unittest.mock import patch

from lxml import etree
from odoo import fields, models
from odoo.tests import TransactionCase


class TestObservationViews(TransactionCase):
    def test_observation_views_keep_odoo_metadata_without_reading_hosts(self) -> None:
        admin = self.env.ref("base.user_admin")
        group = self.env.ref("launchplane.group_client")
        client = self.env["res.users"].create(
            {"name": "Client", "login": "view-client", "group_ids": [fields.Command.set(group.ids)]}
        )
        self.env["launchplane.product"].create(
            [{"name": "assigned", "client_id": client["partner_id"].id, "responsible_id": admin.id}]
        )
        views = [(False, "form"), (False, "list")]
        for user in (admin, client):
            for name in ("launchplane.lane", "launchplane.instance", "launchplane.data.set"):
                model = cast(Any, self.env[name].with_user(user))
                with self.subTest(model=name, user=user.id), patch("odoo.addons.launchplane.inventory.read_snapshot") as read:
                    read.return_value.body = b'{"lanes":[],"instances":[],"data_sets":[]}'
                    with patch.object(type(model), "fields_get", models.Model.fields_get):
                        expected = model.get_views(views), model.fields_get()
                    read.reset_mock()
                    self.assertEqual((model.get_views(views), model.fields_get()), expected)
                    read.assert_not_called()
                    model.search_count([])
                    read.assert_called_once()

    def test_only_a_clients_activity_rows_stay_closed(self) -> None:
        client = self.env["res.users"].create(
            {
                "name": "Rows",
                "login": "rows-client",
                "group_ids": [fields.Command.set(self.env.ref("launchplane.group_client").ids)],
            }
        )
        form = self.env.ref("launchplane.product_form").id

        def opens(person: models.BaseModel) -> dict[str, bool]:
            sent = cast(Any, self.env["launchplane.product"].with_user(person)).get_views([(form, "form")])
            (rows,) = etree.fromstring(sent["views"]["form"]["arch"]).xpath("//field[@name='site_updates']")
            (table,), (cards,) = rows.xpath("list"), rows.xpath("kanban")
            return {"computer": table.get("no_open") != "1", "phone": cards.get("can_open") != "0"}

        # Odoo remembers the form it built last, so neither may get the other's.
        admin = self.env.ref("base.user_admin")
        for user, may in ((client, False), (admin, True), (client, False), (admin, True)):
            self.assertEqual(opens(user), {"computer": may, "phone": may})

    def test_an_open_row_offers_every_button_above_the_site_pages_tabs(self) -> None:
        site = cast(Any, self.env["launchplane.product"].with_user(self.env.ref("base.user_admin")))
        look = etree.fromstring(site.with_context(form_view_ref="launchplane.product_quick_look").get_view(view_type="form")["arch"])
        page = etree.fromstring(site.get_view(self.env.ref("launchplane.product_form").id, "form")["arch"])
        above = {button.get("name") for button in page.xpath("//button[not(ancestor::notebook)]")}
        self.assertTrue(above)
        self.assertEqual(above - {button.get("name") for button in look.iter("button")}, set())

    def test_a_site_page_opens_for_people_who_are_not_administrators(self) -> None:
        for group in ("launchplane.group_client", "launchplane.group_staff"):
            user = self.env["res.users"].create(
                {"name": group, "login": group, "group_ids": [fields.Command.set(self.env.ref(group).ids)]}
            )
            products = cast(Any, self.env["launchplane.product"].with_user(user))
            sent = products.get_views([(self.env.ref("launchplane.product_form").id, "form")])
            page = etree.fromstring(sent["views"]["form"]["arch"])
            shown = {field.get("name") for field in page.xpath("//field[not(ancestor::field)]")}
            with self.subTest(group=group):
                self.assertTrue(shown)
                self.assertFalse(shown - sent["models"]["launchplane.product"]["fields"].keys())
