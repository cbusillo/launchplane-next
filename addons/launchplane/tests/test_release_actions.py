from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import call, patch

from odoo import fields
from odoo.tests import TransactionCase

from launchplane.instance import BACK_SOON
from launchplane.judge import Work
from launchplane.telling import TO_PUT_BACK

from ..release_actions import RecordedRelease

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

    @staticmethod
    def now(job: Any) -> str:  # noqa: ANN401
        return RecordedRelease(job).now

    def test_the_line_changes_only_when_the_release_starts_something_else(self) -> None:
        job, line = self.release(), ""
        agreed = {7: "Copying the data.", 28: "Updating the copy.", 39: "Testing the new version.", 76: "Opening the site."}
        changed: list[int] = []
        for second, did in ORDINARY:
            self.record(job, second, did)
            if (now := self.now(job)) != line:
                changed.append(second)
                line = now
            self.assertEqual(now, agreed.get(second, now))
        self.assertEqual(changed, [7, 17, 28, 39, 47, 65, 76, 78, 80, 91])

    def test_each_action_and_its_answer_reach_the_pages_of_administrators_for_a_release_only(self) -> None:
        job, testing = self.release(), self.release(lane="testing")
        with patch.object(type(self.env["res.groups"]), "_bus_send", autospec=True) as told:
            self.record(testing, 1, ("start", "new"))
            self.assertFalse(told.call_args_list)
            opening = self.record(job, 1, ("route", "new"), confirmed=False)
            opening.write({"outcome": {"made": True, "at": self.began.isoformat()}})
        self.assertEqual(told.call_args_list, [call(self.env.ref("base.group_system"), "launchplane.step", job.ids)] * 2)

    def test_a_route_change_nobody_confirmed_does_not_say_the_site_closed_or_opened(self) -> None:
        job = self.release()
        closing = self.record(job, 1, ("route", BACK_SOON), confirmed=False)
        self.assertFalse(self.now(job))
        closing.write({"outcome": {"read_back_at": self.began.isoformat()}})
        copying = self.now(job)
        self.assertTrue(copying)
        opening = self.record(job, 9, ("route", "new"), confirmed=False)
        self.assertNotIn(self.now(job), ("", copying))
        opening.write({"outcome": {"made": True, "at": self.began.isoformat()}})
        self.assertFalse(self.now(job))

    def test_a_refusal_or_a_new_attempt_ends_what_the_line_said(self) -> None:
        endings: tuple[tuple[Did, str | bool], ...] = (
            ("check new at /web/login", "It did not answer."),
            (("start", "new-plain"), "Docker refused."),
            (("route", "new"), "The gate refused."),
            ("give the copy up: It did not answer.", False),
        )
        for did, error in endings:
            with self.subTest(did=did):
                job = self.release()
                for second, before in ORDINARY[:10]:
                    self.record(job, second, before)
                self.assertTrue(self.now(job))
                self.record(job, 47, did, confirmed=False, error=error)
                self.assertFalse(self.now(job))
                job.stands = "failed"
        job = self.release()
        for second, before in ORDINARY[:10]:
            self.record(job, second, before)
        job.write({"attempt_ids": [fields.Command.create({})]})
        self.assertFalse(self.now(job))

    def test_every_way_back_to_the_old_version_reads_the_same_until_it_is_back(self) -> None:
        returning, jobs = set[str](), set[str]()
        for back in (("start", "old"), ("start", "old-background-service"), ("route", "old"), f"start old-database{TO_PUT_BACK}"):
            job = self.release()
            for second, did in ORDINARY[:10]:
                self.record(job, second, did)
            forward = self.now(job)
            self.record(job, 48, back, confirmed=False)
            returning.add(self.now(job))
            self.record(job, 60, ("route", "old"))
            self.assertNotIn(self.now(job), {"", forward, *returning})
            self.record(job, 61, ("start", "old-background-service"))
            jobs.add(self.now(job))
            job.stands = "failed"
        self.assertEqual((len(returning), len(jobs)), (1, 1))
        self.assertFalse(returning & jobs)

    def test_a_route_change_is_still_under_way_until_the_site_is_seen_online(self) -> None:
        job = self.release()
        for to in ("old", "new"):
            job.release_pause_observed_at = False
            self.record(job, 1, ("route", BACK_SOON))
            self.record(job, 9, ("route", to), confirmed=False)
            sent = self.now(job)
            self.record(job, 10, ("route", to))
            self.assertNotEqual(self.now(job), sent)
            job.release_pause_observed_at = self.began
            self.assertEqual(self.now(job), sent)

    def test_a_second_try_after_the_old_version_came_back_reads_like_the_first(self) -> None:
        tried = (*ORDINARY[:10], (48, ("start", "old")), (55, ("route", "old")))
        job, said = self.release(), list[str]()
        for second, did in tried * 2:
            self.record(job, second, did)
            said.append(self.now(job))
        self.assertEqual(said[1 : len(tried)], said[len(tried) + 1 :])

    def test_a_product_named_after_a_destination_is_still_tested(self) -> None:
        job = self.release()
        self.record(job, 1, ("start", "shop-destination-service-production-1a2b3c"))
        tested = self.now(job)
        self.record(job, 2, ("start", "shop-production-1a2b3c-destination-2"))
        self.assertNotIn(self.now(job), ("", tested))

    def test_a_key_change_and_going_back_never_speak_of_a_new_version(self) -> None:
        live = self.release(stands="done")
        without_update = (*ORDINARY[:6], *ORDINARY[9:])
        for values in ({"settings_source_id": live.id}, {"rollback_of_id": live.id, "rollback_to_id": live.id}):
            job, said = self.release(**values), list[str]()
            for second, did in without_update:
                self.record(job, second, did)
                said.append(self.now(job))
            self.assertGreater(len(set(filter(None, said))), 5)
            self.assertFalse([line for line in said if "new version" in line or "old version" in line])
            job.stands = "done"
