from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import call, patch

from lxml import etree
from odoo import fields, models
from odoo.tests import TransactionCase

from launchplane.guest_backup import OTHER_BACKUP
from launchplane.instance import BACK_SOON
from launchplane.judge import Work
from launchplane.steps import Outcome
from launchplane.telling import TO_PUT_BACK

from .. import requests
from ..recovery import eastern
from ..release_actions import RecordedRelease
from ..release_box import release_steps
from ..requests import LATE
from ..site_history import tell_outcome, tell_steps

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
        self.began = datetime(2026, 12, 3, 17)  # noqa: DTZ001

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

    @patch.object(requests, "executor_running", return_value=True)
    def test_another_backup_in_the_way_is_what_the_line_and_the_page_say(self, _running: object) -> None:
        job = self.release(release_backup_task="UPID:node:0001:0002:6930A0F0:vzdump:200:user:")
        self.record(job, 1, ("start", "new"))
        job.attempt_ids.ended = "unfinished"
        self.assertEqual(release_steps(job)[1], "Testing the new version.")
        self.assertEqual(tell_steps(job)["backup"][0], "Under way")
        job.write({"error": OTHER_BACKUP, "waiting_for": "Launchplane"})
        self.assertEqual(release_steps(job)[1], OTHER_BACKUP)
        self.assertEqual(tell_steps(job)["backup"][0], "Waiting")
        self.assertEqual(tell_outcome(job), OTHER_BACKUP)

    @patch.object(requests, "executor_running", return_value=True)
    def test_a_planned_or_late_release_has_no_steps_and_its_page_says_what_it_waits_for(self, _running: object) -> None:
        at = datetime.now(UTC).replace(tzinfo=None, microsecond=0) + timedelta(hours=5)
        client = self.site["client_id"].id
        waits: dict[str, Any] = {"stands": "waiting", "waiting_for": "Release window", "attempt_ids": [], "release_original": False}
        review = self.env["launchplane.release.review"].create(
            [
                {
                    "product_id": self.site.id,
                    "client_id": client,
                    "testing_id": self.release(lane="testing", stands="done").id,
                    "build": "example",
                    "changes": "Faster search",
                    "invited_at": self.began,
                    "decision": "accept",
                }
            ]
        )
        job = self.release(release_review_id=review.id, release_client_id=client, release_at=at, retry_at=at, **waits)
        self.assertEqual(tell_steps(job), {})
        self.assertIn(f"Goes live {eastern(at, show_date=True)}.", tell_outcome(job))
        passed = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=20)
        job.write({"release_at": passed, "retry_at": passed})
        self.assertIn("Waiting its turn.", tell_outcome(job), "Other work is still ahead of it.")
        why = f"{LATE} Updates were paused."
        job.write({"release_at": at - timedelta(hours=9), "retry_at": False, "error": why})
        self.assertEqual(tell_steps(job), {})
        self.assertIn(why, tell_outcome(job))
        self.assertIn("pick a new time.", tell_outcome(job).lower())
        self.assertFalse(self.site.site_step_now)
        job.stands = "replaced"
        job.replaced_by_id = following = self.release(release_review_id=review.id, **waits)
        self.assertEqual(tell_outcome(job), f"{LATE} Continues in the next update.")
        following.release_review_id = review.copy()
        self.assertEqual(tell_outcome(job), "Replaced by a newer one.")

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

    def seconds_told(self, job: Any) -> dict[str, list[int]]:  # noqa: ANN401
        def second(line: str) -> int:
            clock = datetime.strptime(line.split("  ")[0], "%I:%M:%S %p")  # noqa: DTZ007
            began = datetime.strptime(eastern(self.began, show_seconds=True).rpartition(" at ")[2], "%I:%M:%S %p ET")  # noqa: DTZ007
            return int((clock - began).total_seconds()) % 86_400

        return {step: [second(line) for line in lines.splitlines()] for step, (_, lines) in tell_steps(job).items()}

    def finished(self, stands: str, recorded: tuple[tuple[int, Did], ...] = ORDINARY, **values: object) -> Any:  # noqa: ANN401
        began = int((self.began + timedelta(seconds=2)).replace(tzinfo=UTC).timestamp())
        job = self.release(release_backup_task=f"UPID:node:0001:0002:{began:X}:vzdump:200:user:", **values)
        for second, did in recorded:
            self.record(job, second, did)
        job.write({"stands": stands, "ended_at": self.began + timedelta(seconds=100)})
        return job

    def test_an_ordinary_release_tells_about_ten_moments_under_the_step_they_belong_to(self) -> None:
        job = self.finished("done")
        self.assertEqual(self.seconds_told(job), {"backup": [2, 7], "update": [7, 17, 38, 47, 62, 76, 78], "checks": [90, 92]})
        self.assertEqual([length for length, _ in tell_steps(job).values()], ["5 s", "1 min 11 s", "22 s"])
        self.assertEqual(len(job.recorded_ids), len(ORDINARY))
        texts = "\n".join(lines for _, lines in tell_steps(job).values())
        self.assertRegex(texts, "(?s)closed.*copied.*updated.*passed.*in place.*passed.*opened.*jobs.*removed")

    def test_a_release_that_ended_early_stops_at_the_step_it_reached(self) -> None:
        failed = (*ORDINARY[:9], (48, ("start", "old")), (55, ("route", "old")))
        reached = {
            "backup": self.finished("cancelled", ORDINARY[:1]),
            "update": self.finished("failed", failed),
            "checks": self.finished("failed", ORDINARY[:18]),
        }
        stopped = {tell_steps(job)[step][0] for step, job in reached.items()}
        self.assertEqual(len(stopped), 1)
        self.assertEqual(
            [list(tell_steps(job)) for job in reached.values()], [["backup"], ["backup", "update"], ["backup", "update", "checks"]]
        )
        self.assertEqual(self.seconds_told(reached["update"])["update"][-1], 55)
        self.assertNotIn(tell_steps(reached["backup"])["backup"][0], tell_steps(self.finished("done"))["backup"][0])

    def test_a_release_that_closed_the_site_twice_keeps_every_moment_and_guesses_no_length(self) -> None:
        again = tuple((second + 200, did) for second, did in ORDINARY)
        job = self.finished("done", (*ORDINARY[:5], (30, ("start", "old")), (40, ("route", "old")), *again))
        job.ended_at = self.began + timedelta(seconds=300)
        told = self.seconds_told(job)
        self.assertEqual(told["update"], [7, 17, 40, 207, 217, 238, 247, 262, 276, 278])
        self.assertEqual([length for length, _ in tell_steps(job).values()], ["5 s", "", "22 s"])

    def test_a_new_try_after_going_back_starts_again_at_its_backup(self) -> None:
        job = self.release()
        for second, did in (*ORDINARY[:5], (30, ("start", "old")), (40, ("route", "old"))):
            self.record(job, second, did)
        job.write({"attempt_ids": [fields.Command.create({})]})
        again = int((self.began + timedelta(seconds=60)).replace(tzinfo=UTC).timestamp())
        job.write({"release_backup_task": f"UPID:node:0001:0002:{again:X}:vzdump:200:user:"})
        self.assertEqual(self.seconds_told(job), {"backup": [7, 60], "update": [7, 17, 40]})
        under_way = tell_steps(job)["backup"][0]
        job.stands = "failed"
        self.assertNotIn(tell_steps(job)["backup"][0], ("", under_way))
        self.assertFalse(tell_steps(job)["update"][0])

    def test_what_the_records_do_not_say_is_left_out(self) -> None:
        job = self.finished("done")
        job.release_backup_task = False
        self.assertEqual(self.seconds_told(job)["backup"], [7])
        self.assertFalse(tell_steps(job)["backup"][0])
        job.release_pause_observed_at = self.began
        self.assertEqual(self.seconds_told(job)["update"], [7, 17, 38, 47, 62, 76, 90, 92], "Nobody saw it open.")
        self.assertFalse(tell_steps(job)["update"][0])
        self.assertIn("offline", job.page_outcome)
        job.release_pause_observed_at = False
        stopped = self.finished("failed", ORDINARY[:1])
        stopped.release_backup_task = False
        self.assertFalse(tell_steps(stopped), "Nothing says a backup began.")
        job.release_original = False
        self.assertFalse(tell_steps(job))
        self.assertTrue(job.page_name)
        self.assertEqual(len(job.recorded_ids), len(ORDINARY))
        job.write({"release_original": "old", "lane": "testing"})
        self.assertFalse(tell_steps(job))

    def test_a_client_gets_none_of_the_steps_or_the_recorded_actions(self) -> None:
        group = self.env.ref("launchplane.group_client")
        client = self.env["res.users"].create(
            {"name": "Client", "login": "steps-client", "group_ids": [fields.Command.set(group.ids)]}
        )
        self.site.client_id = client["partner_id"].id
        job = self.finished("done")
        form = self.env.ref("launchplane.request_form").id

        def shown(user: models.BaseModel) -> set[str]:
            page = etree.fromstring(job.with_user(user).get_views([(form, "form")])["views"]["form"]["arch"])
            return {str(field.get("name")) for field in page.xpath("//field")}

        lengths = {f"{step}_{part}" for step in ("backup", "update", "checks") for part in ("length", "lines")}
        only_admin = lengths | {"page_name", "page_changes", "page_who", "page_outcome", "recorded_ids"}
        self.assertLessEqual(only_admin, shown(self.env.ref("base.user_admin")))
        self.assertFalse(only_admin & (shown(client) | set(job.with_user(client).fields_get())))

    def person(self, name: str) -> Any:  # noqa: ANN401
        return self.env["res.users"].create({"name": name, "login": name})

    def accepted(self, job: Any, asker: Any, accepter: Any, **values: object) -> Any:  # noqa: ANN401
        review = {"product_id": self.site.id, "client_id": accepter.partner_id.id, "testing_id": job.id, "build": "new"}
        decision = {"decision": "accept", "decided_by_id": accepter.id, "asked_by_id": asker.id}
        common = review | decision | {"changes": "Fixes an outage.", "invited_at": self.began} | values
        job.write({"release_review_id": self.env["launchplane.release.review"].create([common]).id, "asked_by_id": accepter.id})
        job.write({"asked_by": accepter.name})
        return job

    def test_each_release_names_who_really_released_it(self) -> None:
        ann, bob = self.person("Ann"), self.person("Bob")
        done = self.accepted(self.finished("done", release_verdict="committed"), ann, bob)
        self.assertRegex(done.page_who, r"^Released by Bob .*\. Ann asked for it\.$")
        failed = self.accepted(self.finished("failed"), ann, bob)
        self.assertRegex(failed.page_who, "^Started by Bob")
        failed["release_review_id"].asked_by_id = False
        failed.write({"asked_by_id": False, "asked_by": "Bob"})
        failed.invalidate_recordset()
        self.assertEqual(failed.page_who.count("Bob"), 1, "A saved name alone may be the same person.")
        waiting = self.accepted(self.release(stands="waiting", attempt_ids=[]), ann, bob)
        self.assertNotRegex(waiting.page_who, "Started|Released")
        waiting.stands = "cancelled"
        hotfix = self.accepted(self.finished("done", release_verdict="committed", asked_by="Ann"), ann, bob, temporary_hotfix=True)
        hotfix.write({"asked_by_id": ann.id, "asked_by": "Ann"})
        self.assertRegex(hotfix.page_who, "^Released by Ann")
        self.assertNotIn("Bob", hotfix.page_who)
        self.assertNotIn("outage", hotfix.page_changes or "")
        reopened = self.finished("failed", release_verdict="committed", saved_answer={"outcome": Outcome.PUBLIC_CHECK_FAILED})
        self.assertNotIn("Released", self.accepted(reopened, ann, bob).page_who)

    def test_a_failed_release_says_it_was_tried_again_only_once_that_began(self) -> None:
        job, later = self.finished("failed"), self.release(stands="waiting", attempt_ids=[])
        alone = job.page_outcome
        job.replaced_by_id = later
        job.invalidate_recordset()
        self.assertEqual(job.page_outcome, alone)
        later.attempt_ids = [fields.Command.create({})]
        job.invalidate_recordset()
        self.assertNotEqual(job.page_outcome, alone)

    def test_a_past_release_never_claims_to_be_live(self) -> None:
        self.assertFalse(self.finished("done", release_verdict="committed").page_outcome)
        jobs_off = self.finished("failed", release_verdict="committed", saved_answer={"outcome": Outcome.BACKGROUND_SERVICE_FAILED})
        self.assertNotRegex(jobs_off.page_outcome, "(?i)live")
        replaced = self.release(stands="replaced", attempt_ids=[])
        self.assertTrue(replaced.page_outcome)

    def test_all_the_accepted_notes_show_but_only_through_the_masking(self) -> None:
        job = self.accepted(self.finished("done"), self.person("Ann"), self.person("Bob"), changes="- Bins sorted\n- Faster search")
        admin = job.with_user(self.env.ref("base.user_admin"))

        def withhold(_row: object, body: dict[str, object], _checks: object) -> dict[str, object]:
            return dict.fromkeys(body, False)

        def keep(_row: object, body: dict[str, object], _checks: object) -> dict[str, object]:
            return body

        for mask, shown in ((withhold, 0), (keep, 2)):
            admin.invalidate_recordset()
            with patch("odoo.addons.launchplane.site_history.mask_history", side_effect=mask):
                self.assertEqual(len((admin.page_changes or "").splitlines()), shown)
