import secrets
from typing import Any
from uuid import uuid4

import pytest

from tests.bed import (
    hold,
    let_go,
    needs_test_bed,
    odoo_compose,
    odoo_exec,
    on_control,
    on_scratch,
    request_ended,
    stopped_executor,
    wait_for,
)
from tests.test_bed_people import rpc, signed_in
from tests.test_bed_planned_release import NEW, OLD, SAYS, SEED, Site, in_a_moment, in_worker
from tests.test_bed_stuck_site import DIRECTOR

pytestmark = [needs_test_bed, pytest.mark.isolated_bed(shared_as="keys")]
FOLDERS = "/run/launchplane/odoo-private-settings"
FIRST, SECOND, THIRD = (f"invented-{name}-{uuid4().hex}" for name in ("first", "second", "third"))
KEY = """
[site] = payload
key = env["launchplane.key"].search([("product_id.name", "=", site)])
print(json.dumps({"id": key.id, "state": key.state, "saved": len(key.value_ids)}))
"""


def key_of(site: Site) -> dict[str, Any]:
    return in_worker(KEY, site.name)


# What the website's own process was given, read on its server.
def arrived(site: Site) -> str:
    marks = f"--filter label=launchplane.product={site.name} --filter label=launchplane.lane=production"
    [web] = on_scratch(f"docker ps -q {marks} --filter label=launchplane.part=web").split()
    return on_scratch(f"docker exec {web} printenv MAIL_KEY").strip()


def test_a_key_moves_from_its_file_into_the_list_and_reaches_the_site_from_there() -> None:
    name = f"keyed-{uuid4().hex[:8]}"
    on_scratch(f"docker pull --quiet {OLD} && docker pull --quiet {NEW}")
    # As the version before the list left it: a live site whose release names a folder with its key.
    odoo_exec("worker", "sh", "-ec", f"mkdir -p {FOLDERS}/{name}/first && cat > {FOLDERS}/{name}/first/mail-key", given=FIRST)
    description = {"production_settings": {"MAIL_KEY": "mail-key"}, "odoo_bundle": "first"}
    site = Site(name, in_worker(SEED, [name], OLD, description)[name])
    assert arrived(site) == FIRST

    with stopped_executor():
        pass
    wait_for(lambda: key_of(site)["state"] == "used", seconds=90)
    assert arrived(site) == FIRST
    odoo_exec("worker", "rm", "-r", f"{FOLDERS}/{name}")

    def release(build: str) -> dict[str, Any]:
        return request_ended(site.accept(site.offer(build), in_a_moment(5)), seconds=300)

    assert release(NEW)["stands"] == "done"
    assert (site.answers, arrived(site)) == (SAYS[NEW], FIRST)

    account: dict[str, Any] = {"login": f"director-{uuid4().hex[:6]}", "password": secrets.token_urlsafe()}
    in_worker(DIRECTOR, account["login"], account["password"], name)
    account["user"] = in_worker("print(json.dumps(env['res.users'].search([('login', '=', payload[0])]).id))", account["login"])
    number = key_of(site)["id"]
    with signed_in(account) as director:

        def replace(value: str) -> dict[str, Any]:
            shown: dict[str, Any] = {"new_value": {}, "state": {}, "value_ids": {"fields": {"standing": {}}}}
            saved = rpc(director, "launchplane.key", "web_save", [[number], {"new_value": value}], specification=shown)
            assert saved["result"][0]["state"] == "waiting", saved
            assert value not in str(saved)
            applied = rpc(director, "launchplane.key", "action_apply", [[number]])
            return request_ended(int(applied["result"]["res_id"]), seconds=300)

        assert replace(SECOND)["stands"] == "done"
        assert (site.answers, arrived(site), key_of(site)["state"]) == (SAYS[NEW], SECOND, "used")

        refused = f"refuse.host.start_instance?only={name}-production"
        hold(refused)
        try:
            failed = replace(THIRD)
        finally:
            let_go(refused)
    assert failed["stands"] == "failed", failed
    assert (site.answers, arrived(site), key_of(site)["state"]) == (SAYS[NEW], SECOND, "waiting")

    assert release(OLD)["stands"] == "done"
    assert (site.answers, arrived(site)) == (SAYS[OLD], SECOND)
    logs = on_control(f"{odoo_compose()} logs --no-color odoo worker 2>&1")
    assert not [value for value in (FIRST, SECOND, THIRD) if value in logs], "A key is in Launchplane's log."
