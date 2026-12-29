from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import call, patch

from odoo import fields
from odoo.tests import TransactionCase

from launchplane.instance import BACK_SOON
from launchplane.judge import Work
from launchplane.telling import TO_PUT_BACK

from ..release_actions import under_way

# The order one ordinary release of an Odoo site recorded, and the second of each.
ORDINARY = (
    (0, "make the database volume of the data set copy"),
    (7, ("route", BACK_SOON)),
    (11, ("stop", "old")),
    (14, "stop the database old-database"),
    (17, "copy the data set live to copy"),
    (20, "check the release PBS backup of live"),
    (28, ("start", "new-update")),
    (37, ("remove", "new-update")),
    (38, "update the data of copy in new-update"),
    (39, ("start", "new")),
    (47, "check new at /web/login"),
    (51, ("stop", "new")),
    (59, "seal the overlay for copy"),
    (62, "merge the overlay for copy"),
    (65, ("start", "new-plain")),
    (76, "check new-plain at /web/login"),
    (78, ("route", "new-plain")),
    (80, ("start", "new-plain-background-service")),
    (90, "watch the background service new-plain-background-service stay up"),
    (91, ("stop", "old")),
    (92, ("remove", "old")),
    (94, "delete the data set copy"),
)
type Did = str | tuple[str, str]


class TestReleaseActions(TransactionCase):
    def setUp(self) -> None:
        super().setUp()
        admin = self.env.ref("base.user_admin")
        self.site: Any = self.env["launchplane.product"].create(
            [
                {
                    "name": "example",
                    "client_id": admin["partner_id"].id,
                    "responsible_id": admin.id,
                    "description": {"health_path": "/", "database": {"image": "postgres:18"}},
                }
            ]
        )
        self.began = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=3)

    def release(self, **values: object) -> Any:  # noqa: ANN401
        common = {"product_id": self.site.id, "product": self.site.name, "work": Work.MOVE, "lane": "production"}
        attempts = [fields.Command.create({})]
        self.env.flush_all()
        return self.env["launchplane.request"].create(
            [common | {"stands": "working", "release_original": "old", "attempt_ids": attempts} | values]
        )

    def record(self, job: Any, second: int, did: Did, *, confirmed: bool = True, error: str | bool = False) -> Any:  # noqa: ANN401
        at = self.began + timedelta(seconds=second)
        values: dict[str, Any] = {"attempt_id": job.attempt_ids[-1:].id, "error": error}
        if isinstance(did, str):
            values["did"] = did
        else:
            verb, target = did
            route = verb == "route"
            values["did"] = f"send example.com to {target}" if route else f"{verb} {target}"
            values["action"] = {"web_address": "example.com", "to": target} if route else {"verb": verb, "container": target}
            values["outcome"] = {"made": True, "at": at.isoformat()} if confirmed else {}
        event = self.env["launchplane.event"].create([values])
        self.env.cr.execute("UPDATE launchplane_event SET create_date = %s WHERE id = %s", (at, event.id))  # pyright: ignore[reportUnknownMemberType]
        event.invalidate_recordset(["create_date"])
        return event

    def test_the_line_changes_only_when_the_release_starts_something_else(self) -> None:
        job, line = self.release(), ""
        changed: list[int] = []
        with patch.object(type(self.env["res.groups"]), "_bus_send") as told:
            for second, did in ORDINARY:
                self.record(job, second, did)
                if (now := under_way(job)) != line:
                    changed.append(second)
                    line = now
        self.assertEqual(changed, [7, 28, 39, 47, 65, 76, 78, 80, 91])
        self.assertEqual(told.call_args_list, [call("launchplane.step", job.ids)] * len(changed))

    def test_a_route_change_nobody_confirmed_does_not_say_the_site_closed_or_opened(self) -> None:
        job = self.release()
        closing = self.record(job, 1, ("route", BACK_SOON), confirmed=False)
        self.assertFalse(under_way(job))
        closing.write({"outcome": {"read_back_at": self.began.isoformat()}})
        copying = under_way(job)
        self.assertTrue(copying)
        opening = self.record(job, 9, ("route", "new"), confirmed=False)
        self.assertNotIn(under_way(job), ("", copying))
        opening.write({"outcome": {"made": True, "at": self.began.isoformat()}})
        self.assertFalse(under_way(job))

    def test_every_way_back_to_the_old_version_reads_the_same_until_it_is_back(self) -> None:
        for back in (("start", "old"), ("route", "old"), f"start the database old-database{TO_PUT_BACK}"):
            with self.subTest(back=back):
                job = self.release()
                for second, did in ORDINARY[:10]:
                    self.record(job, second, did)
                testing = under_way(job)
                self.record(job, 47, "check new at /web/login", error="It did not answer.")
                self.assertEqual(under_way(job), testing, "A failed check alone does not put anything back.")
                self.record(job, 48, back, confirmed=False)
                self.assertEqual(under_way(job), "Putting the old version back.")
                self.record(job, 60, ("route", "old"))
                self.assertFalse(under_way(job))
                job.stands = "failed"

    def test_a_key_change_and_going_back_never_speak_of_a_new_version(self) -> None:
        live = self.release(stands="done")
        for values in ({"settings_source_id": live.id}, {"rollback_of_id": live.id, "rollback_to_id": live.id}):
            job, said = self.release(**values), set[str]()
            for second, did in ORDINARY:
                self.record(job, second, did)
                said.add(under_way(job))
            self.assertFalse([line for line in said if "new version" in line or "old version" in line])
            job.stands = "done"
