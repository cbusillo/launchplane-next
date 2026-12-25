import hashlib
import socket
import sys
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from launchplane.act import Lanes, Scope
from launchplane.data_set import DATABASE_NAME
from launchplane.instance import Mount, Run
from launchplane.job_egress import egress_name, egress_revision, routes_for
from launchplane.judge import Kind, Shown, judge
from launchplane.odoo import CURRENT_SCHEMA, FILES_PATH
from launchplane.product import Product
from launchplane.steps import Check, Outcome
from launchplane.telling import NOBODY
from launchplane.test_settings import TestEndpoint as Endpoint
from launchplane.test_settings import TestingPolicy as Policy
from launchplane.test_settings import TestService as Service
from tests.odoo_product import ADDONS_PATH, ATTACHMENT, ATTACHMENT_BYTES, ATTACHMENT_SHA256, BUILD_A, BUILD_B, MODULES, TK
from tests.pretend_host import (
    D1,
    EARLIER,
    GENERATION,
    OLD_ON_D1,
    WEB_ADDRESS,
    WITH_DATA,
    Given,
    PretendHost,
    PretendProxy,
    lanes_on,
)
from tests.test_act import BUILD_A as WEBSITE_BUILD


@pytest.mark.parametrize("name", ["accesstoken", "refreshtoken", "clientsecret", "secretkey", "privkey", "session_id"])
def test_compact_credential_names_require_private_references(name: str) -> None:
    with pytest.raises(ValueError, match="Declare testing credentials by private reference"):
        Policy(parameters={name: ["invented"]})


def test_one_enabled_service_applies_its_settings_and_opens_only_the_needed_part() -> None:
    assert TK.odoo is not None
    policy = Policy.model_validate(
        {
            "services": {
                "billing": {
                    "destination": {"hostname": "sandbox.example", "port": 443},
                    "parts": ["website"],
                    "check_model": "test.billing",
                    "check_method": "action_check_connection",
                    "account": {"mode": "sandbox"},
                    "parameters": {"billing.mode": "sandbox"},
                    "credentials": {"billing.api_key": "billing-test"},
                }
            }
        }
    )
    described = TK.model_copy(update={"odoo": TK.odoo.model_copy(update={"testing": policy})})
    active = described.with_testing_settings({"billing": True})
    assert [endpoint.hostname for endpoint in active.web_endpoints_for("testing")] == ["sandbox.example"]
    assert active.jobs_for("testing") is None
    assert not described.web_endpoints_for("testing")
    assert policy.commands_for(active.testing_settings)["parameters"] == {"billing.mode": "sandbox"}
    assert set(policy.private_references(active.testing_settings).values()) == {"billing-test"}
    assert policy.commands_for({})["remove"] == ["billing.api_key", "billing.mode"]
    assert not policy.private_references({})
    with pytest.raises(ValueError, match=r"outside.example"):
        described.with_testing_settings({"outside.example": True})


def test_dns_rotation_changes_new_routes_without_changing_the_approved_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    endpoint = (Endpoint(hostname="sandbox.example"),)
    address = "8.8.8.8"

    def resolve(host: str) -> tuple[str, list[str], list[str]]:
        return host, [], [address]

    monkeypatch.setattr(socket, "gethostbyname_ex", resolve)
    config, stamp = routes_for(endpoint), egress_revision(endpoint)
    address = "1.1.1.1"
    assert routes_for(endpoint) != config
    assert egress_revision(endpoint) == stamp


@pytest.mark.parametrize(
    ("record_found", "development_store", "valid_response", "account_field"),
    [
        (False, True, True, "development_store"),
        (True, False, True, "development_store"),
        (True, True, True, "development_store"),
        (True, True, False, "development_store"),
        (True, True, True, "wrong_field"),
        (True, True, True, "parent_id"),
    ],
)
def test_odoo_proof_requires_the_named_record_and_the_right_test_account(
    record_found: bool, development_store: bool, valid_response: bool, account_field: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert TK.odoo is not None
    record_id = "fixture.sandbox_sale"
    service = Service(
        destination=Endpoint(hostname="sandbox.example"),
        parts=("website",),
        check_model="example.store",
        check_method="action_verify_connection",
        account={account_field: True},
        required_records=(record_id,),
    )
    env = MagicMock()
    modules, provider, records, returned = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    env.__contains__.return_value = True
    env.ref.return_value = record_found
    env.__getitem__.side_effect = {
        "ir.module.module": modules,
        service.check_model: provider,
        "res.company": records,
    }.__getitem__

    def answer() -> dict[str, object]:
        sys.stdout.write("invented access key")
        result: dict[str, object] = {"res_model": "res.company"}
        if valid_response:
            result["res_id"] = 42
        return result

    provider.action_verify_connection.side_effect = answer
    records.browse.return_value.exists.return_value = returned
    returned.__len__.return_value = 1
    returned._fields = {"development_store": SimpleNamespace(relational=False), "parent_id": SimpleNamespace(relational=True)}
    returned.__getitem__.side_effect = {"development_store": development_store}.__getitem__
    script = TK.odoo.verify_test_service("store", service)[2].split("<<'ODOO'\n")[1].removesuffix("ODOO\n")
    if not record_found:
        with pytest.raises(SystemExit, match=record_id):
            exec(script, {"env": env})  # noqa: S102 the actual Odoo connection check
        provider.action_verify_connection.assert_not_called()
    elif not valid_response:
        with pytest.raises(SystemExit, match=r"store.*returned no result record"):
            exec(script, {"env": env})  # noqa: S102 the actual Odoo connection check
    elif account_field != "development_store":
        with pytest.raises(SystemExit, match=rf"store.*account field {account_field}"):
            exec(script, {"env": env})  # noqa: S102 the actual Odoo connection check
    elif not development_store:
        with pytest.raises(SystemExit, match=r"store.*account"):
            exec(script, {"env": env})  # noqa: S102 the actual Odoo connection check
    else:
        exec(script, {"env": env})  # noqa: S102 the actual Odoo connection check
        env.cr.rollback.assert_called_once()
    assert not capsys.readouterr().out


D1_WITH_FILES = D1.model_copy(update={"files": ("files-d1",)})
OLD_WITH_FILES = OLD_ON_D1.model_copy(update={"mounts": (Mount(source="files-d1", path=FILES_PATH),)})
SERVING = (OLD_WITH_FILES.container, OLD_WITH_FILES.container)
SETTINGS = TK.run.environment


def test_a_product_that_is_no_odoo_starts_as_its_build_says_and_is_checked_by_its_web_answer_alone() -> None:
    assert (Product().run, WITH_DATA.check("web")) == (Run(), Check("web", "/health"))


def test_odoo_looks_for_its_database_in_the_one_database_its_login_may_connect_to() -> None:
    assert SETTINGS["PGDATABASE_SYSTEM"] == DATABASE_NAME


def test_odoo_is_given_the_addons_path_its_product_declares_and_not_the_one_its_image_holds() -> None:
    assert SETTINGS["ODOO_ADDONS_PATH"] == ",".join(ADDONS_PATH)


@dataclass
class Stored:
    raw: bytes


# What Odoo holds, as the check script reads it through `env`.
@dataclass
class OdooAsRead:
    installed: list[str] = field(default_factory=lambda: [*MODULES, "base"])
    attachments: list[Stored] = field(default_factory=lambda: [Stored(ATTACHMENT_BYTES)])
    asked: list[object] = field(default_factory=list[object])

    cr = SimpleNamespace(dbname="app")

    def __getitem__(self, model: str) -> OdooAsRead:
        assert model in ("ir.module.module", "ir.attachment")
        return replace(self, asked=self.asked, attachments=self.attachments if model == "ir.attachment" else [])

    def search(self, domain: list[object]) -> OdooAsRead | list[Stored]:
        if not self.attachments and domain == [("state", "=", "installed")]:
            return self
        self.asked.append(domain)
        return self.attachments

    def mapped(self, name: str) -> list[str]:
        assert name == "name"
        return self.installed


# The script the check command hands to Odoo's shell, run as that shell runs it: with `env` given.
def run_check(read: OdooAsRead, product: Product = TK) -> None:
    command = product.check("web").command
    script = command[2].split("<<'CHECK'\n")[1].removesuffix("CHECK\n")
    # The schema part reads PostgreSQL and Odoo's registry; the Odoo tests run it on a real database.
    assert script.startswith(CURRENT_SCHEMA)
    exec(script.removeprefix(CURRENT_SCHEMA), {"env": read})  # noqa: S102 the product's own check script


def test_the_check_passes_a_database_with_every_declared_module_installed_and_the_attachment_as_declared() -> None:
    read = OdooAsRead()
    run_check(read)
    assert read.asked == [[("name", "=", ATTACHMENT)]]


CHECK_FAILS = {
    "a declared module is not installed": (
        OdooAsRead(installed=["base", "crm"]),
        "does not have these modules installed: auth_passkey",
    ),
    "the attachment's file is gone, which Odoo reads as no bytes": (
        OdooAsRead(attachments=[Stored(b"")]),
        f"it has: {hashlib.sha256(b'').hexdigest()}",
    ),
    "the attachment holds other bytes": (
        OdooAsRead(attachments=[Stored(b"other")]),
        f"must be there once with the SHA-256 {ATTACHMENT_SHA256}",
    ),
    "the database has no such attachment": (OdooAsRead(attachments=[]), "it has: none"),
    "the database has the attachment twice": (OdooAsRead(attachments=[Stored(ATTACHMENT_BYTES)] * 2), "must be there once"),
}


@pytest.mark.parametrize("name", CHECK_FAILS)
def test_the_check_fails_with_what_it_read(name: str) -> None:
    read, why = CHECK_FAILS[name]
    with pytest.raises(SystemExit, match=why):
        run_check(read)


def test_a_declared_name_cannot_end_the_check_script_or_run_as_code() -> None:
    odoo = TK.odoo
    assert odoo is not None
    hostile = "x'\"\\\nCHECK\n); import os; os.abort() #"
    product = TK.model_copy(update={"odoo": odoo.model_copy(update={"attachment": hostile})})
    read = OdooAsRead()
    run_check(read, product)
    script = product.check("web").command[2]
    assert (read.asked, script.count("\nCHECK\n")) == ([[("name", "=", hostile)]], 1)


def moved_to_a(proxy: PretendProxy) -> str:
    moved = lanes_on(proxy, TK).move(BUILD_A, EARLIER, 1)
    assert (moved.outcome, moved.container_receiving_visitors) == (Outcome.SWITCHED, next(iter(proxy.host.instances)))
    return next(iter(proxy.host.instances))


def test_a_new_lane_of_an_odoo_product_gets_a_files_volume_before_its_database_and_its_instance_mounts_it() -> None:
    proxy = PretendProxy(PretendHost())
    serving = moved_to_a(proxy)
    made = [
        action.split(" on ")[0] for action in proxy.host.actions if action.startswith(("network", "volume", "files", "database"))
    ]
    assert made == ["network data-1", "volume data-1", "files data-1", "database data-1"]
    assert proxy.host.instances[serving].mounts == (Mount(source="files-data-1", path=FILES_PATH),)
    assert lanes_on(proxy, TK).read_status().lanes[0].findings == ()


def test_a_candidate_that_answers_and_fails_the_check_of_its_kind_is_removed_and_the_lane_keeps_what_it_served() -> None:
    proxy = PretendProxy(PretendHost())
    proxy.host.odoo_update_modules = ()
    serving = moved_to_a(proxy)
    proxy.failing_its_kind = {f"site-testing-{number}" for number in range(100)} - {serving}
    moved = lanes_on(proxy, TK).move(BUILD_B, GENERATION, 1)
    assert (moved.outcome, moved.container_receiving_visitors) == (Outcome.CHECK_FAILED, serving)
    assert (list(proxy.host.instances), proxy.written[WEB_ADDRESS]) == ([serving], serving)
    assert "The check of its kind failed" in (moved.error or "")


def test_a_product_that_is_no_odoo_is_not_asked_for_a_check_of_its_kind() -> None:
    proxy = PretendProxy(PretendHost())
    proxy.failing_its_kind = {f"site-testing-{number}" for number in range(100)}
    assert lanes_on(proxy, WITH_DATA).move(WEBSITE_BUILD, GENERATION, 1).outcome is Outcome.SWITCHED


def with_production_connections(connections: dict[str, dict[str, str]]) -> Product:
    facts = TK.model_dump(mode="json")
    facts["odoo"]["production_connections"] = connections
    return Product.model_validate(facts)


def lanes_and_proxy(product: Product) -> tuple[Lanes, PretendProxy]:
    proxy = PretendProxy(PretendHost())
    return lanes_on(proxy, product), proxy


def kinds_found(given: Given, product: Product) -> dict[Kind, tuple[str, Shown]]:
    return {finding.kind: (finding.sentence, finding.shown) for finding in given.judged(None, product).findings}


def test_a_data_set_of_an_odoo_product_with_no_files_volume_is_left_unfinished_and_no_other_products_is() -> None:
    given = Given((OLD_ON_D1,), SERVING, data_sets=(D1,))
    assert kinds_found(given, TK)[Kind.NO_FILES] == ("The data set d1 has no files volume", Shown.LEFT_UNFINISHED)
    assert Kind.NO_FILES not in kinds_found(given, WITH_DATA.model_copy(update={"background_service": None}))


def test_an_odoo_instance_that_does_not_mount_its_data_sets_files_is_wrong() -> None:
    found = kinds_found(Given((OLD_ON_D1,), SERVING, data_sets=(D1_WITH_FILES,)), TK)
    assert found[Kind.MISPLACED] == (f"The instance old does not have files-d1 mounted at {FILES_PATH}", Shown.WRONG)
    assert kinds_found(Given((OLD_WITH_FILES,), SERVING, data_sets=(D1_WITH_FILES,)), TK) == {}


def test_a_second_files_volume_is_a_doubled_part_and_a_files_volume_is_never_taken_for_a_second_database_volume() -> None:
    doubled = D1.model_copy(update={"files": ("files-d1", "files-other")})
    assert (
        "2 files volumes (files-d1, files-other)"
        in kinds_found(Given((OLD_WITH_FILES,), SERVING, data_sets=(doubled,)), TK)[Kind.DOUBLED][0]
    )
    assert Kind.DOUBLED not in kinds_found(Given((OLD_WITH_FILES,), SERVING, data_sets=(D1_WITH_FILES,)), TK)


def test_an_instance_that_runs_another_image_than_its_builds_digest_is_wrong_and_a_move_to_that_build_replaces_it() -> None:
    other = OLD_WITH_FILES.model_copy(update={"build": BUILD_A.build, "other_image": "sha256:" + "f" * 64})
    given = Given((other,), SERVING, data_sets=(D1_WITH_FILES,))
    sentence, shown = kinds_found(given, TK)[Kind.NOT_ITS_BUILD]
    assert (sentence, shown) == (f"The instance old runs sha256:{'f' * 64}, which is not its build", Shown.WRONG)
    proxy = given.proxy()
    moved = lanes_on(proxy, TK).move(BUILD_A, GENERATION, 1)
    assert (moved.outcome, list(proxy.host.instances)) == (Outcome.SWITCHED, [moved.container_receiving_visitors])
    assert moved.container_receiving_visitors != "old"


def test_only_the_production_website_can_reach_a_production_sign_in_provider() -> None:
    connections = {"sign_in": {"hostname": "login.example", "address": "8.8.8.8"}}
    product = with_production_connections(connections)
    assert [each.hostname for each in product.web_endpoints_for("production")] == ["login.example"]
    assert not product.web_endpoints_for("testing")
    assert not product.web_endpoints_for("preview-1")
    assert product.jobs_for("production") is None
    assert product.settings_revision_for("testing") == TK.settings_revision_for("testing")
    assert product.settings_revision_for("production") != TK.settings_revision_for("production")
    with pytest.raises(ValueError, match="fixed public address"):
        with_production_connections({"sign_in": {"hostname": "login.example"}})


def test_a_website_that_lost_its_sign_in_connection_is_not_reported_as_good() -> None:
    product = with_production_connections({"sign_in": {"hostname": "login.example", "address": "8.8.8.8"}})
    target = BUILD_A.model_copy(update={"lane": "production", "settings_revision": product.settings_revision})
    lanes, proxy = lanes_and_proxy(product)
    serving = lanes.move_with_backup(target, GENERATION, 1, NOBODY).container_receiving_visitors
    assert serving is not None

    def shown() -> list[str]:
        lane = lanes.read(Scope(lane=(target.product, "production"))).lane(target.product, "production")
        return [finding.subject for finding in judge(lane, product, None).findings if finding.kind is Kind.DISCONNECTED]

    connected = proxy.host.instances[serving]
    assert not shown()
    proxy.host.instances[serving] = connected.model_copy(update={"egress_running": False})
    assert shown() == [egress_name(serving)]
    without = tuple(network for network in connected.networks if network != egress_name(serving))
    proxy.host.instances[serving] = connected.model_copy(update={"networks": without})
    assert shown() == [egress_name(serving)]
    assert lanes.move_with_backup(target, GENERATION, 2, NOBODY).container_receiving_visitors == serving
    assert not shown()


def test_production_jobs_are_separate_from_testing_approvals_and_generic_services() -> None:
    facts = TK.model_dump(mode="json")
    facts["odoo"]["production_jobs"] = {
        "connections": {"mail": {"hostname": "smtp.example", "address": "8.8.8.8", "port": 465}},
        "settings": {"FEED_TOKEN": "feed-v1"},
    }
    facts["odoo"]["testing"]["jobs"] = ["base.autovacuum_job"]
    product = Product.model_validate(facts)
    assert product.settings_revision_for("testing") == Product.model_validate(
        {**facts, "odoo": {**facts["odoo"], "production_jobs": None}}
    ).settings_revision_for("testing")
    live = product.run_for("production").jobs
    assert live is not None
    assert [end.hostname for end in live.endpoints] == ["smtp.example"]
    assert live.settings == {"FEED_TOKEN": "feed-v1"}
    assert product.run_for("preview-1").jobs is None
    assert not product.background_command("preview-1")
    assert product.run_for("testing").jobs is None
    approved = product.with_testing_settings({"scheduled_jobs": True})
    assert approved.background_command("testing") == product.background_command("production")
    testing = approved.run_for("testing").jobs
    assert testing is not None
    assert not testing.settings and not testing.endpoints
    assert approved.run_for("production").jobs == live
    facts["background_service"] = {"command": ["runner"]}
    with pytest.raises(ValueError):
        Product.model_validate(facts)
