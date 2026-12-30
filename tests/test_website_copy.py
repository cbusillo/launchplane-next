import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from launchplane import steps
from launchplane.act import Stopped, settle
from launchplane.backup import BackupFacts, Snapshot
from launchplane.docker_answers import CommandResult
from launchplane.instance import DataSetUse, LaneBuild, web_address_of
from launchplane.judge import Judgement, Work
from launchplane.plan import FreshNames
from launchplane.product import CleanCopy, Database, Product
from launchplane.refreshing import Decision, decide
from launchplane.steps import Outcome, Update
from launchplane.telling import NOBODY, Witness
from tests.odoo_product import TK
from tests.pretend_host import EARLIER, GENERATION, PretendHost, PretendProxy, lanes_on

SHOP = Product(database=Database(image="postgres:18", testing=CleanCopy(clean=["clean"], check=["check"])))
UNDECLARED = Product(database=Database(image="postgres:18"))
ONE = LaneBuild(product="shop", lane="testing", build="shop:one")
TWO = ONE.model_copy(update={"build": "shop:two"})
ADDRESS = web_address_of("shop", "testing")
COPY = f"refresh-{GENERATION}-1"
PERSON = "ada@example.com"


class ShopHost(PretendHost):
    def __init__(self) -> None:
        super().__init__()
        self.answers: dict[str, CommandResult] = {}
        self.with_keys: list[str] = []
        self.ran: list[str] = []
        self.commands: list[tuple[str, ...]] = []

    @staticmethod
    def run_in(_container: str, command: list[str]) -> CommandResult:
        assert "psql" in command
        columns = [("accounts.email", "COPY"), ("sessions.token", "COPY"), ("billing.amount due", None)]
        return CommandResult(0, "\n".join(map(json.dumps, columns)))

    def run_once(self, update: Update, by: Witness = NOBODY) -> CommandResult:
        ran = super().run_once(update, by)
        self.ran.append(update.container.rpartition("-")[2])
        self.commands.append(update.command)
        return self.answers.get(self.ran[-1], ran)

    def columns_with_keys(self, database: str, columns: list[tuple[str, str]]) -> list[str]:
        assert database
        self.ran.append("scan")
        return [name for name, _query in columns if name in self.with_keys]

    def start_instance(
        self, target: LaneBuild, container: str, use: DataSetUse | None, generation: str | None = None, by: Witness = NOBODY
    ) -> None:
        super().start_instance(target, container, use, generation, by)
        self.ran.append("start")


def serving(product: Product = SHOP) -> tuple[ShopHost, PretendProxy, str]:
    host = ShopHost()
    proxy = PretendProxy(host)
    lanes_on(proxy, product).move(ONE, EARLIER, 1, NOBODY)
    host.ran.clear()
    return host, proxy, proxy.loaded_to(ADDRESS)


def refresh(proxy: PretendProxy, product: Product = SHOP, *, private: bool = False) -> steps.MoveResult:
    facts = BackupFacts(
        product="shop",
        lane="production",
        data_set="live",
        generation=EARLIER,
        build="shop:one",
        settings_revision="live",
        files=False,
    )
    snapshot, host = Snapshot("archive", "1", datetime.now(UTC), facts, received=True), proxy.host
    lanes, by = lanes_on(proxy, product), Witness(generation=GENERATION, attempt=1)
    fresh = FreshNames("shop-testing-copy", COPY)

    def next_step(judged: Judgement, done: tuple[steps.Event, ...], cancel: steps.Cancel | None) -> Decision:
        return decide(lanes.release(judged, done, ONE, product, GENERATION, 1, by, fresh=fresh), cancel, snapshot, private=private)

    def take(action: steps.Action, witness: Witness) -> steps.Event:
        if not isinstance(action, steps.RestoreDataSet):
            return lanes.take(action, witness)
        host.create_data_set_network("shop", "testing", COPY, GENERATION)
        host.create_data_set_volume("shop", "testing", COPY)
        host.change_data_set("shop", "testing", COPY, testing_copy=True)
        return action

    return settle(*lanes.judging("shop", "testing", product, Work.REFRESH), next_step, take, by)


def test_a_copy_is_cleaned_and_checked_before_the_site_starts_and_again_before_people_reach_it() -> None:
    host, proxy, old = serving()
    assert refresh(proxy).outcome is Outcome.SWITCHED
    assert host.ran == ["clean", "check", "scan", "start", "recheck", "scan"]
    assert host.commands == [("clean",), ("check",), ("check",)]
    assert proxy.loaded_to(ADDRESS) != old


def test_a_check_on_fresh_data_proves_the_copy_and_leaves_testing_alone() -> None:
    host, proxy, old = serving()
    assert refresh(proxy, private=True).outcome is Outcome.CHECKED
    assert host.ran == ["clean", "check", "scan", "start", "recheck", "scan"]
    assert proxy.loaded_to(ADDRESS) == old


@pytest.mark.parametrize(
    ("stage", "answer", "started", "said"),
    [
        ("clean", CommandResult(3, f"accounts.email {PERSON}"), False, "cleaning step ended with code 3"),
        ("check", CommandResult(1, f"accounts.email\n{PERSON}\nmade.up"), False, "Private details are still in accounts.email."),
        ("check", CommandResult(0, "sessions.token"), False, "Private details are still in sessions.token."),
        ("check", CommandResult(0, "billing.amount due"), False, "Private details are still in billing.amount due."),
        ("check", CommandResult(1, f"accounts.email is {PERSON}"), False, "ended with code 1 and named no column"),
        ("check", CommandResult(1, f"found {PERSON}"), False, "ended with code 1 and named no column"),
        ("check", CommandResult(127, "check: not found"), False, "ended with code 127 and named no column"),
        ("recheck", CommandResult(1, "sessions.token"), True, "Private details are still in sessions.token."),
    ],
)
def test_a_copy_that_is_not_clean_never_opens_and_no_private_value_is_told(
    stage: str, answer: CommandResult, started: bool, said: str
) -> None:
    host, proxy, old = serving()
    host.answers[stage] = answer
    with pytest.raises(Stopped) as refused:
        refresh(proxy)
    assert said in str(refused.value)
    assert PERSON not in str(refused.value)
    assert "made.up" not in str(refused.value)
    assert ("start" in host.ran) == started
    assert proxy.loaded_to(ADDRESS) == old


def test_a_key_the_websites_own_check_missed_keeps_the_copy_closed() -> None:
    host, proxy, old = serving()
    host.with_keys = ["sessions.token"]
    with pytest.raises(Stopped, match=r"looks like a key or token is still in sessions\.token"):
        refresh(proxy)
    assert host.ran == ["clean", "check", "scan"]
    assert proxy.loaded_to(ADDRESS) == old


def test_a_new_version_opens_on_a_testing_copy_only_after_its_check() -> None:
    host, proxy, _ = serving()
    refresh(proxy)
    old = proxy.loaded_to(ADDRESS)
    host.ran.clear()
    host.answers["recheck"] = CommandResult(1, "accounts.email")
    refused = lanes_on(proxy, SHOP).move(TWO, "01900000-0000-7000-8000-00000000000d", 1, NOBODY)
    assert refused.outcome is Outcome.NOT_UPDATED
    assert "accounts.email" in str(refused.error)
    assert host.ran == ["start", "recheck"]
    assert proxy.loaded_to(ADDRESS) == old


def test_a_new_version_on_data_testers_made_themselves_needs_no_check() -> None:
    host, proxy, old = serving()
    assert lanes_on(proxy, SHOP).move(TWO, GENERATION, 1, NOBODY).outcome is Outcome.SWITCHED
    assert host.ran == ["start"]
    assert proxy.loaded_to(ADDRESS) != old


def test_a_website_that_declares_no_cleaning_never_gets_live_data() -> None:
    host, proxy, old = serving(UNDECLARED)
    with pytest.raises(Stopped, match="does not declare how to scrub"):
        refresh(proxy, UNDECLARED)
    assert COPY not in host.data_sets
    assert proxy.loaded_to(ADDRESS) == old


def test_a_website_that_stops_declaring_its_check_opens_no_version_on_a_live_copy() -> None:
    host, proxy, _ = serving()
    refresh(proxy)
    old = proxy.loaded_to(ADDRESS)
    with pytest.raises(Stopped, match="does not declare how to scrub"):
        lanes_on(proxy, UNDECLARED).move(TWO, "01900000-0000-7000-8000-00000000000d", 1, NOBODY)
    assert proxy.loaded_to(ADDRESS) == old
    assert host.data_sets[COPY].testing_copy


def test_odoo_cannot_declare_a_websites_cleaning() -> None:
    description = TK.model_dump(mode="json")
    description["database"]["testing"] = {"clean": ["clean"], "check": ["check"]}
    with pytest.raises(ValidationError, match="Odoo cleans its own copies"):
        Product.model_validate(description)
