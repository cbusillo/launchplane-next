import json
import shlex
from typing import Final, Self

from pydantic import Base64Bytes, BaseModel, Field, model_validator

from launchplane.data_set import DATABASE_NAME
from launchplane.instance import TEST_KEY, DataSetUse, LaneBuild, Run
from launchplane.steps import Update
from launchplane.test_settings import (
    CREDENTIAL,
    ModelName,
    PrivateVariables,
    SecretName,
    TestEndpoint,
    TestingPolicy,
    TestService,
    setting_rules,
)
from launchplane.workflow import Publisher

# What every build of the kind is, as its shared base makes it: the server, who runs it and where it keeps its files.
FOUND_EMPTY: Final = "The new site is empty. Installing."
SERVER, USER, FILES_PATH = "/odoo/odoo-bin", "ubuntu", "/volumes/data"
JOBS_COMMAND: Final = (SERVER, "--no-http", "--max-cron-threads=1")
# What stops a check of ours is told in our own words, with at most the names of models and fields. Only such a line begins like
# this. Anything else in a log may be the site's, with a customer's name in it. What names a setting leaves through builtins.
OWN_WORDS: Final = "Launchplane's own check: "
MARK_OWN_WORDS: Final = f"""\
import builtins
class SystemExit(builtins.SystemExit):
    def __init__(self, said=None):
        super().__init__({OWN_WORDS!r} + said if isinstance(said, str) else said)
"""


def own_words(log: str) -> str:
    said = [line.removeprefix(OWN_WORDS) for line in log.splitlines() if line.startswith(OWN_WORDS)]
    return said[-1] if said else ""


SCRUB_FILES: Final = """\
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
SETTINGS: Final = {
    "ODOO_RC": "/dev/null",
    "PGDATABASE_SYSTEM": DATABASE_NAME,
    "ODOO_DATA_DIR": FILES_PATH,
    "ODOO_HTTP_INTERFACE": "0.0.0.0",  # noqa: S104 inside its container, on networks with no way out
    "ODOO_HTTP_PORT": "80",
    "ODOO_PROXY_MODE": "True",
    "ODOO_LIST_DB": "False",
    "ODOO_MAX_CRON_THREADS": "0",
}
# A sign-in callback carries its tokens in the address, and Odoo adds the start of a key or session. Of each request the
# web writes only what the slow-site check reads. Every other line keeps Odoo's own layout.
REQUEST_LINE: Final = (
    '%(asctime)s %(process)d %(levelname)s %(dbname)s %(name)s: - "- HTTP/?" %(http_response_status)s %(http_response_body)s'
    " %(query_count)s %(query_time).3f %(remaining_time).3f %(cursor_mode)s"
)
LOG_LAYOUT: Final = json.dumps(
    {
        "version": 1,
        "keep_odoo_default": True,
        "formatters": {"request": {"format": REQUEST_LINE}},
        "handlers": {"request": {"class": "logging.StreamHandler", "formatter": "request"}},
        "loggers": {"odoo.http.server": {"handlers": ["request"], "propagate": False}},
    }
)
# Odoo refuses to start when the layout it is told to read is missing. So each start writes it, and starts without it when
# that fails.
START: Final = (
    f"if printf %s {shlex.quote(LOG_LAYOUT)} > /tmp/launchplane-log.json; "
    'then export ODOO_LOG_CONFIG=/tmp/launchplane-log.json; fi; exec "$0" "$@"'
)
# How long an update may take. Its lane shows the back soon page for that long.
UPDATE_DEADLINE_SECONDS: Final = 600
READ_ADDON_SCOPE: Final = r"""import json
import sys
from pathlib import Path

sys.path.insert(0, '/odoo')
from odoo.modules.module import Manifest, initialize_sys_path
from odoo.tools import config

config.parse_config(['-c', '/dev/null', '--addons-path', sys.argv[1]], setup_logging=False)
initialize_sys_path()
core = {Path(path).resolve() for path in (config.addons_base_dir, config.addons_community_dir, '/opt/enterprise')}
local = {Path(path).resolve() for path in config['addons_path']} - core
updates, missing = [], []
for name in json.loads(sys.argv[2]):
    manifest = Manifest.for_addon(name, display_warning=False)
    if manifest is None or not manifest['installable']:
        missing.append(name)
    else:
        directory = Path(manifest.path)
        parent = directory.parent.resolve()
        if parent in core or directory.resolve().parent in core:
            continue
        if parent in local:
            updates.append(name)
        else:
            missing.append(name)
print(json.dumps({'updates': updates, 'missing': missing}))
"""
# Run by Odoo's own shell in the instance, so with the registry Odoo loads for its database: each declared module's
# state, and the files its attachment rows name, looked for where Odoo keeps them. A site may hold a few rows whose
# file was lost long ago, and a faithful copy of it must pass. So the check allows one in ten: of the named files to
# be absent, and of the sixteen it reads to be unlike their rows.
CHECK: Final = """\
import hashlib, json, os
want = json.loads({want!r})
installed = set(env["ir.module.module"].search([("state", "=", "installed")]).mapped("name"))
if missing := sorted(set(want["modules"]) - installed):
    raise SystemExit(f"The database {{env.cr.dbname}} does not have these modules installed: {{', '.join(missing)}}.")
env.cr.execute("SELECT store_fname, max(checksum) FROM ir_attachment WHERE store_fname <> '' GROUP BY store_fname")
listed = dict(env.cr.fetchall())
store = env["ir.attachment"]._filestore()
kept = set()
for folder in os.scandir(store) if os.path.isdir(store) else ():
    if folder.is_dir(follow_symlinks=False):
        kept.update(f"{{folder.name}}/{{entry.name}}" for entry in os.scandir(folder.path) if entry.is_file(follow_symlinks=False))
found = sorted(listed.keys() & kept)
if (len(listed) - len(found)) * 10 > len(listed):
    raise SystemExit(f"The database {{env.cr.dbname}} lists {{len(listed)}} attachment files and its files volume holds "
                     f"{{len(found)}} of them. The volume is empty, incomplete or belongs to other data.")
def unlike(name):
    try:
        with open(os.path.join(store, name), "rb") as stream:
            return listed[name] not in (None, hashlib.file_digest(stream, "sha1").hexdigest())
    except OSError:
        return True
count = min(16, len(found))
read = [found[number * len(found) // count] for number in range(count)]
if (damaged := sum(map(unlike, read))) * 10 > count:
    raise SystemExit(f"The check read {{count}} attachment files of the database {{env.cr.dbname}} from its files "
                     f"volume. {{damaged}} could not be read or do not match their rows, so the volume's files are damaged.")
"""

CHECK_REGISTRY: Final = """\
loaded_modules = env.registry._init_modules
installed_modules = set(env["ir.module.module"].search([("state", "in", ("installed", "to upgrade", "to remove"))]).mapped("name"))
if missing := sorted(installed_modules - loaded_modules):
    raise SystemExit(f"The installed modules could not be loaded: {', '.join(missing)}.")
"""

# An earlier build may be checked on data a newer build updated. It must load every installed module and find each
# field it stores where and as it stores it, or it serves errors from data it cannot read. Odoo's own update converts a
# column whose type is not the field's, so the same comparison finds what an update would have had to change. A
# many-to-many field reads both columns of its relation table.
STORED_COLUMNS: Final = """\
env.cr.execute("SELECT table_name, column_name, udt_name FROM information_schema.columns WHERE table_schema = current_schema()")
present = {(table, column): kind for table, column, kind in env.cr.fetchall()}
unread = sorted(
    f"{model._table}.{field.name}"
    for model in (env[name] for name in env.registry)
    if model._auto and not model._abstract
    for field in model._fields.values()
    if field.store
    and (
        (field.column_type and present.get((model._table, field.name)) != field.column_type[0])
        or (field.type == "many2many" and not {(field.relation, field.column1), (field.relation, field.column2)} <= present.keys())
    )
)
if unread:
    raise SystemExit(f"The database does not store these fields as this build reads them: {', '.join(unread[:20])}.")
"""
CURRENT_SCHEMA: Final = CHECK_REGISTRY + STORED_COLUMNS

TESTING_FILES_CHECK: Final = """\
from pathlib import Path

from odoo.tools import config

sessions = Path(config["data_dir"]) / "sessions"
if sessions.is_symlink() or any(path.is_symlink() or not path.is_dir() for path in sessions.rglob("*")):
    raise SystemExit("The restored files still contain Odoo sessions.")
"""

APPROVED_TEST_JOBS: Final = """\
def approved_test_jobs():
    jobs = env["ir.cron"]
    for xml_id in settings["jobs"]:
        job = env.ref(xml_id)
        if job._name != "ir.cron":
            raise SystemExit("An approved scheduled job does not identify an Odoo scheduled action.")
        jobs |= job
    return jobs
"""

APPROVED_SIGN_IN: Final = """\
disabled_sign_in = "https://disabled.invalid/"

def test_sign_in():
    declared = settings["sign_in"]
    if not declared:
        return None, {}
    provider = env.ref(declared["xml_id"])
    if provider._name != "auth.oauth.provider":
        raise SystemExit("The testing sign-in setting must name an Odoo OAuth provider.")
    return provider, {name: value for name, value in declared.items() if name != "xml_id"}
"""

TESTING_CHECK: Final = """\
import builtins
import re

parameters = env["ir.config_parameter"].sudo()
if parameters.get_str("database.is_neutralized") != "True":
    raise SystemExit("The restored database has not been neutralized.")

for site in public_websites():
    bundle = site.with_context(website_id=site.id).env["ir.qweb"]._get_asset_bundle("web.assets_frontend", js=False)
    bundle.preprocess_css()
    if bundle.css_errors:
        raise SystemExit("web.assets_frontend: Odoo could not build the website stylesheet.")
credential = re.compile(settings["credential_pattern"], re.I)
local_keys = {"database.secret"}
parameter_problem = any(
    row.key not in local_keys and row.value and values.get(row.key) != row.value
    and credential_parameter(row.key, credential)
    for row in parameters.search([])
)

check_model_credentials(credential, settings["safe_fields"], restored={restored}, parameter_problem=parameter_problem)

provider, sign_in = test_sign_in()
if "auth.oauth.provider" in env:
    all_providers = env["auth.oauth.provider"].search([])
    enabled = all_providers.filtered("enabled")
    others = all_providers - provider if provider else all_providers
    if (enabled.ids != (provider.ids if provider else [])
        or (provider and any((provider[key] or "") != value for key, value in sign_in.items()))
        or any(row.validation_endpoint != disabled_sign_in or row.data_endpoint for row in others)):
        raise SystemExit("The enabled sign-in provider differs from the testing lane's decision.")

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
if env["ir.cron"].search([]) - autovacuum != approved_test_jobs() - autovacuum:
    raise SystemExit("The enabled scheduled jobs differ from the testing lane's decision.")
for key in settings["remove"]:
    if parameters.get_str(key, "") != values.get(key, ""):
        raise builtins.SystemExit(f"Testing setting {key} changed. Check its test value or key file and refresh testing.")
for records, name, pattern in anonymization(settings["anonymize"]):
    if any((row[name] or "") != pattern.replace("{id}", str(row.id)) for row in records):
        raise SystemExit("The testing copy still contains data covered by its anonymization rules.")
"""

MODEL_CREDENTIALS: Final = """\
from odoo.tools import SQL

text_kinds = ("character varying", "character", "text", "json", "jsonb")
scannable_kinds = (*text_kinds, "bytea")
endpoint = r"^https?://[^/@\\s?#]+([/?#][^\\s]*)?$"
nonsecret_parameters = {
    "auth_oauth.authorization_header", "auth_signup.invitation_scope", "auth_signup.reset_password",
    "auth_signup.template_user_id", "auth_totp.policy",
}
nonsecret_columns = {
    ("ir_attachment", "key", "character varying"),
    ("res_groups", "api_key_duration", "double precision"),
    ("ir_ui_view", "key", "character varying"),
    ("ir_asset", "key", "character varying"),
    ("ir_model", "website_form_key", "character varying"),
    ("payment_provider", "auth_msg", "jsonb"),
}

def credential_parameter(name, credential):
    return name not in nonsecret_parameters and credential.search(name) is not None

def stored_columns():
    env.cr.execute('''
        SELECT info.table_name, info.column_name, info.data_type
          FROM information_schema.columns AS info
          JOIN information_schema.tables AS relation USING (table_schema, table_name)
         WHERE info.table_schema = current_schema() AND relation.table_type = 'BASE TABLE'
    ''')
    return env.cr.fetchall()

def stored_model_columns():
    return {
        (model._table, name): field.type
        for model in (env[name] for name in sorted(env))
        if not model._abstract
        for name, field in model._fields.items()
        if field.store and not field.inherited
    }

def remove_retired_columns(declared, stored):
    live = stored_model_columns()
    for table, column, kind in stored:
        if column not in declared.get(table, ()):
            continue
        if (table, column) in live or kind not in scannable_kinds:
            raise SystemExit(f"The retired column declaration names active or unsupported storage: {table}.{column}.")
        env.cr.execute(SQL("ALTER TABLE %s DROP COLUMN %s", SQL.identifier(table), SQL.identifier(column)))

def approved_fields(declarations):
    approved = set()
    for name, fields in declarations.items():
        if name not in env:
            raise SystemExit("A safe field declaration names a model that is not installed.")
        model = env[name]
        for name in fields:
            field = model._fields.get(name)
            if field is None or not field.store or field.inherited:
                raise SystemExit(f"A safe field declaration must name a stored field in {model._name}.")
            approved.add((model._table, name))
    return approved


# People sign in to a copy with their own password and second factor. Each is let through only as Odoo stores it.
peoples_sign_in = {
    ("res_users", "password"): r"^[$]pbkdf2-sha512[$][0-9]+[$][A-Za-z0-9./]+[$][A-Za-z0-9./]+$",
    ("res_users", "totp_secret"): r"^[A-Z2-7]+=*$",
}


def check_model_credentials(credential, declarations=None, *, restored=True, parameter_problem=False):
    blocked = {"ir.config_parameter"} if parameter_problem else set()
    approved = approved_fields(declarations or {})
    if env["res.users.apikeys"].sudo().search_count([("scope", "!=", TEST_KEY)], limit=1):
        blocked.add("res.users.apikeys")
    mapped = stored_model_columns()
    model_names = {}
    for model_name in sorted(env):
        model = env[model_name]
        if model._abstract:
            continue
        model_names[model._table] = model_name
        for name, field in model._fields.items():
            if not field.store or field.inherited:
                continue
            pair = (model._table, name)
            if field.type == "binary" and field.attachment and credential.search(name) and pair not in approved:
                if env["ir.attachment"].sudo().search_count([("res_model", "=", model_name), ("res_field", "=", name)], limit=1):
                    blocked.add(model_name)
    tests = {}
    for table, name, kind in stored_columns():
        if table in ("ir_config_parameter", "res_users_apikeys"):
            continue
        column = SQL.identifier(name)
        pair = (table, name)
        text = kind in scannable_kinds
        # A link holds only the number of another row, whatever its name.
        named = credential.search(name) and mapped.get(pair) not in ("boolean", "selection", "many2one")
        unclassified = text and pair not in mapped
        if pair == ("mail_guest", "access_token"):
            database_uuid = env["ir.config_parameter"].sudo().get_str("database.uuid")
            pattern = rf"^{re.escape(database_uuid)}:[0-9a-f]{{32}}$" if database_uuid else None
            tests.setdefault(table, []).append(SQL("(%s ~ %s) IS NOT TRUE", column, pattern))
        elif not restored and pair == ("website_visitor", "access_token"):
            tests.setdefault(table, []).append(SQL(
                "access_token IS DISTINCT FROM coalesce(partner_id::text, substring(access_token from '^[0-9a-f]{32}$'))"
            ))
        elif pair in peoples_sign_in:
            tests.setdefault(table, []).append(SQL("(%s <> '' AND %s !~ %s)", column, column, peoples_sign_in[pair]))
        elif pair not in approved and (unclassified or (named and (table, name, kind) not in nonsecret_columns)):
            nonempty = "octet_length(%s) > 0" if kind == "bytea" else "%s::text NOT IN ('', 'null', '{}', '[]')"
            check = SQL(nonempty, column)
            if table == env["ir.actions.server"]._table and name == "webhook_url":
                check = SQL("(%s AND %s <> %s)", check, column, "neutralization - disable webhook")
            if not unclassified and name.endswith("_endpoint") and mapped.get(pair) == "char":
                check = SQL("(%s AND %s !~* %s)", check, column, endpoint)
            tests.setdefault(table, []).append(check)
    for table, checks in tests.items():
        env.cr.execute(SQL("SELECT 1 FROM %s WHERE %s LIMIT 1", SQL.identifier(table), SQL(" OR ").join(checks)))
        if env.cr.fetchone():
            blocked.add(model_names.get(table, table))
    if blocked:
        models = ", ".join(sorted(blocked))
        raise SystemExit(f"A credential field or unclassified column is still populated in {models} on the testing copy.")
""".replace("TEST_KEY", repr(TEST_KEY))

DATABASE_SCAN: Final = r"""
import sys
from hashlib import sha256
from time import monotonic

from psycopg2 import Error

sys.path.insert(0, "/opt")
from launchplane_secret_scan import COPY_CONFIG, COPY_SCANNER, SecretScanUnavailable, scan_fields


def fields_to_scan():
    allowed_parameters = [SQL("key = %s", "database.secret")]
    allowed_parameters += [
        SQL("(key = %s AND encode(sha256(convert_to(value, 'UTF8')), 'hex') = %s)", name, sha256(value.encode()).hexdigest())
        for name, value in values.items() if value
    ]
    for table, name, kind in stored_columns():
        if kind not in scannable_kinds:
            continue
        field = f"{table}.{name}"
        if not re.fullmatch(r"[a-zA-Z_0-9]+\.[a-zA-Z_0-9]+", field):
            raise SystemExit("The scanner cannot identify a stored field.")
        column = SQL.identifier(name)
        value = SQL("encode(%s, 'escape')", column) if kind == "bytea" else SQL("%s::text", column)
        within_scope = SQL("%s IS NOT NULL", column)
        if (table, name) == ("ir_config_parameter", "value"):
            value = SQL("key || ' = ' || value")
            within_scope = SQL("%s AND NOT (%s)", within_scope, SQL(" OR ").join(allowed_parameters))
        yield field, SQL(
            "COPY (SELECT %s FROM %s WHERE %s) TO STDOUT (FORMAT CSV, DELIMITER %s, QUOTE %s, ESCAPE %s)",
            value, SQL.identifier(table), within_scope, chr(1), chr(2), chr(3),
        )


def copy_scan_field(query, stream):
    env.cr.copy_expert(env.cr.mogrify(query).decode(), stream)


try:
    seconds = int(scan_deadline - monotonic())
    if seconds <= 0:
        raise SecretScanUnavailable("The testing copy's check used the time available for scanning.")
    findings = scan_fields(fields_to_scan(), copy_scan_field, binary=COPY_SCANNER, config=COPY_CONFIG, timeout=seconds)
except (Error, SecretScanUnavailable):
    raise SystemExit("Could not complete the secret scan on the testing copy.") from None
for rule, field in findings:
    print(f"{rule}\t{field}")
if findings:
    raise SystemExit("The testing copy contains fields that matched secret scanner rules.")
"""

ANONYMIZATION: Final = """\
def anonymization(rules, keep_names=()):
    for model, fields in rules.items():
        if model not in env:
            raise SystemExit("An anonymization rule names a model that is not installed.")
        records = env[model].sudo().with_context(active_test=False, tracking_disable=True)
        for name, replacement in fields.items():
            field = records._fields.get(name)
            if field is None or not field.store or field.compute or field.type not in ("char", "text", "html"):
                raise SystemExit("An anonymization rule needs a stored text field.")
            domain = [("id", "not in", keep_names)] if (model, name) == ("res.partner", "name") else []
            yield records.search(domain), name, replacement
def anonymize(rules, keep_names=()):
    for records, name, pattern in anonymization(rules, keep_names):
        if "{id}" not in pattern:
            records.write({name: pattern or False})
        else:
            for row in records:
                row.write({name: pattern.replace("{id}", str(row.id))})

def public_websites():
    return env["website"].sudo().search([]).filtered(lambda site: site.user_id._is_public()) if "website.page" in env else ()

def website_company_contacts(sites):
    if not sites:
        return env["res.partner"].browse()
    contacts = {number for field in sites._fields.values()
                if field.store and field.type == "many2one" and field.comodel_name == "res.partner"
                for number in sites[field.name].ids}
    return sites.company_id.filtered(lambda c: c.name == c.partner_id.name).partner_id.with_context(active_test=False).filtered(
        lambda partner: partner.id not in contacts and not (partner.user_ids or getattr(partner, "employee_ids", ()))
        and partner.type != "private" and (partner.is_company or not partner.parent_id)
    )
"""

SCRUB_URLS: Final = r"""
url_credential = (
    r"[A-Za-z][A-Za-z0-9+.-]*://[^/@\s<>'\u0022\\]+:[^/@\s<>'\u0022\\]+@|"
    r"https?://[^/\s<>'\u0022\\]+/[^\s<>'\u0022\\]*webhooks?/[^\s<>'\u0022\\]+|"
    r"https?://hooks\.slack\.com/services/[^\s<>'\u0022\\]+|"
    r"(?:[?#&]|&amp;)(?:access_?token|refresh_?token|api_?key|client_?secret|password|token)=[A-Za-z0-9._~%+/-]+"
    r"|((?:https://(?:[A-Za-z0-9-]+\.)+googleusercontent\.com/docsz/[^\s<>'\u0022\\]*?(?:[?&]|&amp;)key=)"
    r"|(?:\\?\u0022access_token\\?\u0022\s*:\s*\\?\u0022))[A-Za-z0-9._~%+/-]+"
)
credential_shape = (
    r"(-----BEGIN [A-Z ]*PRIVATE KEY-----|eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk_live_[A-Za-z0-9]{12,}|"
    r"[Bb]earer [A-Za-z0-9_.~+/=-]{20,}|" + url_credential + ")"
)

def scrub_credential_urls(stored):
    redactions = {}
    for table, column, kind in stored:
        if kind in text_kinds:
            redactions.setdefault(table, []).append((SQL.identifier(column), SQL(kind if kind in ("json", "jsonb") else "text")))
    for table, fields_to_redact in redactions.items():
        assignments = SQL(", ").join(
            SQL("%s = regexp_replace(%s::text, %s, %s, 'gi')::%s", column, column, url_credential, r"\1", kind)
            for column, kind in fields_to_redact
        )
        matches = SQL(" OR ").join(SQL("%s::text ~* %s", column, url_credential) for column, _kind in fields_to_redact)
        env.cr.execute(SQL("UPDATE %s SET %s WHERE %s", SQL.identifier(table), assignments, matches))
"""

SCRUB_CREDENTIALS: Final = """\
import re
import secrets
from uuid import uuid4

parameters = env["ir.config_parameter"].sudo()
parameters.set_str("database.secret", secrets.token_urlsafe(48))
database_uuid = str(uuid4())
parameters.set_str("database.uuid", database_uuid)
credential = re.compile(pattern, re.I)
parameters.search([]).filtered(
    lambda row: row.key != "database.secret"
    and (credential_parameter(row.key, credential) or re.search(credential_shape, row.value or "", re.I))
).unlink()
stored = stored_columns()
if retired_columns:
    remove_retired_columns(retired_columns, stored)
    stored = stored_columns()
columns = {(table, name) for table, name, _kind in stored}
if ("website", "website_slide_google_app_key") in columns:
    env.cr.execute("UPDATE website SET website_slide_google_app_key = NULL WHERE website_slide_google_app_key IS NOT NULL")
if ("payment_provider", "is_published") in columns:
    env.cr.execute("UPDATE payment_provider SET is_published = FALSE WHERE is_published")
if "auth.oauth.provider" in env:
    env["auth.oauth.provider"].sudo().search([]).enabled = False
scrub_credential_urls(stored)
if "website.visitor" in env:
    env["website.visitor"].sudo().search([]).unlink()
"""

# Only credentials and transient delivery data are disposable on an existing testing copy.
CLEAR_TEST_ACCESS: Final = """\
env["res.users.apikeys"].sudo().search([("scope", "!=", TEST_KEY)])._remove()
if "auth.passkey.key" in env:
    env["auth.passkey.key"].sudo().search([]).unlink()
if "iap.account" in env:
    env["iap.account"].sudo().search([]).unlink()
if "mail.push.device" in env:
    env["mail.push.device"].sudo().search([]).unlink()
    parameters.search([("key", "in", ["mail.web_push_vapid_private_key", "mail.web_push_vapid_public_key"])]).unlink()
env.cr.flush()
for name in ("oauth_access_token", "authentik_session_key"):
    if ("res_users", name) in columns:
        column = SQL.identifier(name)
        env.cr.execute(SQL("UPDATE res_users SET %s = NULL WHERE %s IS NOT NULL", column, column))
if ("auth_totp_device", "key") in columns:
    env.cr.execute("DELETE FROM auth_totp_device")
if ("auth_totp_wizard", "secret") in columns:
    env.cr.execute("DELETE FROM auth_totp_wizard")
if ("website_visitor", "access_token") in columns:
    env.cr.execute("UPDATE website_visitor SET access_token = coalesce(partner_id::text, replace(gen_random_uuid()::text, '-', ''))")
portal = {env[name]._table for name in env if {"access_url", "access_token"} <= env[name]._fields.keys()}
for table in portal | {"ir_attachment", "calendar_event", "calendar_attendee", "rating_rating"}:
    if (table, "access_token") in columns:
        env.cr.execute(SQL("UPDATE %s SET access_token = NULL WHERE access_token IS NOT NULL", SQL.identifier(table)))
if ("bus_bus", "message") in columns:
    env.cr.execute("DELETE FROM bus_bus")
if ("mail_guest", "access_token") in columns:
    env.cr.execute("UPDATE mail_guest SET access_token = %s || ':' || replace(gen_random_uuid()::text, '-', '')", (database_uuid,))
env.cr.commit()
""".replace("TEST_KEY", repr(TEST_KEY))

APPLY_TEST_SETTINGS: Final = """\
parameters = env["ir.config_parameter"].sudo()
for key in settings["remove"]:
    parameters.set_str(key, values.get(key) or False)
approved = approved_test_jobs()
allowed = approved | env.ref("base.autovacuum_job")
env["ir.cron"].search([("id", "not in", allowed.ids)]).write({"active": False})
approved.write({"active": True})
provider, sign_in = test_sign_in()
if "auth.oauth.provider" in env:
    others = env["auth.oauth.provider"].search([])
    (others - provider if provider else others).write({
        "enabled": False, "auth_endpoint": disabled_sign_in, "validation_endpoint": disabled_sign_in, "data_endpoint": False,
    })
if provider:
    provider.write(sign_in | {"enabled": True})
database_uuid = parameters.get_str("database.uuid")
columns = {(table, name) for table, name, _kind in stored_columns()}
"""

VERIFY_TEST_SERVICE: Final = """\
import json
from contextlib import redirect_stderr, redirect_stdout
from os import devnull
from pathlib import Path

{registry}name, model, method, account, required_records = json.loads({proof!r})
check = getattr(env[model], method, None) if model in env else None
if not callable(check):
    raise SystemExit(f"Testing service {{name}} has no connection check. Install the product module that supplies it.")
for record in required_records:
    if not env.ref(record, raise_if_not_found=False):
        raise SystemExit(
            f"Testing service {{name}} is missing test record {{record}}. Restore that test record and refresh testing."
        )
with env.cr.savepoint():
    try:
        with Path(devnull).open("w") as hidden, redirect_stdout(hidden), redirect_stderr(hidden):
            result = check()
    except Exception as error:
        raise SystemExit(
            f"The check for testing service {{name}} failed ({{type(error).__name__}}). Check the test connection and key file."
        ) from None
    answer_model = result.get("res_model") if isinstance(result, dict) else None
    answer_id = result.get("res_id") if isinstance(result, dict) else None
    if not isinstance(answer_model, str) or answer_model not in env or type(answer_id) is not int or answer_id < 1:
        raise SystemExit(
            f"The check for testing service {{name}} returned no result record. Fix the product's {{model}}.{{method}} check."
        )
    record = env[answer_model].browse(answer_id).exists()
    for field in account:
        if field not in record._fields or record._fields[field].relational:
            raise SystemExit(
                f"Testing service {{name}} cannot compare account field {{field}}. Use a text, number, or yes-or-no result field."
            )
    matches = len(record) == 1 and all(record[field] == value for field, value in account.items())
env.cr.rollback()
if not matches:
    raise SystemExit(f"Testing service {{name}} answered for another or unknown account. Check its test settings and key file.")
"""


LEGACY_RECORDS: Final = """\
import hashlib
import json
import re
from pathlib import Path

from odoo.exceptions import AccessError, MissingError
from odoo.tools import SQL, file_path
from odoo.tools.mimetypes import guess_file_mimetype, guess_mimetype

def rows(model):
    return env[model].sudo().with_context(active_test=False, tracking_disable=True)

private_models = ("crm.lead", "auth.passkey.key")
mail_models = ("mail.mail", "mail.message")
clear_fields = set(rows("res.partner")._fields) & {
    "email", "phone", "mobile", "street", "street2", "city", "zip", "vat", "ref", "website", "function", "comment",
}
banks = rows("res.partner.bank")
bank_details = dict.fromkeys(
    ("bank_name", "street", "street2", "city", "zip", "state_id", "country_id", "bank_bic", "allow_out_payment"), False
) | {"holder_name": "Fixture holder"}
defaults = {
    "res.partner": dict.fromkeys(clear_fields, "") | {"name": "Contact {id}"},
    "res.users": {"login": "fixture-{id}@example.invalid"},
    "res.partner.bank": {"account_number": "fixture-{id}"},
}
rules = declared | {model: baseline | declared.get(model, {}) for model, baseline in defaults.items()}
attachments = rows("ir.attachment").with_context(skip_res_field_check=True)
store = Path(attachments._filestore())
def paired_file(name):
    if re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{40}", name or ""):
        path = store / name
        if not (path.parent.is_symlink() or path.is_symlink()) and path.is_file():
            return path

if store.is_symlink():
    raise SystemExit("The legacy filestore is a link, so the import left its files alone.")
"""

PUBLIC_PICTURES: Final = """\
def public_binary(site, attachment):
    model, number, field = attachment.res_model, attachment.res_id, attachment.res_field
    if model == "ir.module.module":
        return attachment.type == "url" and not field and bool(env[model].browse(number).exists())
    if model in ("website", "res.company") and field:
        return (number == site.id and field in ("logo", "favicon", "social_default_image") if model == "website"
                else number == site.company_id.id and field in site.company_id._fields
                and field in ("logo_web", "favicon", "appbar_image", "background_image"))
    if model in ("website.page", "ir.ui.view") and not field:
        page_field = "id" if model == "website.page" else "view_id"
        return attachment.public and bool(rows("website.page").with_context(website_id=site.id).search_count([
            (page_field, "=", number), ("website_published", "=", True), ("visibility", "in", [False, "public"]),
            ("group_ids", "=", False),
        ], limit=1))
    if model not in env or not (owner := env[model].with_context(website_id=site.id).browse(number).exists()):
        return False
    if model == "ir.ui.menu" and field == "web_icon_data":
        return bytes(owner._compute_web_icon_data(owner.web_icon) or b"") == bytes(attachment.raw)
    published = owner.product_tmpl_id if model == "product.image" else owner
    if (not published or "website_published" in published._fields and not published.sudo().website_published
        or "website_id" in published._fields and published.website_id and published.website_id != site):
        return False
    if not field:
        return owner.with_user(site.user_id).has_access("read") and attachment.with_user(site.user_id)._can_return_content("raw")
    image_field = owner._fields.get(field)
    if not image_field or image_field.type != "binary" or not owner.with_user(site.user_id).has_field_access(image_field, "read"):
        return False
    try:
        return bool(owner.env["ir.binary"].with_user(site.user_id)._find_record(res_model=model, res_id=number, field=field))
    except (AccessError, MissingError):
        return False

private_owner = re.compile(r"^(mail|res[.]partner|res[.]users|crm|documents?|sign)([.]|$)").match

def product_pictures(sites):
    allowed = set()
    for model, rule in photo_rules.items():
        photos = rows(model).with_context(active_test=True)
        field, relation = photos._fields[rule["field"]], photos._fields[rule["parent"]]
        if field.type != "binary" or not field.attachment or relation.type != "many2one":
            raise SystemExit("A public photo rule needs a stored picture and a listing relation.")
        parent = rows(relation.comodel_name).with_context(active_test=True)
        if private_owner(parent._name) or not parent._display_enabled():
            continue
        for site in sites:
            visible = parent.search(parent._visitor_domain(site))
            selected = photos.search([(rule["parent"], "in", visible.ids), ("active", "=", True), ("mimetype", "!=", False)])
            allowed.update((model, photo.id, rule["field"]) for photo in selected)
    return allowed

def static_picture(attachment):
    url = attachment.url or ""
    if (attachment.store_fname or attachment.db_datas or ".." in url
        or not re.fullmatch(r"/[A-Za-z0-9_]+/static/[A-Za-z0-9_./-]+", url)):
        return False
    try:
        return guess_file_mimetype(file_path(url[1:])).startswith("image/")
    except OSError:
        return False

def picture_digest(picture):
    if picture.store_fname:
        if not (path := paired_file(picture.store_fname)) or not guess_file_mimetype(path).startswith("image/"):
            return None
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    data = bytes(picture.raw) if picture.raw else b""
    return hashlib.sha256(data).hexdigest() if guess_mimetype(data).startswith("image/") else None

def theme_files(site, private, observed):
    def keep(item):
        if (item.id not in private and not item.res_id and not item.res_field and item.type == "binary"
            and (not item.website_id or item.website_id == site) and item.res_model in (False, "ir.attachment")):
            observed[str(item.id)] = hashlib.sha256(bytes(item.raw)).hexdigest()
            return True
    assets = env["ir.asset"].search([("website_id", "=", site.id), ("directive", "=", "replace")])
    paths = [a.path for a in assets if a.path.startswith("/_custom/") and a.target and a.path.endswith(a.target)]
    for style in site.env["website.assets"]._get_custom_attachment(paths, "in"):
        if not style.res_model and style.name == style.url.rsplit("/", 1)[-1] and style.mimetype.startswith("text/"):
            keep(style)
    ids = {int(m[1]) for url in site._get_font_urls() if (m := re.match(r"/web/content/([0-9]+)/", url))}
    for family in attachments.browse(ids).exists():
        if not (family.public and family.mimetype == "text/css" and keep(family)):
            continue
        for ref in re.findall(r"/web/content/([a-zA-Z0-9_.]+)/", family.raw.decode()):
            face = attachments.browse(int(ref)).exists() if ref.isdigit() else env.ref(ref, raise_if_not_found=False)
            if (face and face._name == "ir.attachment" and face.public and face.mimetype.startswith("font/")
                and bytes(face.raw)[:4] in (b"wOF2", b"wOFF", b"OTTO", bytes([0, 1, 0, 0]))
                and (face.original_id == family or (face.url or "").startswith(f"/web/font/{face.id}/"))):
                keep(face)

def private_document_links():
    for model in ("documents.document", "sign.document", "sign.template", "sign.request", "sign.completed.document"):
        if model not in env:
            continue
        records = rows(model).with_context(skip_res_field_check=True)
        for field in records._fields.values():
            if field.store and field.type in ("many2one", "many2many") and field.comodel_name == "ir.attachment":
                yield records, field.name

def public_pictures(private_files, private_checksums):
    public = env.ref("base.public_user")
    custom = product_pictures(sites)
    message_field = rows("mail.message")._fields["attachment_ids"]
    env.cr.execute(SQL("SELECT DISTINCT %s FROM %s", SQL.identifier(message_field.column2), SQL.identifier(message_field.relation)))
    private_files.update(number for (number,) in env.cr.fetchall())
    env.cr.execute("SELECT res_model, res_id, res_field FROM ir_attachment WHERE res_field <> '' GROUP BY 1,2,3 HAVING count(*) > 1")
    ambiguous = set(env.cr.fetchall())
    observed = {}
    for site in sites:
        theme_files(site.with_context(website_id=site.id), private_files, observed)
    for attachment in attachments.search(["|", ("type", "=", "url"), ("mimetype", "=like", "image/%")]):
        model = attachment.res_model or ""
        key = model, attachment.res_id, attachment.res_field
        if (attachment.id in private_files or attachment.checksum in private_checksums
            or private_owner(model) or key in ambiguous):
            continue
        direct = not attachment.res_id and model in ("", "ir.ui.view", "website")
        if key not in custom and not (
            direct and attachment.with_user(public)._can_return_content("raw") or any(
                (not attachment.website_id or attachment.website_id == site) and public_binary(site, attachment)
                for site in sites
            )
        ):
            continue
        if attachment.type == "url" and static_picture(attachment):
            observed[str(attachment.id)] = None
        elif attachment.type == "binary" and (digest := picture_digest(attachment)):
            observed[str(attachment.id)] = None if model == "ir.ui.menu" and attachment.res_field == "web_icon_data" else digest
    return observed

sites = public_websites()
if sites and not image_detail:
    raise SystemExit("Set a testing image detail path before importing a website.")
manifest = store.parent / ".launchplane-public-pictures"
original = {} if initial_picture_scrub else json.loads(manifest.read_text())
linked = attachments.browse()
for records, field in private_document_links():
    linked |= records.search([(field, "!=", False)]).mapped(field)
private_checksums = set(original.get("private_checksums", ())) | set(filter(None, linked.mapped("checksum")))
observed = public_pictures(set(linked.ids), private_checksums)
names = {str(partner.id): hashlib.sha256(partner.name.encode()).hexdigest() for partner in website_company_contacts(sites)}
if initial_picture_scrub:
    manifest.write_text(json.dumps({"pictures": observed, "names": names, "private_checksums": sorted(private_checksums)}))
else:
    observed = {key: value for key, value in observed.items() if value is None or original["pictures"].get(key) == value}
    names = {number: digest for number, digest in names.items() if number in original["names"]}
    if any(digest != original["names"][number] for number, digest in names.items()):
        raise SystemExit("A preserved website company name changed during the import.")
keep_names = [int(number) for number in names]
retained = attachments.browse([int(number) for number in observed])
kept_files = {store / filename for filename in retained.mapped("store_fname") if filename}
"""


SCRUB_LEGACY_RECORDS: Final = """\
if not initial_picture_scrub and not private_checksums.issubset(original.get("private_checksums", ())):
    original["private_checksums"] = sorted(private_checksums)
    manifest.write_text(json.dumps(original))
banks.search([]).write(bank_details)
anonymize(rules, keep_names)
for model in private_models:
    if model in env:
        rows(model).search([]).unlink()
env.cr.flush()
for model in mail_models:
    rows(model).search([]).unlink()
(attachments.search([]) - retained).unlink()
for path in store.rglob("*"):
    if path not in kept_files and (path.is_symlink() or not path.is_dir()):
        path.unlink()
for menu in rows("ir.ui.menu").search([("web_icon", "like", ","), ("web_icon_data", "=", False)]) if sites else ():
    icon = menu._compute_web_icon_data(menu.web_icon)
    if attachments._compute_checksum(icon) not in private_checksums:
        menu.web_icon_data = icon
"""

CHECK_LEGACY_RECORDS: Final = """\
if any(rows(model).search_count([], limit=1) for model in private_models + mail_models if model in env):
    raise SystemExit("The legacy testing copy still contains private records.")
for records, name, pattern in anonymization(rules, keep_names):
    if any((row[name] or "") != pattern.replace("{id}", str(row.id)) for row in records):
        raise SystemExit("The legacy testing copy still contains contact or account details.")
if any((account[field] or False) != value for account in banks.search([]) for field, value in bank_details.items()):
    raise SystemExit("The legacy testing copy still contains bank details or allows outgoing payments.")
remaining = attachments.search([])
remaining_ids = remaining.ids
if any(records.search_count([(field, "in", remaining_ids)], limit=1) for records, field in private_document_links()) or (
    attachments.search_count([
        ("mimetype", "=like", "image/%"), ("checksum", "in", original.get("private_checksums", ())),
    ], limit=1)
):
    raise SystemExit("The legacy testing copy still contains a private attachment linked to a document or signature.")
if remaining - retained or any(
    path.is_symlink() or (path not in kept_files and not path.is_dir()) for path in store.rglob("*")
):
    raise SystemExit("The legacy testing copy still contains private attachment rows or files.")
manifest.unlink()
"""


CHECK_WEBSITE_IMAGES: Final = r"""import re
import sys
from urllib.parse import urljoin, urlsplit

import requests
from lxml import html
sys.excepthook = lambda *_: print("The signed-out picture check could not finish.", file=sys.stderr)
port, host, detail = sys.argv[1:]
origin = f"http://127.0.0.1:{port}"
session = requests.Session()
session.trust_env = False
def local(path, page):
    parsed = urlsplit(urljoin("https://" + host + page, path))
    if not path.startswith("#") and parsed.scheme in ("http", "https") and parsed.netloc == host:
        return parsed._replace(scheme="", netloc="", fragment="").geturl()

def get(path, *, stream=False):
    for _ in range(5):
        response = session.get(origin + path, headers={"Host": host}, timeout=8, allow_redirects=False, stream=stream)
        if response.status_code == 200:
            return response
        response.close()
        if not response.is_redirect or not (path := local(response.headers["Location"], path)):
            break
    raise SystemExit("A testing page or requested local picture did not answer.")

def check(page, document):
    if document.xpath("//img[@src='' and not(@data-src or @srcset or @data-srcset)]"):
        raise SystemExit("A testing page rendered an empty picture.")
    images = document.xpath("//img/@src | //img/@data-src | //*[@data-bg-src]/@data-bg-src")
    for srcset in document.xpath("//img/@srcset | //source/@srcset | //img/@data-srcset"):
        if not srcset.lstrip().startswith("data:"):
            images.extend(part.split()[0] for part in srcset.split(",") if part.strip())
    images.extend(link for _, attribute, link, _ in document.iterlinks() if attribute == "style")
    for path in {path for src in images if src and (path := local(src, page))}:
        with get(path, stream=True) as response:
            filename = response.headers.get("Content-Disposition", urlsplit(response.url).path).lower()
            if (not response.headers.get("Content-Type", "").startswith("image/")
                or re.search(r"[/'=\x22]placeholder[.]png(?:[\x22']|$)", filename)
                or not next(response.iter_content(512), b"")):
                raise SystemExit("A testing page requested a missing local picture.")

home = html.fromstring(get("/").content)
if detail.endswith("/"):
    index = html.fromstring(get(detail.rstrip("/")).content)
    detail = next((path for href in index.xpath("//a/@href") if (path := local(href, detail[:-1]))
                   and path.startswith(detail) and len(urlsplit(path).path) > len(detail)), "")
if not detail:
    raise SystemExit("The testing index page has no matching detail link.")
check("/", home)
check(detail, html.fromstring(get(detail).content))
"""


class DestinationCheck(BaseModel, extra="forbid", frozen=True):
    model: ModelName
    method: str = Field(pattern=r"^action_(?:verify|check|test)_[a-z][a-z0-9_]*$")
    endpoint: TestEndpoint | None = None


# Nothing reads `attachment`. A stored description that names it keeps its settings revision.
class FirstStart(BaseModel, extra="forbid", frozen=True):
    attachment: Base64Bytes | None = Field(default=None, exclude_if=lambda content: content is None)


class ProductionJobs(BaseModel, extra="forbid", frozen=True):
    settings: PrivateVariables = {}


# What a product of the kind declares for itself. Its builds are runs of `workflow` in `repository`, published to `image`.
class Odoo(BaseModel, Publisher, extra="forbid", frozen=True):
    addons_path: list[str] = Field(min_length=1)
    modules: list[str] = Field(min_length=1)
    # Nothing reads these two. A stored description that names them keeps its settings revision.
    attachment: str | None = Field(default=None, exclude_if=lambda name: name is None)
    sha256: str | None = Field(default=None, exclude_if=lambda digest: digest is None)
    website_path: str | None = Field(default=None, pattern=r"^/(?:[^/\\\s?#][^\\\s?#]*)?$", exclude_if=lambda path: path is None)
    production_secrets: tuple[SecretName, ...] = Field(default=(), exclude_if=lambda names: not names)
    production_destinations: dict[SecretName, DestinationCheck | None] = Field(
        default_factory=dict, exclude_if=lambda destinations: not destinations
    )
    earlier_update: list[str] = Field(default_factory=list, validation_alias="update", exclude=True)
    first_start: FirstStart | None = None
    testing: TestingPolicy = TestingPolicy()
    production_jobs: ProductionJobs | None = Field(default=None, exclude_if=lambda jobs: jobs is None)

    @property
    def production_key_names(self) -> frozenset[str]:
        jobs = self.production_jobs
        return frozenset(self.production_secrets) | (frozenset[str](jobs.settings.values()) if jobs else frozenset[str]())

    @model_validator(mode="after")
    def check_destinations(self) -> Self:
        if self.production_destinations.keys() - self.production_key_names:
            raise ValueError("Every production destination must name a declared private field.")
        return self

    def initialize(self, pair: str) -> tuple[str, ...]:
        if self.first_start is None:
            return ()
        install = shlex.join((SERVER, "--init", ",".join(self.modules), "--stop-after-init", "--no-http"))
        script = f"""\
set -eu
entry=$(find {FILES_PATH} -mindepth 1 -printf x -quit)
if [ -n "$entry" ]; then echo 'The files volume contains an entry. First start left it alone.'; exit 1; fi
echo '{FOUND_EMPTY}'
{install}
exec {self.shell} <<'ODOO'
import secrets
env.ref("base.user_admin").password = secrets.token_urlsafe(48)
env["ir.config_parameter"].set_str("launchplane.first_start", {pair!r})
env.cr.commit()
ODOO
"""
        return "timeout", str(UPDATE_DEADLINE_SECONDS), "sh", "-c", script

    @property
    def run(self) -> Run:
        environment = SETTINGS | {"ODOO_ADDONS_PATH": self.addon_paths}
        return Run(("sh", "-c", START, SERVER), environment, USER, FILES_PATH)

    @property
    def addon_paths(self) -> str:
        return ",".join(self.addons_path)

    @property
    def shell(self) -> str:
        return shlex.join((SERVER, "shell", f"--addons-path={self.addon_paths}", "--no-http", "--log-level=error"))

    # Run by the build before its server is started: with a login, the files and no way out, and no scheduled job is run.
    @staticmethod
    def update_command(modules: tuple[str, ...]) -> tuple[str, ...]:
        return "timeout", str(UPDATE_DEADLINE_SECONDS), SERVER, "--update", ",".join(modules), "--stop-after-init", "--no-http"

    @property
    def check(self) -> tuple[str, ...]:
        return self.check_data(self.modules, schema=True)

    def check_data(self, modules: list[str], *, schema: bool = False, stable: bool = False) -> tuple[str, ...]:
        script = (CURRENT_SCHEMA if schema else "") + CHECK.format(want=json.dumps({"modules": modules}))
        logging = " --logfile=/dev/null" if stable else ""
        return "sh", "-c", f"exec {self.shell}{logging} <<'CHECK'\n{script}CHECK\n"

    def without_anonymization(self) -> Self:
        return self.model_copy(update={"testing": self.testing.model_copy(update={"anonymize": {}})})

    # What a product declares is about the columns of its newest build, which an earlier build may not have or may still use.
    def without_declarations(self) -> Self:
        return self.model_copy(update={"testing": self.testing.model_copy(update={"anonymize": {}, "retired_columns": {}})})

    @property
    def scrub(self) -> tuple[str, ...]:
        neutralize = shlex.join((SERVER, "neutralize", f"--addons-path={self.addon_paths}", "-d", DATABASE_NAME))
        return (
            "sh",
            "-ec",
            f"{neutralize}\nexec {self.shell} <<'ODOO'\n{MARK_OWN_WORDS}{CHECK_REGISTRY}pattern = {CREDENTIAL!r}\n"
            f"rules = {self.testing.anonymize!r}\nretired_columns = {self.testing.retired_columns!r}\n"
            f"{ANONYMIZATION}{MODEL_CREDENTIALS}{SCRUB_URLS}{SCRUB_CREDENTIALS}{CLEAR_TEST_ACCESS}anonymize(rules)\nenv.cr.commit()\nODOO\n",
        )

    def legacy_records(self, *, check: bool = False, check_pair: bool = False) -> tuple[str, ...]:
        rules = f"declared = {self.testing.anonymize!r}\n"
        photos = {model: rule.model_dump() for model, rule in self.testing.public_photos.items()}
        assets = f"photo_rules = {photos!r}\nimage_detail = {self.testing.image_detail!r}\ninitial_picture_scrub = {check_pair!r}\n"
        script = rules + ANONYMIZATION + LEGACY_RECORDS
        if check_pair:
            script += """\
if any(not paired_file(item.store_fname) for item in attachments.search([("store_fname", "!=", False)])):
    raise SystemExit("A captured attachment is missing from the paired filestore.")
"""
        script += assets + PUBLIC_PICTURES + (CHECK_LEGACY_RECORDS if check else SCRUB_LEGACY_RECORDS)
        commit = "" if check else "env.cr.commit()\n"
        return "sh", "-ec", f"exec {self.shell} <<'ODOO'\n{script}{commit}ODOO\n"

    def apply_testing(self, decisions: dict[str, object], lane: str = "testing") -> tuple[str, ...]:
        return self.shell_for_testing(decisions, lane, MODEL_CREDENTIALS + APPLY_TEST_SETTINGS + CLEAR_TEST_ACCESS)

    def verify_test_service(self, name: str, service: TestService) -> tuple[str, ...]:
        proof = json.dumps((name, service.check_model, service.check_method, service.account, service.required_records))
        script = VERIFY_TEST_SERVICE.format(registry=CHECK_REGISTRY, proof=proof)
        return "sh", "-c", f"exec {self.shell} --logfile=/dev/null <<'ODOO'\n{script}ODOO\n"

    def verify_production_destination(self, check: DestinationCheck) -> tuple[str, ...]:
        script = f"""\
env.cr.rollback()
env.cr.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
env.cr.execute("SET TRANSACTION READ ONLY")
model = {check.model!r}
verify = getattr(env[model], {check.method!r}, None) if model in env else None
if not callable(verify) or verify() is not True:
    raise SystemExit(1)
env.cr.rollback()
"""
        return "sh", "-c", f"exec {self.shell} --logfile=/dev/null >/dev/null 2>&1 <<'ODOO'\n{script}ODOO\n"

    def service_proofs(self, settings: dict[str, object]) -> tuple[tuple[tuple[str, ...], tuple[TestEndpoint, ...]], ...]:
        return tuple(
            (self.verify_test_service(name, service), (service.destination,))
            for name, service in self.testing.enabled_services(settings).items()
        )

    def prepare_testing(
        self, target: LaneBuild, container: str, use: DataSetUse, generation: str, settings: dict[str, object], *, restored: bool
    ) -> tuple[Update, ...]:
        references = self.testing.private_references(settings)
        scrub_check = self.check_testing_data(settings, target.lane, restored=restored)
        steps = (
            Update(target, f"{container}-settings", use, self.apply_testing(settings, target.lane), generation, references),
            Update(target, f"{container}-scrub-check", use, scrub_check, generation, references, secret_scan=True),
        )
        if target.lane != "testing":
            return steps
        return steps + tuple(
            Update(
                target,
                f"{container}-service-{number}",
                use,
                command,
                generation,
                testing_endpoints=endpoints,
            )
            for number, (command, endpoints) in enumerate(self.service_proofs(settings))
        )

    def check_testing_data(self, decisions: dict[str, object], lane: str = "testing", *, restored: bool = False) -> tuple[str, ...]:
        clock = "from time import monotonic\nscan_deadline = monotonic() + 840\n"
        files = TESTING_FILES_CHECK if restored else ""
        checks = TESTING_CHECK.replace("{restored}", repr(restored))
        return self.shell_for_testing(decisions, lane, clock + files + MODEL_CREDENTIALS + checks + DATABASE_SCAN)

    def shell_for_testing(self, decisions: dict[str, object], lane: str, script: str) -> tuple[str, ...]:
        rules = setting_rules(self.testing, decisions, lane)
        return (
            "sh",
            "-c",
            f"exec {self.shell} <<'ODOO'\nimport json, os\n{MARK_OWN_WORDS}{CHECK_REGISTRY}{rules}\n"
            'values = settings["parameters"] | {key: os.environ[var] for key, var in settings["credentials"].items()}\n'
            f"{ANONYMIZATION}{APPROVED_TEST_JOBS}{APPROVED_SIGN_IN}{script}ODOO\n",
        )
