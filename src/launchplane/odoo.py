import hashlib
import json
import shlex
from typing import Self

from pydantic import Base64Bytes, BaseModel, Field, model_validator

from launchplane.data_set import DATABASE_NAME
from launchplane.instance import Run
from launchplane.test_settings import CREDENTIAL, TestingPolicy, setting_rules
from launchplane.workflow import Publisher

# What every build of the kind is, as its shared base makes it: the server, who runs it and where it keeps its files.
SERVER, USER, FILES_PATH = "/odoo/odoo-bin", "ubuntu", "/volumes/data"
SCRUB_FILES = """\
import shutil
import sys
from pathlib import Path

root = Path(sys.argv[1])
if root.is_symlink() or not root.is_dir():
    raise SystemExit("The restored Odoo files directory could not be verified.")
for entry in root.iterdir():
    if entry.name == "filestore" and not entry.is_symlink() and entry.is_dir():
        continue
    if entry.is_symlink() or not entry.is_dir():
        entry.unlink()
    else:
        shutil.rmtree(entry)
"""
# Odoo reads its settings and its database login from its environment. It looks for its database in the one its login
# may connect to, answers on the port every instance does, and runs no scheduled job: that is the background service's.
SETTINGS = {
    "ODOO_RC": "/dev/null",
    "PGDATABASE_SYSTEM": DATABASE_NAME,
    "ODOO_DATA_DIR": FILES_PATH,
    "ODOO_HTTP_INTERFACE": "0.0.0.0",  # noqa: S104 inside its container, on networks with no way out
    "ODOO_HTTP_PORT": "80",
    "ODOO_LIST_DB": "False",
    "ODOO_MAX_CRON_THREADS": "0",
}
# How long an update may take. Its lane shows the back soon page for that long.
UPDATE_DEADLINE_SECONDS = 600
# Run by Odoo's own shell in the instance, so with the registry Odoo loads for its database: each declared module's
# state, and the declared attachment read through Odoo from its file.
CHECK = """\
import hashlib, json
want = json.loads({want!r})
installed = set(env["ir.module.module"].search([("state", "=", "installed")]).mapped("name"))
if missing := sorted(set(want["modules"]) - installed):
    raise SystemExit(f"The database {{env.cr.dbname}} does not have these modules installed: {{', '.join(missing)}}.")
read = [hashlib.sha256(each.raw).hexdigest() for each in env["ir.attachment"].search([("name", "=", want["attachment"])])]
if read != [want["sha256"]]:
    raise SystemExit(f"The attachment {{want['attachment']}} of the database {{env.cr.dbname}} must be there once with the "
                     f"SHA-256 {{want['sha256']}}. Read through Odoo from its file, it has: {{', '.join(read) or 'none'}}.")
"""

TESTING_FILES_CHECK = """\
from pathlib import Path

from odoo.tools import config

sessions = Path(config["data_dir"]) / "sessions"
if sessions.is_symlink() or any(path.is_symlink() or not path.is_dir() for path in sessions.rglob("*")):
    raise SystemExit("The restored files still contain Odoo sessions.")
"""

TESTING_CHECK = """\
import re

parameters = env["ir.config_parameter"].sudo()
if parameters.get_str("database.is_neutralized") != "True":
    raise SystemExit("The restored database has not been neutralized.")

credential = re.compile(settings["credential_pattern"], re.I)
local_keys = {"database.secret"}
for row in parameters.search([]):
    if (
        row.key not in local_keys and row.value and values.get(row.key) != row.value
        and (credential.search(row.key) or re.search(credential_shape, row.value))
    ):
        raise SystemExit("A credential is still configured on the testing copy.")

check_model_credentials(credential)

if any(server.smtp_host != "invalid" or server.smtp_user or server.smtp_pass for server in env["ir.mail_server"].search([])):
    raise SystemExit("An outgoing mail server is still enabled on the testing copy.")
if "payment.provider" in env and env["payment.provider"].search_count(
    ["|", ("is_published", "=", True), ("is_live", "=", True)], limit=1
):
    raise SystemExit("A payment provider is still enabled on the testing copy.")
if "fetchmail.server" in env and env["fetchmail.server"].search_count([], limit=1):
    raise SystemExit("An incoming mail server is still enabled on the testing copy.")
if env["ir.actions.server"].search_count(
    [("state", "=", "webhook"), ("webhook_url", "!=", "neutralization - disable webhook")], limit=1
):
    raise SystemExit("An outgoing webhook is still configured on the testing copy.")
autovacuum = env.ref("base.autovacuum_job")
approved = {autovacuum.id}
for xml_id in settings["jobs"]:
    job = env.ref(xml_id)
    if job._name != "ir.cron":
        raise SystemExit("An approved scheduled job does not identify an Odoo scheduled action.")
    approved.add(job.id)
if set(env["ir.cron"].search([]).ids) - {autovacuum.id} != approved - {autovacuum.id}:
    raise SystemExit("The enabled scheduled jobs differ from the testing lane's decision.")
for key in settings["remove"]:
    if parameters.get_str(key, "") != values.get(key, ""):
        raise SystemExit("A test connection differs from the testing lane's decision.")
for records, name, pattern in anonymization(settings["anonymize"]):
    if any((row[name] or "") != pattern.replace("{id}", str(row.id)) for row in records):
        raise SystemExit("The testing copy still contains data covered by its anonymization rules.")
"""

MODEL_CREDENTIALS = """\
from odoo.tools import SQL

credential_shape = (
    r"(-----BEGIN [A-Z ]*PRIVATE KEY-----|eyJ[A-Za-z0-9_-]+\\.eyJ[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk_live_[A-Za-z0-9]{12,}|"
    r"[Bb]earer [A-Za-z0-9_.~+/=-]{20,}|[A-Za-z][A-Za-z0-9+.-]*://[^/@\\s]+:[^/@\\s]+@|"
    r"https?://[^/\\s]+/\\S*webhooks?/\\S+|https?://hooks\\.slack\\.com/services/\\S+)"
)
nonsecret_columns = {
    ("res_groups", "api_key_duration", "double precision"),
    ("ir_ui_view", "key", "character varying"),
}

def stored_columns():
    env.cr.execute('''
        SELECT info.table_name, info.column_name, info.data_type
          FROM information_schema.columns AS info
          JOIN information_schema.tables AS relation USING (table_schema, table_name)
         WHERE info.table_schema = current_schema() AND relation.table_type = 'BASE TABLE'
    ''')
    return env.cr.fetchall()

def check_model_credentials(credential):
    if env["res.users.apikeys"].sudo().search_count([], limit=1):
        raise SystemExit("A copied Odoo login credential is still present on the testing copy.")
    mapped = set()
    model_names = {}
    for model_name in sorted(env):
        model = env[model_name]
        if model._abstract:
            continue
        model_names[model._table] = model_name
        for name, field in model._fields.items():
            if not field.store or field.inherited:
                continue
            mapped.add((model._table, name))
            if field.type == "binary" and field.attachment and credential.search(name):
                if env["ir.attachment"].sudo().search_count([("res_model", "=", model_name), ("res_field", "=", name)], limit=1):
                    raise SystemExit(f"A credential is still stored in {model_name} on the testing copy.")
    tests = {}
    for table, name, kind in stored_columns():
        if table in ("ir_config_parameter", "res_users_apikeys"):
            continue
        column = SQL.identifier(name)
        text = kind in ("character varying", "character", "text", "json", "jsonb", "bytea")
        if (table, name, kind) not in nonsecret_columns and (credential.search(name) or (text and (table, name) not in mapped)):
            nonempty = "octet_length(%s) > 0" if kind == "bytea" else "%s::text NOT IN ('', 'null', '{}', '[]')"
            check = SQL(nonempty, column)
            if table == env["ir.actions.server"]._table and name == "webhook_url":
                check = SQL("(%s AND %s <> %s)", check, column, "neutralization - disable webhook")
            tests.setdefault(table, []).append(check)
        if text:
            value = SQL("encode(%s, 'escape')", column) if kind == "bytea" else SQL("%s::text", column)
            tests.setdefault(table, []).append(SQL("%s ~ %s", value, credential_shape))
    for table, checks in tests.items():
        env.cr.execute(SQL("SELECT 1 FROM %s WHERE %s LIMIT 1", SQL.identifier(table), SQL(" OR ").join(checks)))
        if env.cr.fetchone():
            model = model_names.get(table, table)
            raise SystemExit(f"A credential-shaped or unclassified value is still stored in {model} on the testing copy.")
"""

ANONYMIZATION = """\
def anonymization(rules):
    for model, fields in rules.items():
        if model not in env:
            raise SystemExit("An anonymization rule names a model that is not installed.")
        records = env[model].sudo().with_context(active_test=False)
        for name, replacement in fields.items():
            field = records._fields.get(name)
            if field is None or not field.store or field.compute or field.type not in ("char", "text", "html"):
                raise SystemExit("An anonymization rule needs a stored text field.")
            yield records.search([]), name, replacement
"""

ANONYMIZE = """\
for records, name, pattern in anonymization(rules):
    if "{id}" not in pattern:
        records.write({name: pattern or False})
    else:
        for row in records:
            row.write({name: pattern.replace("{id}", str(row.id))})
env.cr.commit()
"""

SCRUB_CREDENTIALS = """\
import re
import secrets
from uuid import uuid4

parameters = env["ir.config_parameter"].sudo()
parameters.set_str("database.secret", secrets.token_urlsafe(48))
parameters.set_str("database.uuid", str(uuid4()))
credential = re.compile(pattern, re.I)
parameters.search([]).filtered(
    lambda row: row.key != "database.secret"
    and (credential.search(row.key) or re.search(credential_shape, row.value or ""))
).unlink()
columns = {(table, name) for table, name, _kind in stored_columns()}
env.cr.execute("UPDATE res_users SET password = NULL WHERE password IS NOT NULL")
if ("res_users", "totp_secret") in columns:
    env.cr.execute("UPDATE res_users SET totp_secret = NULL WHERE totp_secret IS NOT NULL")
if ("auth_totp_device", "key") in columns:
    env.cr.execute("DELETE FROM auth_totp_device")
if "iap.account" in env:
    env["iap.account"].sudo().search([]).unlink()
env["res.users.apikeys"].sudo().search([])._remove()
env.cr.commit()
"""

APPLY_TEST_SETTINGS = """\
parameters = env["ir.config_parameter"].sudo()
for key in settings["remove"]:
    parameters.set_str(key, values.get(key) or False)
for xml_id in settings["jobs"]:
    job = env.ref(xml_id)
    if job._name != "ir.cron":
        raise SystemExit("An approved scheduled job does not identify an Odoo scheduled action.")
    job.active = True
env.cr.commit()
"""


class FirstStart(BaseModel, extra="forbid", frozen=True):
    attachment: Base64Bytes


# What a product of the kind declares for itself. Its builds are runs of `workflow` in `repository`, published to `image`.
class Odoo(BaseModel, Publisher, extra="forbid", frozen=True):
    addons_path: list[str] = Field(min_length=1)
    modules: list[str] = Field(min_length=1)
    attachment: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # The modules a release to another build updates, on a copy of the lane's data. With none, a release copies nothing.
    update: list[str] = []
    first_start: FirstStart | None = None
    testing: TestingPolicy = TestingPolicy()

    @model_validator(mode="after")
    def check_attachment_digest(self) -> Self:
        if self.first_start and hashlib.sha256(self.first_start.attachment).hexdigest() != self.sha256:
            raise ValueError("The first-start attachment must have the declared SHA-256.")
        return self

    def initialize(self, pair: str) -> tuple[str, ...]:
        if self.first_start is None:
            return ()
        install = shlex.join((SERVER, "--init", ",".join(self.modules), "--stop-after-init", "--no-http"))
        script = f"""\
set -eu
entry=$(find {FILES_PATH} -mindepth 1 -printf x -quit)
if [ -n "$entry" ]; then echo 'The files volume contains an entry. First start left it alone.'; exit 1; fi
{install}
exec {SERVER} shell --no-http --log-level=error <<'ODOO'
import secrets
env["ir.attachment"].create({{"name": {self.attachment!r}, "raw": {self.first_start.attachment!r}}})
env.ref("base.user_admin").password = secrets.token_urlsafe(48)
env["ir.config_parameter"].set_str("launchplane.first_start", {pair!r})
env.cr.commit()
ODOO
"""
        return "timeout", str(UPDATE_DEADLINE_SECONDS), "sh", "-c", script

    @property
    def run(self) -> Run:
        return Run((SERVER,), SETTINGS | {"ODOO_ADDONS_PATH": ",".join(self.addons_path)}, USER, FILES_PATH)

    # Run by the build before its server is started: with a login, the files and no way out, and no scheduled job is run.
    @property
    def update_command(self) -> tuple[str, ...]:
        modules = ",".join(self.update)
        return "timeout", str(UPDATE_DEADLINE_SECONDS), SERVER, "--update", modules, "--stop-after-init", "--no-http"

    @property
    def check(self) -> tuple[str, ...]:
        return self.check_data(self.modules)

    def check_data(self, modules: list[str]) -> tuple[str, ...]:
        expected = {"modules": modules, "attachment": self.attachment, "sha256": self.sha256}
        script = CHECK.format(want=json.dumps(expected))
        return "sh", "-c", f"exec {SERVER} shell --no-http --log-level=error <<'CHECK'\n{script}CHECK\n"

    @property
    def scrub(self) -> tuple[str, ...]:
        return (
            "sh",
            "-ec",
            f"{shlex.join(('python3', '-c', SCRUB_FILES, FILES_PATH))}\n{SERVER} neutralize -d {DATABASE_NAME}\n"
            f"exec {SERVER} shell --no-http --log-level=error <<'ODOO'\npattern = {CREDENTIAL!r}\n"
            f"rules = {self.testing.anonymize!r}\n{ANONYMIZATION}{MODEL_CREDENTIALS}{SCRUB_CREDENTIALS}{ANONYMIZE}ODOO\n",
        )

    def apply_testing(self, decisions: dict[str, object]) -> tuple[str, ...]:
        return self.testing_shell(decisions, APPLY_TEST_SETTINGS)

    def testing_check(self, decisions: dict[str, object], *, restored: bool = False) -> tuple[str, ...]:
        files = TESTING_FILES_CHECK if restored else ""
        return self.testing_shell(decisions, files + MODEL_CREDENTIALS + TESTING_CHECK)

    def testing_shell(self, decisions: dict[str, object], script: str) -> tuple[str, ...]:
        rules = setting_rules(self.testing, decisions)
        return (
            "sh",
            "-c",
            f"exec {SERVER} shell --no-http --log-level=error <<'ODOO'\nimport json, os\n{rules}\n"
            'values = settings["parameters"] | {key: os.environ[var] for key, var in settings["credentials"].items()}\n'
            f"{ANONYMIZATION}{script}ODOO\n",
        )
