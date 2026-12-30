import json
from typing import Final, Protocol

from launchplane.data_set import Ask, psql_command
from launchplane.docker_answers import CommandResult, ContainerHostRefused
from launchplane.steps import Update, UpdateRefused

# Every column by name, with the query that reads it if it can hold text. Numbers, dates and yes-or-no values cannot.
# A partitioned table is read through its partitions.
READ_COLUMNS: Final = Ask(
    r"""SELECT json_build_array(
    concat_ws('.', nullif(n.nspname, 'public'), c.relname, a.attname),
    CASE WHEN c.relkind <> 'p' AND c.relispopulated AND t.typcategory NOT IN ('B', 'D', 'N', 'T') THEN
    format('COPY (SELECT %s FROM %I.%I) TO STDOUT '
           '(FORMAT CSV, DELIMITER E''\x01'', QUOTE E''\x02'', ESCAPE E''\x03'')',
           format(CASE WHEN a.atttypid = 'bytea'::regtype THEN 'encode(%I, ''escape'')' ELSE '%I::text' END, a.attname),
           n.nspname, c.relname) END)
FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_type t ON t.oid = a.atttypid
WHERE c.relkind IN ('r', 'm', 'p') AND a.attnum > 0 AND NOT a.attisdropped
  AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
ORDER BY 1::text;"""
)
HIDDEN: Final = "What it printed isn't shown, because it could hold private details."

type Column = tuple[str, str | None]


class CopyHost(Protocol):
    def run_in(self, container: str, command: list[str], /) -> CommandResult: ...
    def columns_with_keys(self, database: str, columns: list[tuple[str, str]], /) -> list[str]: ...


def read_columns(host: CopyHost, database: str) -> list[Column]:
    read = host.run_in(database, psql_command(READ_COLUMNS))
    if not read.succeeded:
        unread = "The columns of the private copy could not be read, so it was not checked."
        raise ContainerHostRefused(unread)
    return [(name, query) for name, query in map(json.loads, read.output.splitlines())]


def refuse_what_was_left(host: CopyHost, action: Update, ran: CommandResult) -> UpdateRefused | None:
    if action.website_copy == "clean":
        why = f"The website's cleaning step ended with code {ran.exit_code}. {HIDDEN}"
        return None if ran.succeeded else UpdateRefused(action.container, why)
    database = action.on_data.database_container
    columns = read_columns(host, database)
    printed = {line.strip() for line in ran.output.splitlines()}
    left, what = sorted(printed & {name for name, _ in columns}), "Private details are"
    if not left and not ran.succeeded:
        why = f"The website's check of its cleaned copy ended with code {ran.exit_code} and named no column. {HIDDEN}"
        return UpdateRefused(action.container, why)
    if not left:
        left = host.columns_with_keys(database, [(name, query) for name, query in columns if query is not None])
        what = "Something that looks like a key or token is"
    return UpdateRefused(action.container, f"{what} still in {', '.join(left)}. The copy stays closed.") if left else None
