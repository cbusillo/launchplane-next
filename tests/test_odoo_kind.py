import hashlib
import json
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from pydantic import ValidationError

from launchplane.data_set import DATABASE_NAME
from launchplane.instance import RELEASE_COMMIT_VARIABLE, SITE_LANE_VARIABLE, Mount, Run
from launchplane.job_egress import egress_name, egress_revision, routes_for
from launchplane.judge import Kind, Shown
from launchplane.odoo import CURRENT_SCHEMA, FILES_PATH
from launchplane.product import BackgroundService, Product
from launchplane.steps import Check, MaintenanceOutcome, Outcome
from launchplane.test_settings import TestEndpoint as Endpoint
from launchplane.test_settings import TestingPolicy as Policy
from launchplane.test_settings import TestService as Service
from tests.odoo_product import ADDONS_PATH, BUILD_A, BUILD_B, MODULES, TK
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
from tests.test_copying import first as first_witness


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
    assert [endpoint.hostname for endpoint in active.run.testing_web_endpoints] == ["sandbox.example"]
    assert active.jobs_for("testing") is None
    assert not described.run.testing_web_endpoints
    assert policy.commands_for(active.testing_settings)["parameters"] == {"billing.mode": "sandbox"}
    assert set(policy.private_references(active.testing_settings).values()) == {"billing-test"}
    assert policy.commands_for({})["remove"] == ["billing.api_key", "billing.mode"]
    assert not policy.private_references({})
    with pytest.raises(ValueError, match=r"outside.example"):
        described.with_testing_settings({"outside.example": True})


def signed_in_testing(**provider: str) -> Product:
    assert TK.odoo is not None
    testing = Policy.model_validate(
        {
            "parameters": {"authentik_sso.provider_name": ["Test staff"], "feed.mode": ["sandbox"]},
            "credentials": {"feed.api_key": ["feed-test"]},
            "jobs": ["fixture.feed"],
            "endpoints": [{"hostname": "id.example", "address": "192.0.2.40"}],
            "sign_in_providers": {
                "fixture.staff": {
                    "client_id": "testing-app",
                    "auth_endpoint": "https://id.example/authorize/",
                    "validation_endpoint": "https://id.example/userinfo/",
                }
                | provider
            },
        }
    )
    return TK.model_copy(update={"odoo": TK.odoo.model_copy(update={"testing": testing})})


ON_TESTING: dict[str, object] = {
    "sign_in_provider": "fixture.staff",
    "authentik_sso.provider_name": "Test staff",
    "feed.mode": "sandbox",
    "feed.api_key": "feed-test",
    "scheduled_jobs": True,
}


def test_a_preview_takes_testings_sign_in_and_none_of_its_keys_jobs_or_other_settings() -> None:
    described = signed_in_testing(preview_client_id="preview-app")
    assert described.odoo is not None
    policy = described.odoo.testing
    taken = policy.preview_sign_in(ON_TESTING)
    assert taken == {"sign_in_provider": "fixture.staff", "authentik_sso.provider_name": "Test staff"}
    preview = described.with_testing_settings(taken)
    assert [each.hostname for each in preview.run.testing_web_endpoints] == ["id.example"]
    assert preview.jobs_for("preview-7") is None
    assert not policy.private_references(taken)
    commands = policy.commands_for(taken, "preview-7")
    assert commands["sign_in"] == {
        "client_id": "preview-app",
        "auth_endpoint": "https://id.example/authorize/",
        "validation_endpoint": "https://id.example/userinfo/",
        "data_endpoint": "",
        "scope": "openid profile email",
        "xml_id": "fixture.staff",
    }
    assert commands["jobs"] == ()
    on_testing = policy.commands_for(ON_TESTING)["sign_in"]
    assert isinstance(on_testing, dict)
    assert on_testing["client_id"] == "testing-app"
    assert not policy.preview_sign_in({})


def test_a_preview_has_no_sign_in_until_the_product_names_its_application() -> None:
    described = signed_in_testing()
    assert described.odoo is not None
    policy = described.odoo.testing
    assert not policy.preview_sign_in(ON_TESTING)
    assert policy.commands_for({"sign_in_provider": "fixture.staff"}, "preview-7")["sign_in"] is None


def test_adding_a_preview_sign_in_keeps_what_testing_and_production_already_passed() -> None:
    before, after = signed_in_testing(), signed_in_testing(preview_client_id="preview-app")
    for lane in ("testing", "production"):
        assert after.matches_revision(before.settings_revision_for(lane), lane)
    assert not after.matches_revision(before.settings_revision_for("preview-7"), "preview-7")


@pytest.mark.parametrize("lane", ["testing", "preview-7"])
def test_a_site_reaches_its_sign_in_server_and_still_does_after_a_pause(lane: str) -> None:
    described = signed_in_testing(preview_client_id="preview-app")
    product = described.with_testing_settings({"sign_in_provider": "fixture.staff"})
    proxy = PretendProxy(PretendHost())
    lanes = lanes_on(proxy, product)
    moved = lanes.move(BUILD_A.model_copy(update={"lane": lane}), EARLIER, 1)
    web = moved.container_receiving_visitors
    assert moved.outcome == Outcome.SWITCHED
    assert web is not None
    assert egress_name(web) in proxy.host.instances[web].networks
    assert all(proxy.host.networks[name] for name in proxy.host.instances[web].networks)
    lanes.begin_maintenance(BUILD_A.product, lane)
    assert lanes.end_maintenance(BUILD_A.product, lane).outcome == MaintenanceOutcome.ENDED
    assert proxy.loaded_to(moved.web_address) == web


def test_a_preview_still_pauses_wakes_and_updates_when_the_product_drops_its_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    declared = signed_in_testing(preview_client_id="preview-app").with_lane_settings("preview-7", ON_TESTING)
    dropped = TK.with_lane_settings("preview-7", ON_TESTING)
    assert not dropped.testing_settings
    proxy = PretendProxy(PretendHost())
    target = BUILD_A.model_copy(update={"lane": "preview-7"})
    lanes = lanes_on(proxy, declared)
    moved = lanes.move(target, EARLIER, 1)
    first = moved.container_receiving_visitors
    assert first is not None
    assert egress_name(first) in proxy.host.instances[first].networks

    monkeypatch.setattr(lanes, "read_product", Mock(return_value=dropped))
    lanes.begin_maintenance(BUILD_A.product, "preview-7")
    assert lanes.end_maintenance(BUILD_A.product, "preview-7").outcome == MaintenanceOutcome.ENDED
    updated = lanes.move(target.model_copy(update={"build": BUILD_B.build}), GENERATION, 1, first_witness())
    second = updated.container_receiving_visitors
    assert updated.outcome == Outcome.SWITCHED
    assert second not in (None, first)
    assert egress_name(str(second)) not in proxy.host.instances[str(second)].networks


def test_production_never_gets_the_testing_sign_in_route() -> None:
    product = signed_in_testing(preview_client_id="preview-app").with_testing_settings({"sign_in_provider": "fixture.staff"})
    proxy = PretendProxy(PretendHost())
    moved = lanes_on(proxy, product).move(BUILD_A.model_copy(update={"lane": "production"}), EARLIER, 1)
    web = moved.container_receiving_visitors
    assert web is not None
    assert egress_name(web) not in proxy.host.instances[web].networks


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


def test_private_settings_stay_away_from_bots_odoo_and_the_process() -> None:
    plain = Product(health_path="/health")
    website = Product(health_path="/health", production_settings={"MAIL_KEY": "mail"})
    assert website.settings_revision_for("testing") == plain.settings_revision_for("testing")
    assert website.settings_revision != plain.settings_revision
    checked = Product.model_validate(website.model_dump() | {"production_destinations": {"mail": {"command": ["check-mail"]}}})
    assert checked.settings_revision_for("testing") == plain.settings_revision_for("testing")
    refusals = [{"single_instance": True}, TK.model_dump(mode="json"), {"production_destinations": {"undeclared": None}}]
    for name in ("PATH", "PGPASSWORD", SITE_LANE_VARIABLE, RELEASE_COMMIT_VARIABLE):
        settings: dict[str, Any] = {"production_settings": {name: "mail"}}
        refusals += [settings, {"background_service": {"command": ["work"], **settings}}]
    for refused in refusals:
        with pytest.raises(ValidationError):
            Product.model_validate(website.model_dump() | refused)


@pytest.mark.parametrize(
    "declared",
    [
        {"production_settings": {"SITE_KEY": "site"}},
        {"background_service": BackgroundService(command=["work"], production_settings={"JOB_KEY": "job"})},
    ],
)
def test_the_same_build_on_testing_starts_again_for_a_newly_declared_value(declared: dict[str, object]) -> None:
    after = WITH_DATA.model_copy(update=declared)
    proxy = PretendProxy(PretendHost())
    served: list[str | None] = []
    for number, product in enumerate((WITH_DATA, after, after)):
        lanes_on(proxy, product).move(WEBSITE_BUILD, f"{number}" * 32, 1)
        served.append(proxy.written[WEB_ADDRESS])
    first, second, third = served
    assert first != second == third
    assert after.settings_revision_for("preview-1") == WITH_DATA.settings_revision_for("preview-1")


def test_odoo_looks_for_its_database_in_the_one_database_its_login_may_connect_to() -> None:
    assert SETTINGS["PGDATABASE_SYSTEM"] == DATABASE_NAME


def test_odoo_is_given_the_addons_path_its_product_declares_and_not_the_one_its_image_holds() -> None:
    assert SETTINGS["ODOO_ADDONS_PATH"] == ",".join(ADDONS_PATH)


# What Odoo holds, as the check script reads it through `env`: the installed modules, each listed file with the
# checksum in its rows, and the folder Odoo keeps the files in.
@dataclass
class OdooAsRead:
    installed: list[str] = field(default_factory=lambda: [*MODULES, "base"])
    files: dict[str, str] = field(default_factory=dict[str, str])
    store: Path = Path("/nowhere")

    @property
    def cr(self) -> SimpleNamespace:
        return SimpleNamespace(dbname="app", execute=Mock(), fetchall=lambda: list(self.files.items()))

    def __getitem__(self, model: str) -> OdooAsRead:
        assert model in ("ir.module.module", "ir.attachment")
        return self

    def search(self, domain: list[object]) -> OdooAsRead:
        assert domain == [("state", "=", "installed")]
        return self

    def mapped(self, name: str) -> list[str]:
        assert name == "name"
        return self.installed

    def _filestore(self) -> str:
        return str(self.store)


# The script the check command hands to Odoo's shell, run as that shell runs it: with `env` given.
def run_check(read: OdooAsRead, product: Product = TK) -> None:
    command = product.check("web").command
    script = command[2].split("<<'CHECK'\n")[1].removesuffix("CHECK\n")
    # The schema part reads PostgreSQL and Odoo's registry; the Odoo tests run it on a real database.
    assert script.startswith(CURRENT_SCHEMA)
    exec(script.removeprefix(CURRENT_SCHEMA), {"env": read})  # noqa: S102 the product's own check script


LISTED_FILE = b"invented bytes of a listed file\n"
LISTED_SHA1 = hashlib.sha1(LISTED_FILE, usedforsecurity=False).hexdigest()
LISTED = {f"{LISTED_SHA1[:2]}/{LISTED_SHA1}": LISTED_SHA1}


def test_the_check_passes_a_database_with_every_declared_module_installed_and_its_listed_file_in_the_volume(tmp_path: Path) -> None:
    [name] = LISTED
    (tmp_path / name).parent.mkdir()
    (tmp_path / name).write_bytes(LISTED_FILE)
    run_check(OdooAsRead(files=LISTED, store=tmp_path))


CHECK_FAILS = {
    "a declared module is not installed": (
        OdooAsRead(installed=["base", "crm"]),
        "does not have these modules installed: auth_passkey",
    ),
    "the files volume is missing": (OdooAsRead(files=LISTED), "lists 1 attachment files and its files volume holds 0 of them"),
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
    product = TK.model_copy(update={"odoo": odoo.model_copy(update={"modules": [hostile]})})
    with pytest.raises(SystemExit, match="does not have these modules installed: x"):
        run_check(OdooAsRead(), product)
    assert product.check("web").command[2].count("\nCHECK\n") == 1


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


def test_production_jobs_are_separate_from_testing_approvals_and_generic_services() -> None:
    facts = TK.model_dump(mode="json")
    facts["odoo"]["production_jobs"] = {
        "settings": {"FEED_TOKEN": "feed-v1"},
    }
    facts["odoo"]["testing"]["jobs"] = ["base.autovacuum_job"]
    product = Product.model_validate(facts)
    assert product.settings_revision_for("testing") == Product.model_validate(
        {**facts, "odoo": {**facts["odoo"], "production_jobs": None}}
    ).settings_revision_for("testing")
    live = product.run_for("production").jobs
    assert live is not None
    assert not live.endpoints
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


@pytest.mark.parametrize("folder", ["there", "missing"])
def test_a_site_starts_with_its_log_layout_and_without_it_when_that_cannot_be_written(folder: str, tmp_path: Path) -> None:
    (tmp_path / "there").mkdir()
    shell, flag, script, *_server = TK.run.command
    # The stand-in server loads the layout as Odoo does, in its own process.
    server = """
import json, logging.config, os, sys
layout = os.getenv("ODOO_LOG_CONFIG")
if layout:
    logging.config.dictConfig(json.load(open(layout)))
print(json.dumps([sys.argv[1:], bool(layout)]))
"""
    started = subprocess.run(  # noqa: S603
        [shell, flag, script.replace("/tmp", str(tmp_path / folder)), sys.executable, "-c", server, "--workers=3", "a b"],  # noqa: S108
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(started.stdout) == [["--workers=3", "a b"], folder == "there"]
