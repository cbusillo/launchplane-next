import json
from typing import Final, Protocol

from launchplane.data_set import Ask, psql_command
from launchplane.docker_answers import CommandResult, ContainerHostRefused
from launchplane.steps import Update, UpdateRefused

# Every column that could hold text, by name, with the query that reads it. Numbers, dates and yes-or-no values cannot.
READ_COLUMNS: Final = Ask(
    r"""SELECT json_build_array(
    concat_ws('.', nullif(n.nspname, 'public'), c.relname, a.attname),
    format('COPY (SELECT %s FROM %I.%I WHERE %I IS NOT NULL) TO STDOUT '
           '(FORMAT CSV, DELIMITER E''\x01'', QUOTE E''\x02'', ESCAPE E''\x03'')',
           format(CASE WHEN a.atttypid = 'bytea'::regtype THEN 'encode(%I, ''escape'')' ELSE '%I::text' END, a.attname),
           n.nspname, c.relname, a.attname))
FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_type t ON t.oid = a.atttypid
WHERE c.relkind IN ('r', 'm') AND c.relispopulated AND a.attnum > 0 AND NOT a.attisdropped
  AND t.typcategory NOT IN ('B', 'D', 'N', 'T') AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
ORDER BY 1::text;"""
)
HIDDEN: Final = "What it printed isn't shown, because it could hold private details."


class CopyHost(Protocol):
    def run_in(self, container: str, command: list[str], /) -> CommandResult: ...
    def columns_with_keys(self, database: str, columns: dict[str, str], /) -> list[str]: ...


def read_columns(host: CopyHost, database: str) -> dict[str, str]:
    read = host.run_in(database, psql_command(READ_COLUMNS))
    if not read.succeeded:
        raise ContainerHostRefused("The columns of the private copy could not be read, so it was not checked.")
    return dict(json.loads(line) for line in read.output.splitlines())


def refuse_what_was_left(host: CopyHost, action: Update, ran: CommandResult) -> UpdateRefused | None:
    if action.website_copy == "clean":
        why = f"The website's cleaning step ended with code {ran.exit_code}. {HIDDEN}"
        return None if ran.succeeded else UpdateRefused(action.container, why)
    database = action.use.database_container
    columns = read_columns(host, database)
    if ran.succeeded:
        left = host.columns_with_keys(database, columns)
        what = "Something that looks like a key or token is"
    else:
        left = sorted(set(ran.output.split()) & columns.keys())
        what = "Private details are"
        if not left:
            why = f"The website's check of its cleaned copy ended with code {ran.exit_code} and named no column. {HIDDEN}"
            return UpdateRefused(action.container, why)
    return UpdateRefused(action.container, f"{what} still in {', '.join(left)}. The copy stays closed.") if left else None
