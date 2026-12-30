import json
from datetime import UTC, datetime
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

from lxml import etree
from odoo import models
from odoo.tests import new_test_user  # pyright: ignore[reportUnknownVariableType]

from launchplane.instance import InstanceState
from launchplane.judge import Condition
from launchplane.record import Stands
from launchplane.running import InstanceAnswer, LaneAnswer

from .. import inventory
from ..merges import MergeReceipt
from ..requests import LaneRegistration, records
from . import test_home
from .test_client_bar import ClientBarCase
from .test_merges import BASE, CHANGE, FIXTURE, HEAD
from .test_release_reviews import BUILD

# Pages of ours, and the ones of Odoo that our people work in.
OURS = ("launchplane.", "helpdesk.", "res.partner")


class TestPages(ClientBarCase):
    staff: models.BaseModel

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.staff = new_test_user(cls.env, login="pages-staff", groups="launchplane.group_staff")  # pyright: ignore[reportUnknownVariableType]

    # One of everything a page can show: a site on its own server, work in every state, a question, an answer and a ticket.
    def setUp(self) -> None:
        super().setUp()
        site, client = self.product, self.client["partner_id"]
        host = test_home.TestHome._external_host(cast(test_home.TestHome, self), "pages-server")  # pyright: ignore[reportPrivateUsage]
        lanes = [{"product_id": site.id, "name": lane, "host_id": host.id} for lane in ("testing", "production")]
        records(self.env, LaneRegistration).create(lanes)
        for stands in Stands:
            work = self._request("testing", BUILD, stands=stands.value, host_id=host.id, error="It did not answer.")
            attempt = self.env["launchplane.attempt"].create([{"request_id": work.id}])
            self.env["launchplane.event"].create([{"attempt_id": attempt.id, "did": "start a part"}])
        asked = {"product_id": site.id, "client_id": client.id, "actor_id": self.env.uid, "target": CHANGE.target, "base": BASE}
        asked |= {"repository": str(FIXTURE.repository_id), "head": HEAD, "preview_build": BUILD, "reason": "Review"}
        receipts = records(self.env, MergeReceipt)
        receipts.create(asked | {"change": 1, "title": "Waiting", "finished": False})
        receipts.create(asked | {"change": 2, "title": "Declined", "finished": True, "declined_by_id": self.client.id})
        ticket = {"name": "It broke", "description": "See the page.", "team_id": site["team_id"].id, "partner_id": client.id}
        self.env["helpdesk.ticket"].create([ticket])
        when = self._ago(hours=2)
        kept = {"product_id": site.id, "snapshot": "bar@kept", "guid": "1", "facts": {"product": str(site.name)}}
        self.env["launchplane.backup"].create([kept | {"captured_at": when, "received_at": when}])
        place = {"product": str(site.name), "lane": "testing"}
        now = datetime.now(UTC)
        nothing: dict[str, Any] = {part: [] for part in ("findings", "problems", "release_under_way", "left_unfinished")}
        quiet = {"a_move_is_at_work": False, "in_maintenance": False, "in_maintenance_since": None}
        lane = LaneAnswer(**place, condition=Condition.GOOD, work=None, parts={}, **quiet, **nothing)
        part = {"container": "bar-web", "state": InstanceState.RUNNING, "generation": "g1", "build": BUILD}
        web = InstanceAnswer.model_validate(place | part | {"receives_visitors_for": None, "networks": ()})
        answer = inventory.LaneInventory(read_at=now, lanes=[lane], instances=[web], web_addresses=[])
        body = answer.model_dump(mode="json") | {"data_sets": [place | {"data_set": "bar-data"}]}
        key = str(site.name), "testing"
        number = site.ids[0]
        data: dict[tuple[str, str | None, str], int | None] = {(*key, "bar-data"): number}
        seen = inventory.Snapshot(json.dumps(body).encode(), {(*key, "g1"): number}, {key: number}, {key: BUILD}, data, {})
        read = patch.object(inventory, "read_snapshot", return_value=seen)
        read.start()
        cast(TestCase, self).addCleanup(read.stop)

    def _rpc(self, model: str, method: str, *args: object, **named: object) -> Any:  # noqa: ANN401 each method answers its own way
        call = {"model": model, "method": method, "args": args, "kwargs": named}
        reply = self.url_open("/web/dataset/call_kw", json={"jsonrpc": "2.0", "method": "call", "params": call}).json()  # pyright: ignore[reportUnknownMemberType]
        if "error" in reply:
            raise PageError(reply["error"]["data"]["message"].splitlines()[0])
        return reply["result"]

    # What the page itself asks for: every field in the view, and in the lists inside it.
    def _asked(self, node: Any, model: str, known: dict[str, Any]) -> dict[str, Any]:  # noqa: ANN401 lxml has no element type
        asked: dict[str, Any] = {}
        for field in node.xpath(".//field"):
            if next(field.iterancestors("field"), node) is not node:
                continue
            name = field.get("name")
            if name not in known[model]["fields"]:
                raise PageError(f"The view of {model} uses {name}, which this person can't read.")
            facts = known[model]["fields"][name]
            asked[name] = {}
            if facts["type"] == "many2one":
                asked[name] = {"fields": {"display_name": {}}}
            elif len(field) and "relation" in facts:
                asked[name] = {"fields": self._asked(field, facts["relation"], known)}
        return asked

    # Reads one page as its reader's browser does, and answers how many records it showed.
    def _read_page(self, model: str, views: list[tuple[int | bool, str]], record: int | None = None) -> int:
        sent = self._rpc(model, "get_views", views=views, options={})
        numbers: list[int] = [record] if record else self._rpc(model, "search", [], limit=20)
        for kind, view in sent["views"].items():
            if kind not in ("form", "list", "kanban"):
                continue
            asked = self._asked(etree.fromstring(view["arch"]), model, sent["models"])
            # A list reads its rows together, and a site's page reads again for what its servers say.
            reads: list[tuple[list[int], dict[str, int]]] = (
                [([number], {}) for number in numbers] if kind == "form" else [(numbers, {})]
            )
            if model == "launchplane.product" and kind == "form":
                reads += [([number], {"site_reading": number}) for number in numbers]
            for rows, context in reads:
                self.assertEqual(len(self._rpc(model, "web_read", rows, specification=asked, context=context)), len(rows))
        return len(numbers)

    def _pages(self, person: models.BaseModel) -> dict[str, tuple[str, list[tuple[int | bool, str]]]]:
        env = self.env(user=person.ids[0])
        menu_model = cast(Any, env["ir.ui.menu"])
        menus: list[Any] = list(menu_model.browse(menu_model._visible_menu_ids()).sudo())
        actions = [menu.action for menu in menus if menu.action and menu.action._name == "ir.actions.act_window"]
        pages = {
            f"{action.name} ({action.res_model})": (str(action.res_model), action.views)
            for action in actions
            if action.res_model.startswith(OURS)
        }
        # Rows, links and buttons lead to the rest. A dialog's record exists only while it is open.
        for name in self.env.registry:
            model = cast(Any, env[name])
            kept = name.startswith("launchplane.") and not (model._abstract or model._transient)
            if (kept or name == "helpdesk.ticket") and model.has_access("read"):
                pages.setdefault(name, (name, [(False, "form"), (False, "list")]))
        return pages

    def test_every_page_a_client_or_staff_can_reach_opens_with_its_records(self) -> None:
        for person in (self.client, self.staff):
            self.authenticate(person["login"], person["login"])  # pyright: ignore[reportUnknownMemberType]
            for page, (model, views) in sorted(self._pages(person).items()):
                with self.subTest(person=person["login"], page=page):
                    try:
                        shown = self._read_page(model, views)
                    except PageError as error:
                        self.fail(str(error))
                    if model.startswith("launchplane.") or model == "helpdesk.ticket":
                        self.assertTrue(shown, "This page had no records, so nothing was proven.")

    def test_a_client_can_open_both_answers_to_a_question(self) -> None:
        self.authenticate(self.client["login"], self.client["login"])  # pyright: ignore[reportUnknownMemberType]
        [site] = self._rpc("launchplane.product", "web_read", self.product.ids, specification={"site_waiting": {}})
        questions = site["site_waiting"]
        self.assertEqual(len(questions), 2, "One about a release and one about a change.")
        for question in questions:
            for button in ("action_agree", "action_refuse"):
                with self.subTest(question=question, button=button):
                    window = self._rpc("launchplane.client.question", button, [question])
                    self.assertTrue(self._read_page(window["res_model"], window["views"], window["res_id"]))


class PageError(Exception):
    pass
