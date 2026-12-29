import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import requests

from tests.bed import CONTROL_SHELL, odoo_directory, odoo_shell, on_control
from tests.watch import issue_bearer, revoke_bearer

CREATE = """
import json
import secrets
from odoo import fields
from odoo.addons.launchplane.reports import PRELAUNCH

product, subject, description = payload
products = env["launchplane.product"]
assert not products.search_count([("name", "=", product)])
users = env["res.users"].with_context(no_reset_password=True, mail_create_nosubscribe=True)
accounts = {}
for role, group in (("director", "base.group_system"), ("client", "launchplane.group_client")):
    login = f"{product}-{role}"
    assert not users.search_count([("login", "=", login)])
    password = secrets.token_urlsafe()
    user = users.create({
        "login": login, "name": login, "password": password,
        "group_ids": [fields.Command.set(env.ref(group).ids)],
    })
    accounts[role] = dict(login=login, password=password, user=user.id, partner=user.partner_id.id)
params = env["ir.config_parameter"].sudo()
admin = "launchplane.production_admin"
saved = f"launchplane.journey.previous.{product}"
params.set_str(saved, params.get_str(admin, ""))
params.set_str(admin, str(accounts["director"]["user"]))
host = env["launchplane.host"].search([("name", "=", subject)]).ensure_one()
row = products.create({
    "name": product, "description": description, "production_use": PRELAUNCH,
    "client_id": accounts["client"]["partner"], "responsible_id": accounts["director"]["user"],
})
env["launchplane.lane.registration"].create({"product_id": row.id, "name": "production", "host_id": host.id})
env.cr.commit()
print(json.dumps(accounts))
"""

REMOVE = """
import json

product, attachment = payload
products = env["launchplane.product"].search([("name", "=", product)])
host = env["launchplane.host"].search([("name", "=", attachment)])
requests = env["launchplane.request"].search([("product", "=", product), ("product_id", "in", products.ids)])
reviews = env["launchplane.release.review"].search([("product_id", "in", products.ids)])
notices = reviews["notice_id"]
requests.write({"release_review_id": False, "rollback_of_id": False, "rollback_to_id": False, "accepted_backup_id": False})
reviews.unlink()
notices.unlink()
requests.unlink()
env["launchplane.merge.receipt"].search([("product_id", "in", products.ids)]).unlink()
env["launchplane.backup"].search([("product_id", "in", products.ids)]).unlink()
env["launchplane.lane.registration"].search([("product_id", "in", products.ids)]).unlink()
env["launchplane.public.check"].search([("product_id", "in", products.ids)]).unlink()
products.unlink()
host.unlink()
users = env["res.users"].search([("login", "in", [f"{product}-director", f"{product}-client"])])
director = users.filtered(lambda user: user.login == f"{product}-director")
params = env["ir.config_parameter"].sudo()
admin = "launchplane.production_admin"
saved = f"launchplane.journey.previous.{product}"
if director and params.get_int(admin) == director.id:
    params.set_str(admin, params.get_str(saved, ""))
params.set_str(saved, "")
partners = users["partner_id"]
users.unlink()
partners.unlink()
env.cr.commit()
assert not env["launchplane.request"].search_count([("product", "=", product)])
assert not env["launchplane.product"].search_count([("name", "=", product)])
assert not env["launchplane.host"].search_count([("name", "=", attachment)])
print(json.dumps({"product": product, "host": attachment, "remaining": []}))
"""

INSTALLATION = """
import json
import sys
import requests

helper, repository, number = sys.argv[1:]
sys.path.insert(0, helper)
from github_identity import github_app_config, github_app_headers

config = github_app_config(repository=repository)
if config is None:
    raise SystemExit("The existing merge App is not configured.")
root = config.api_url.rstrip("/")
headers = github_app_headers(config)
permissions = {"actions": "read", "administration": "read", "checks": "read", "contents": "write",
               "pull_requests": "write", "statuses": "read"}
with requests.Session() as session:
    existing = session.get(f"{root}/repos/{repository}/installation", headers=headers, timeout=30, allow_redirects=False)
    if existing.status_code != 200:
        raise SystemExit(f"The merge App installation could not be read (HTTP {existing.status_code}).")
    installation = existing.json()["id"]
    response = session.post(
        f"{root}/app/installations/{installation}/access_tokens", headers=headers, timeout=30, allow_redirects=False,
        json={"repository_ids": [int(number)], "permissions": permissions},
    )
    if response.status_code != 201:
        raise SystemExit(f"The existing merge App refused this repository-scoped token (HTTP {response.status_code}).")
    token = response.json()["token"]
    scoped = {"Authorization": f"Bearer {token}"}
    try:
        actual = session.get(f"{root}/installation/repositories", headers=scoped, timeout=30, allow_redirects=False)
        if actual.status_code != 200 or [row["full_name"] for row in actual.json()["repositories"]] != [repository]:
            raise RuntimeError("The merge token was not limited to the Journey repository.")
    except (Exception, KeyboardInterrupt, SystemExit):
        session.delete(f"{root}/installation/token", headers=scoped, timeout=30, allow_redirects=False)
        raise
    print(json.dumps({"token": token, "revoke": f"{root}/installation/token"}))
"""

REVOKE = """
from pathlib import Path
from githubkit import GitHub
from githubkit.exception import RequestFailed

path = Path("/run/launchplane/merge/installation-token")
with GitHub(path.read_text().strip(), timeout=30, http_cache=False, auto_retry=False) as client:
    try:
        response = client.request("DELETE", "/installation/token")
    except RequestFailed as error:
        if error.response.status_code != 401:
            raise
    else:
        if response.status_code != 204:
            raise RuntimeError("The fixture merge token was not revoked.")
"""


def execute(code: str, *values: object) -> dict[str, Any]:
    out = odoo_shell(f"payload = {values!r}\n" + code)
    return json.loads(out.strip().splitlines()[-1])


def register(product: str, attachment: str, description: dict[str, Any]) -> dict[str, Any]:
    accounts = execute(CREATE, product, attachment, description)
    accounts["bearer"] = issue_bearer(CONTROL_SHELL, odoo_directory(), container(), product, hours=2)
    return accounts


def container() -> str:
    return on_control(f"cd {shlex.quote(odoo_directory())} && docker compose ps -q odoo").strip()


def clear(product: str, attachment: str) -> dict[str, Any]:
    revoke_bearer(CONTROL_SHELL, odoo_directory(), container(), product)
    return execute(REMOVE, product, attachment)


def stage_merge(product: str, repo: str, repo_id: int, github: Path) -> None:
    directory = shlex.quote(odoo_directory())
    fixture = json.dumps({"product": product, "repository": repo, "repository_id": repo_id})
    check = "test ! -e private/merge-fixture/fixture.json && test ! -e private/merge-fixture/installation-token"
    on_control(
        f"cd {directory} && {check} && umask 077 && install -d private/merge-fixture && cat > private/merge-fixture/fixture.json",
        given=fixture,
    )
    scoped = subprocess.run(  # noqa: S603
        [sys.executable, "-c", INSTALLATION, str(github.parent), repo, str(repo_id)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if scoped.returncode:
        raise RuntimeError(scoped.stderr.strip() or "The existing merge App did not mint a scoped token.")
    issued = json.loads(scoped.stdout)
    try:
        on_control(
            f"cd {directory} && umask 077 && cat > private/merge-fixture/installation-token && "
            "chown --reference=private/reader/app-id private/merge-fixture/{fixture.json,installation-token}",
            given=issued["token"],
        )
    except OSError, subprocess.SubprocessError, KeyboardInterrupt, SystemExit:
        revoked = requests.delete(
            issued["revoke"], headers={"Authorization": f"Bearer {issued['token']}"}, timeout=30, allow_redirects=False
        )
        if revoked.status_code not in (204, 401):
            raise RuntimeError("Could not revoke the unstaged merge token.") from None
        raise


def clear_merge(product: str) -> None:
    directory = shlex.quote(odoo_directory())
    if merge_is_clear():
        return
    raw = on_control(f"cd {directory} && cat private/merge-fixture/fixture.json")
    if json.loads(raw).get("product") != product:
        raise RuntimeError("The installed merge settings belong to another product and were kept.")
    try:
        on_control(
            f"cd {directory} && if test -s private/merge-fixture/installation-token; then "
            "docker compose exec -T worker /venv/bin/python -; fi",
            given=REVOKE,
        )
    finally:
        on_control(
            f"cd {directory} && rm -f private/merge-fixture/{{fixture.json,installation-token}} && "
            "test ! -e private/merge-fixture/fixture.json && test ! -e private/merge-fixture/installation-token"
        )


def merge_is_clear() -> bool:
    return (
        on_control(
            f"cd {shlex.quote(odoo_directory())} && "
            "if test ! -e private/merge-fixture/fixture.json && test ! -e private/merge-fixture/installation-token; "
            "then echo clear; fi"
        ).strip()
        == "clear"
    )


def hold_fixture(product: str) -> None:
    odoo_shell(
        f"product = env['launchplane.product'].search([('name', '=', {product!r})]).ensure_one()\n"
        "product.write({'releases_held': True})\n"
        "intents = env['launchplane.request'].search([('product_id', '=', product.id), ('lane', '=', 'testing'), "
        "('stands', '=', 'done'), ('retry_at', '!=', False)])\n"
        "intents.write({'retry_at': False})\nenv.cr.commit()\n"
    )


def registry_package(repository: str) -> dict[str, Any]:
    script = """
import json
import os
import sys
import requests

repository = sys.argv[1]
owner, name = repository.split("/")
headers = {"Authorization": f"Bearer {os.environ['LAUNCHPLANE_REGISTRY_PASSWORD']}",
           "Accept": "application/vnd.github+json"}
reply = requests.get(f"https://api.github.com/users/{owner}/packages/container/{name}",
    headers=headers, timeout=30, allow_redirects=False)
if reply.status_code == 404:
    print("{}")
else:
    if reply.status_code != 200:
        raise SystemExit(f"The registry reader could not confirm the package (HTTP {reply.status_code}).")
    row = reply.json()
    print(json.dumps({"id": row["id"], "visibility": row["visibility"], "repository": row["repository"]["full_name"]}))
"""
    run = shlex.join(["docker", "compose", "exec", "-T", "worker", "/venv/bin/python", "-", repository])
    return json.loads(on_control(f"cd {shlex.quote(odoo_directory())} && {run}", given=script))
