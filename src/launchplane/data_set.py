import base64
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

# scramp ships no type information, so its import and its one call each carry a narrow silence.
from scramp import ScramMechanism  # pyright: ignore[reportMissingTypeStubs]

DATABASE_ADDRESS: Final = "database"
DATABASE_PORT: Final = 5432
DATABASE_NAME: Final = "app"
DATA_PATH: Final = "/var/lib/postgresql"
# The image runs what is in this folder once, where it finds no data yet.
SET_UP_PATH: Final = PurePosixPath("/docker-entrypoint-initdb.d/launchplane.sh")
THROWAWAY_PASSWORD_VARIABLE: Final = "POSTGRES_PASSWORD"  # noqa: S105 the name of the variable, not a password
LOGIN_VARIABLE: Final = "PGUSER"
CLIENT_PASSWORD_VARIABLE: Final = "PGPASSWORD"  # noqa: S105 the name of the variable, not a password
PSQL: Final = "psql --no-psqlrc --quiet --tuples-only --no-align --set=ON_ERROR_STOP=1 --username=postgres"
# While the image sets a new server up it listens on no address. Asking over the network instead would write a refused
# connection into the server's log each time.
READY_COMMAND: Final = ["sh", "-c", f'test "$({PSQL} --dbname=postgres --command="SHOW listen_addresses")" = "*"']

type AccessRule = tuple[str, str, str, str | None, str]
type RuleRead = tuple[str, list[str], list[str], str | None, str, str | None]

ACCESS_RULES: Final[tuple[AccessRule, ...]] = (
    ("local", "all", "postgres", None, "trust"),
    ("host", "all", "postgres", "all", "reject"),
    ("host", "app", "+app", "all", "scram-sha-256"),
    ("host", "all", "all", "all", "reject"),
)


def as_read(rule: AccessRule) -> RuleRead:
    kind, database, user, address, method = rule
    return kind, [database], [user], address, method, None


RULES_AS_READ: Final = [as_read(rule) for rule in ACCESS_RULES]
RULES_FILE: Final = "\n".join(" ".join(part for part in rule if part is not None) for rule in ACCESS_RULES)


def set_up_app(create_database: str) -> str:
    return f"""\
{PSQL} --dbname=postgres <<'SQL'
CREATE ROLE app NOLOGIN;
{create_database}
ALTER ROLE postgres PASSWORD NULL;
SQL
cat > "$PGDATA/pg_hba.conf" <<'RULES'
{RULES_FILE}
RULES
"""


SET_UP_SCRIPT: Final = set_up_app("CREATE DATABASE app OWNER app;")
SET_UP_COMPLETE: Final = ".launchplane-set-up"
FIRST_SET_UP_SCRIPT: Final = f'{SET_UP_SCRIPT}touch "$PGDATA/{SET_UP_COMPLETE}"\nsync -f "$PGDATA"\n'


@dataclass(frozen=True)
class Ask:
    statements: str
    database: str = DATABASE_NAME
    in_one_transaction: bool = False


FIRST_START_COMMITTED: Final = Ask(
    r"""\set settled true
\if :settle
SELECT bool_and(pg_terminate_backend(pid, 5000)) IS NOT FALSE AS settled FROM pg_stat_activity WHERE usename = :'login' \gset
\endif
\if :settled
SELECT EXISTS (SELECT FROM pg_database WHERE datname = :'app') AS available \gset
\if :available
\connect :app
SELECT to_regclass('public.ir_config_parameter') IS NOT NULL AS installed \gset
\if :installed
SELECT EXISTS (SELECT FROM public.ir_config_parameter WHERE key = 'launchplane.first_start' AND value = :'pair');
\else
SELECT false;
\endif
\else
SELECT CASE WHEN EXISTS (SELECT FROM pg_roles WHERE rolname = :'login' AND rolcanlogin)
            THEN 'app is missing and the initializer login still exists' ELSE 'missing' END;
\endif
\endif""",
    database="postgres",
)

READ_RULES: Final = Ask(
    "SELECT coalesce(json_agg(json_build_array(type, database, user_name, address, auth_method, error) ORDER BY line_number), '[]') "
    "FROM pg_hba_file_rules;",
    database="postgres",
)
READ_LOGINS: Final = Ask(
    "SELECT coalesce(json_agg(rolname ORDER BY rolname), '[]') FROM pg_roles JOIN pg_auth_members ON member = pg_roles.oid "
    "WHERE roleid = 'app'::regrole AND NOT rolsuper;"
)
READ_INSTALLED_ADDONS: Final = Ask(
    "BEGIN READ ONLY; SET LOCAL statement_timeout = '2s'; "
    "SELECT coalesce(json_agg(name ORDER BY name), '[]') FROM ir_module_module "
    "WHERE state IN ('installed', 'to upgrade', 'to remove'); ROLLBACK;"
)
MAKE_LOGIN: Final = Ask(
    """CREATE ROLE :"login" LOGIN IN ROLE app PASSWORD :'verifier';
ALTER ROLE :"login" SET role = 'app';""",
    in_one_transaction=True,
)
# Each statement stands by itself. A login is closed before its sessions are ended, or the instance connects again in
# between, and dropping a login ends no session. A login that owns anything cannot be dropped.
REMOVE_LOGIN: Final = Ask(
    """ALTER ROLE :"login" NOLOGIN;
SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE usename = :'login';
REASSIGN OWNED BY :"login" TO app;
DROP OWNED BY :"login";
DROP ROLE :"login";"""
)


# psql fills in a variable only in statements it reads from its standard input.
def psql_command(ask: Ask, **variables: str) -> list[str]:
    transaction = " --single-transaction" if ask.in_one_transaction else ""
    script = f"exec {PSQL} --dbname={ask.database}{transaction} \"$@\" <<'SQL'\n{ask.statements}\nSQL\n"
    return ["sh", "-c", script, "psql", *(f"--set={name}={value}" for name, value in variables.items())]


def variable_value(environment: list[str], variable: str) -> str | None:
    prefix = f"{variable}="
    return next((entry.removeprefix(prefix) for entry in environment if entry.startswith(prefix)), None)


def server_environment(throwaway_password: str) -> dict[str, str]:
    # The image refuses to start without a password unless it lets everyone in, so it gets one the set-up then removes.
    return {THROWAWAY_PASSWORD_VARIABLE: throwaway_password, "POSTGRES_HOST_AUTH_METHOD": "reject"}


# PostgreSQL cuts a name at 63 bytes, which would cut the random end off a long container name.
def login_of(instance: str) -> str:
    return f"i_{instance.rsplit('-', 1)[-1]}"


def client_environment(login: str, password: str) -> dict[str, str]:
    return {
        "PGHOST": DATABASE_ADDRESS,
        "PGPORT": str(DATABASE_PORT),
        "PGDATABASE": DATABASE_NAME,
        LOGIN_VARIABLE: login,
        CLIENT_PASSWORD_VARIABLE: password,
    }


def verifier_of(password: str) -> str:
    made: tuple[bytes, bytes, bytes, int] = ScramMechanism("SCRAM-SHA-256").make_auth_info(password)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    salt, stored_key, server_key = (base64.b64encode(part).decode() for part in made[:3])
    return f"SCRAM-SHA-256${made[3]}:{salt}${stored_key}:{server_key}"
