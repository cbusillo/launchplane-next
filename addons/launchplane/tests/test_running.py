import json
from unittest.mock import patch

from odoo.tests import TransactionCase

from .. import inventory


class TestRunning(TransactionCase):
    def test_admin_lists_follow_each_read_and_allow_no_writes(self) -> None:
        admin = self.env.ref("base.user_admin")
        for action, collection, field in (
            ("action_lanes", "lanes", "lane"),
            ("action_instances", "instances", "container"),
            ("action_data_sets", "data_sets", "data_set"),
        ):
            model_name = self.env.ref(f"launchplane.{action}")["res_model"]
            model = self.env[model_name].with_user(admin)
            with self.subTest(action=action), patch.object(inventory, "read_running") as read:
                read.return_value = b'{"lanes": [], "instances": [], "data_sets": []}'
                self.assertEqual(model.search_count([]), 0)
                read.return_value = json.dumps({collection: [{field: "from-host"}]}).encode()
                self.assertEqual(model.search([])[field], "from-host")
                for operation in ("create", "write", "unlink"):
                    self.assertFalse(model.has_access(operation), operation)
