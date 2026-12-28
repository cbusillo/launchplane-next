from typing import cast
from unittest import TestCase

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase


class TestPeople(TransactionCase):
    def test_machine_cannot_grant_access_or_become_a_human_release_caller(self) -> None:
        raises = cast(TestCase, self).assertRaises
        group = self.env.ref("launchplane.group_agent")
        agent = self.env["res.users"].create(
            {"name": "Move worker", "login": "move-test", "group_ids": [fields.Command.set(group.ids)]}
        )
        internal = self.env.ref("base.group_system")
        with raises(AccessError):
            internal.with_user(agent).write({"user_ids": [fields.Command.link(agent.ids[0])]})
        with raises(AccessError):
            agent.with_user(agent).write({"group_ids": [fields.Command.link(internal.ids[0])]})
        for human_group in (internal, self.env.ref("launchplane.group_client")):
            with self.subTest(group=human_group.id), raises(ValidationError):
                agent.write({"group_ids": [fields.Command.link(human_group.ids[0])]})
        request = self.env["launchplane.request"].with_user(agent)
        with raises(AccessError):
            request.create({"product": "demo", "lane": "production", "build": "new", "work": "moving", "asked_by": "someone else"})

    def test_reusing_a_product_name_keeps_its_earlier_history_private(self) -> None:
        admin = self.env.ref("base.user_admin")
        group = self.env.ref("launchplane.group_client")
        client = self.env["res.users"].create(
            {"name": "New Client", "login": "new-history-client", "group_ids": [fields.Command.set(group.ids)]}
        )
        products = self.env["launchplane.product"]
        values = {"name": "reused", "client_id": admin["partner_id"].id, "responsible_id": admin.id}
        original = products.create(values)
        request = self.env["launchplane.request"].create(
            {
                "product_id": original.id,
                "product": "reused",
                "lane": "testing",
                "work": "moving",
                "asked_by": "fixture",
                "stands": "done",
            }
        )
        request.write({"product_id": False})
        original.unlink()
        replacement = products.create(values | {"client_id": client["partner_id"].id})
        self.assertTrue(replacement.with_user(client).has_access("read"))
        self.assertTrue(request.exists())
        self.assertFalse(request["product_id"])
        self.assertFalse(request.with_user(client).has_access("read"))

    def test_replacing_a_registration_separates_queued_work_and_idempotency_keys(self) -> None:
        from contextlib import nullcontext
        from unittest.mock import Mock, patch

        from launchplane.judge import Work
        from launchplane.product import ProductError
        from launchplane.record import Asked, Gate, Refused

        from ..store import RequestStore

        admin = self.env.ref("base.user_admin")
        products = self.env["launchplane.product"]
        values = {"name": "same-site", "client_id": admin["partner_id"].id, "responsible_id": admin.id}
        original = products.create(values)
        store = RequestStore(self.env.registry, Mock(spec=Gate))
        asked = Asked(product="same-site", lane="testing", build="site:a", work=Work.MOVE)
        raises = cast(TestCase, self).assertRaises
        with patch.object(store, "transaction", return_value=nullcontext(self.env)):
            first = store.admit(asked, self.env.user["id"], "old request")
            self.env["launchplane.request"].browse(first.id).write({"product_id": False})
            self.env["launchplane.lane.registration"].search([("product_id", "=", original.id)]).unlink()
            original.unlink()
            products.create(values | {"description": {"health_path": "/second"}})
            with raises(ProductError):
                store.product_for_move(first.generation)
            with raises(Refused):
                store.admit(asked, self.env.user["id"], "old request")
            later = store.admit(asked, self.env.user["id"], "new request")
            self.assertNotEqual(first.id, later.id)
            self.assertEqual(store.product_for_move(later.generation).health_path, "/second")
            self.assertEqual(store.admit(asked, self.env.user["id"], "new request").id, later.id)
            self.assertFalse(self.env["launchplane.request"].browse(first.id)["replaced_by_id"])
