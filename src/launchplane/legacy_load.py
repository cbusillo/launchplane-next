from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from http import HTTPStatus
from importlib.resources import files
from pathlib import PurePosixPath
from typing import Final
from uuid import uuid4

from docker.errors import APIError, NotFound
from docker.models.containers import Container
from docker.types import Mount

from launchplane.container_host import ContainerHost
from launchplane.data_set import DATA_PATH, DATABASE_NAME, PSQL, SET_UP_COMPLETE, set_up_app
from launchplane.docker_answers import (
    LONGEST_PATIENCE,
    NO_REPLY,
    ContainerHostError,
    ContainerHostRefused,
    asked_until_answered,
    attempting,
)
from launchplane.storage import OVERLAY_IMAGE, STORAGE_PATHS

LEGACY_LOAD: Final = "launchplane.legacy-pair-load"
SECONDS_UNTIL_MADE: Final = 60
NO_ROOM: Final = 24

ATTACHMENT_SQL: Final = """
SELECT coalesce(json_agg(json_build_array(store_fname, checksum)), '[]')
FROM (SELECT DISTINCT store_fname, checksum FROM ir_attachment WHERE store_fname <> '') AS files;
"""
SEQUENCES: Final = """
SELECT schemaname, sequencename, data_type, start_value, min_value, max_value, increment_by, cycle, cache_size, last_value
FROM pg_sequences ORDER BY 1, 2;
"""
CREATE_MATCHING_DATABASE: Final = """
SELECT format(
  'CREATE DATABASE app OWNER app TEMPLATE template0 ENCODING %L LC_COLLATE %L LC_CTYPE %L;',
  pg_encoding_to_char(encoding), datcollate, datctype
)
FROM pg_database d WHERE datname=current_database() AND coalesce(to_jsonb(d)->>'datlocprovider', 'c')='c';
"""
SET_UP_MATCHING_DATABASE: Final = set_up_app(r"\i /work/create-app.sql")
DATABASE_SETTINGS: Final = """
SELECT jsonb_build_array(encoding, datcollate, datctype, coalesce(to_jsonb(d)->'datlocprovider', '"c"'),
  coalesce(to_jsonb(d)->'datlocale', to_jsonb(d)->'daticulocale'), to_jsonb(d)->'daticurules',
  (SELECT jsonb_agg(setconfig ORDER BY setconfig) FROM pg_db_role_setting WHERE setdatabase=d.oid))
FROM pg_database d WHERE datname=current_database();
"""
APP_OWNS_RELATIONS: Final = """
SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname='public' AND c.relkind IN ('r','p','S','v','m','f') AND c.relowner <> 'app'::regrole
  AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid='pg_class'::regclass AND d.objid=c.oid AND d.deptype='e');
"""
DUMP_SOURCE: Final = f"""
umask 077
mkdir /tmp/old-socket
chmod 700 /tmp/old-socket
test "$(pg_controldata /work/source | awk -F ': +' '$1=="Database cluster state" {{print $2}}')" = 'shut down'
printf '%s\\n' 'local all all trust' > /tmp/old-hba
trap 'pg_ctl -D /work/source -m fast -w stop >/dev/null 2>&1 || true' EXIT
source_options="-c listen_addresses= -c unix_socket_directories=/tmp/old-socket -c hba_file=/tmp/old-hba -c archive_mode=off"
pg_ctl -D /work/source -o "$source_options" -w start >/dev/null
export PGHOST=/tmp/old-socket PGUSER="$1" PGDATABASE="$2"
psql -XAt -v ON_ERROR_STOP=1 <<'SQL' > /work/create-app.sql
{CREATE_MATCHING_DATABASE}
SQL
test -s /work/create-app.sql || exit 20
psql -XAt -v ON_ERROR_STOP=1 <<'SQL' > /work/settings
{DATABASE_SETTINGS}
SQL
psql -XAt -v ON_ERROR_STOP=1 <<'SQL' > /work/sequences
{SEQUENCES}
SQL
pg_dump --format=custom --no-acl --no-owner --no-password --file=/work/dump
"""
LIST_ATTACHMENTS: Final = f"""
{PSQL} --dbname={DATABASE_NAME} <<'SQL' > /work/attachments.json
{ATTACHMENT_SQL}
SQL
"""


def load_dump(check_loaded: str) -> str:
    return f"""
mkdir /tmp/new-socket
chmod 700 /tmp/new-socket
trap 'pg_ctl -D "$PGDATA" -m fast -w stop >/dev/null 2>&1 || true' EXIT
export PGHOST=/tmp/new-socket PGUSER=postgres
initdb -A trust >/dev/null
pg_ctl -o "-c listen_addresses= -c unix_socket_directories=/tmp/new-socket" -w start >/dev/null
{SET_UP_MATCHING_DATABASE}
{PSQL} --dbname={DATABASE_NAME} <<'SQL' > /tmp/loaded-settings
{DATABASE_SETTINGS}
SQL
cmp /work/settings /tmp/loaded-settings || exit 21
pg_restore --no-owner --no-acl --role=app --exit-on-error --single-transaction --dbname={DATABASE_NAME} /work/dump
{PSQL} --dbname={DATABASE_NAME} <<'SQL' > /tmp/loaded-sequences
{SEQUENCES}
SQL
cmp /work/sequences /tmp/loaded-sequences || {{ echo 'The sequence values changed during the load.' >&2; exit 1; }}
{PSQL} --dbname={DATABASE_NAME} <<'SQL' > /tmp/other-owners
{APP_OWNS_RELATIONS}
SQL
test "$(cat /tmp/other-owners)" = 0
{check_loaded}
test -f "$PGDATA/global/pg_control"
touch "$PGDATA/{SET_UP_COMPLETE}"
pg_ctl -m fast -w stop >/dev/null
rm /work/dump /work/create-app.sql /work/settings /work/sequences
"""


# Run by the image the old site's own database runs: only its PostgreSQL can start the old cluster.
PREPARE_SOURCE: Final = """
test -f /old/global/pg_control
test ! -e /old/postmaster.pid
test ! -e /old/standby.signal
test ! -e /old/recovery.signal
test -z "$(find /old -type l -print -quit)"
install -d -m 0700 -o postgres -g postgres /work/source
test -z "$(find /work/source -mindepth 1 -print -quit)"
chown postgres /work
for part in PG_VERSION base global pg_commit_ts pg_dynshmem pg_logical pg_multixact pg_notify pg_replslot \
    pg_serial pg_snapshots pg_stat pg_stat_tmp pg_subtrans pg_tblspc pg_twophase pg_wal pg_xact; do
    if test -e "/old/$part"; then cp -a "/old/$part" /work/source/; fi
done
touch /work/source/postgresql.conf
touch /work/source/pg_ident.conf
chown -R postgres:postgres /work/source
as_postgres=$(command -v gosu || command -v su-exec)
exec "$as_postgres" postgres bash -e -o pipefail -c "$1" dump "$2" "$3"
"""
# Run by the serving database's own image inside that database's network, where its stock rules trust a replication client.
# The dump is gone before the files arrive. Keep one extra database folder free for the serving site.
COPY_SERVING: Final = f"""
read -r database files <<< "$(du -sk "${{@:2}}" | cut -f1 | tr '\\n' ' ')"
needed=$(( 4 * database + (database > files ? database : files) ))
free=$(df -Pk /practice | awk 'NR == 2 {{print $4}}')
test "$free" -ge "$needed" || {{ echo $(( (needed - free) / 1024 + 1 )); exit {NO_ROOM}; }}
pg_basebackup -h 127.0.0.1 -U "$1" -w -D /practice/serving/database -X stream -c fast || exit 23
chown -R postgres:postgres /practice/serving
"""
# Run with no network. The loader takes only a cleanly stopped cluster, so PostgreSQL finishes the copy's recovery first.
SETTLE_COPY: Final = """
export PGDATA=/copy/database
as_postgres=$(command -v gosu || command -v su-exec)
"$as_postgres" postgres pg_ctl -o "-c listen_addresses= -c unix_socket_directories=/tmp -c archive_mode=off" -w start >/dev/null
"$as_postgres" postgres pg_ctl -m fast -w stop >/dev/null
"""
# Run by the product's declared image. A dump loads into the same PostgreSQL or a newer one, never an older one.
PREPARE_COPY: Final = f"""
case "$PGDATA" in {DATA_PATH}/*) ;; *) exit 19 ;; esac
case "$PGDATA" in */../*|*/./*|*/..|*/.) exit 19 ;; esac
major=$(postgres --version | awk '{{split($3, parts, "."); print parts[1]}}')
test "$(cat /work/source/PG_VERSION)" -le "$major" || exit 22
install -d -m 0700 -o postgres -g postgres "$PGDATA"
relative="${{PGDATA#{DATA_PATH}/}}"
test -z "$(find "$PGDATA" -mindepth 1 -print -quit)"
touch "$PGDATA/.launchplane-mount-probe"
test "$PGDATA/.launchplane-mount-probe" -ef "/work/plain/database/$relative/.launchplane-mount-probe" || exit 19
rm "$PGDATA/.launchplane-mount-probe"
chown postgres /work /work/dump /work/create-app.sql /work/settings /work/sequences
as_postgres=$(command -v gosu || command -v su-exec)
exec "$as_postgres" postgres bash -e -o pipefail -c "$1" load
"""
FILE_CHECK: Final = """
import json
import subprocess
import sys
from pathlib import Path

exec(compile(sys.argv[1], "pair_files.py", "exec"))
work = Path("/work")
plain = work / "plain"
files = plain / "files" / "filestore" / "app"
copy_filestore(Path("/old"), files)
verify_attachments(files, json.loads((work / "attachments.json").read_text()))
(work / "attachments.json").unlink()
shutil.rmtree(work / "source")
subprocess.run(["sync", "-f", str(work)], check=True)
"""


@dataclass(frozen=True)
class StoppedPair:
    database_path: PurePosixPath
    filestore_path: PurePosixPath | None
    login: str
    database: str
    image: str

    @property
    def folders(self) -> tuple[PurePosixPath, ...]:
        return (self.database_path,) if self.filestore_path is None else (self.database_path, self.filestore_path)


def legacy_mount(path: PurePosixPath, destination: str) -> Mount:
    if not path.is_absolute() or path == PurePosixPath("/") or ".." in path.parts:
        raise ContainerHostRefused("The stopped legacy pair needs specific, absolute local mount paths.")
    return Mount(destination, str(path), type="bind", read_only=True)


# A loader has its own name, so one that was made is found also when the answer came late. None is made twice.
def made_loader(host: ContainerHost, make: Callable[[str], Container]) -> Container:
    name = f"launchplane-loader-{uuid4().hex}"
    try:
        return make(name)
    except APIError:
        raise
    except NO_REPLY as late:
        for _ in range(SECONDS_UNTIL_MADE):
            with suppress(NotFound):
                return asked_until_answered(partial(host.client.containers.get, name), host.sleep, host.clock)
            host.sleep(1)
        raise late from None


# A start can work long after its answer was given up on. It is sent once, so no stage runs twice.
def start_once(host: ContainerHost, loader: Container) -> None:
    try:
        loader.start()
    except APIError:
        raise
    except NO_REPLY:
        given_up_at = host.clock() + LONGEST_PATIENCE
        while loader.status == "created":
            if host.clock() >= given_up_at:
                raise
            host.sleep(1)
            asked_until_answered(loader.reload, host.sleep, host.clock, patience=given_up_at - host.clock())


def remove_loader(container: Container) -> None:
    try:
        container.remove(force=True, v=True)
    except NotFound:
        return
    except APIError as error:
        if error.status_code != HTTPStatus.CONFLICT:
            raise
        going = "The loader is still being removed."
        raise TimeoutError(going) from error


def run_loader(
    host: ContainerHost, image: str, command: list[str], mounts: list[Mount], work: PurePosixPath, *, network: str = "none"
) -> None:
    with attempting("Loading the fenced site's data", host.address):
        container = made_loader(
            host,
            lambda name: host.client.containers.create(
                image,
                command,
                name=name,
                network_mode=network,
                mounts=mounts,
                labels={STORAGE_PATHS: str(work), LEGACY_LOAD: str(work)},
            ),
        )
        patience = 0
        try:
            start_once(host, container)
            while container.status not in ("exited", "dead"):
                host.sleep(1)
                asked_until_answered(container.reload, host.sleep, host.clock)
            patience = LONGEST_PATIENCE
            status = container.attrs["State"]["ExitCode"]
            if status == NO_ROOM:
                missing = container.logs(tail=1).decode().strip()
                room = f"The practice needs {missing} MB more free room on the site's server. Nothing was copied."
                raise ContainerHostRefused(room)
            if status:
                reason = {
                    19: "The database image places PostgreSQL outside the delegated bind.",
                    20: "The legacy database uses an unsupported collation provider.",
                    21: "The database encoding, collation or database settings would change.",
                    22: "The declared database image is an older PostgreSQL than the site's. A dump cannot load into an older one.",
                    23: "The serving database did not give the practice a replication copy. It needs wal_level replica, two free "
                    "WAL senders, a free replication slot and a trusted replication line for 127.0.0.1 in pg_hba.conf.",
                }.get(status, "The isolated loader could not verify the legacy database and paired files.")
                raise ContainerHostRefused(reason)
        finally:
            asked_until_answered(partial(remove_loader, container), host.sleep, host.clock, patience=patience)


def fence_loader(host: ContainerHost, work: PurePosixPath) -> None:
    filters: dict[str, str | list[str] | bool] = {"label": f"{LEGACY_LOAD}={work}"}
    with attempting("Checking earlier loaders of the legacy pair", host.address):
        for container in host.client.containers.list(all=True, filters=filters):
            with suppress(NotFound):
                container.remove(force=True, v=True)


def copy_serving_pair(host: ContainerHost, live: StoppedPair, database: str, work: PurePosixPath) -> StoppedPair:
    copy = work.parent / "serving"
    sources = [legacy_mount(path, inside) for path, inside in zip(live.folders, ("/old", "/files"), strict=False)]
    practice = [Mount("/practice", str(work.parent), type="bind"), *sources]
    command = ["bash", "-ec", COPY_SERVING, "copy", live.login, *(mount["Target"] for mount in sources)]
    run_loader(host, live.image, command, practice, work, network=f"container:{database}")
    run_loader(host, live.image, ["bash", "-ec", SETTLE_COPY], [Mount("/copy", str(copy), type="bind")], work)
    return replace(live, database_path=copy / "database")


def load_stopped_pair(
    host: ContainerHost, source: StoppedPair, image: str, work: PurePosixPath, *, hold: Callable[[], None] = lambda: None
) -> None:
    root = PurePosixPath(host.lane_storage().root)
    if work == root or not work.is_relative_to(root) or ".." in work.parts:
        raise ContainerHostError("The private load folder is outside the backed-up production storage.")
    if any(work.is_relative_to(path) or path.is_relative_to(work) for path in source.folders):
        raise ContainerHostRefused("The legacy source and managed destination must use separate storage.")
    host.images.ensure(image)
    host.images.ensure(OVERLAY_IMAGE)
    hold()
    fence_loader(host, work)
    work_mount = Mount("/work", str(work), type="bind")
    dump = ["bash", "-ec", PREPARE_SOURCE, "prepare", DUMP_SOURCE, source.login, source.database]
    run_loader(host, source.image, dump, [work_mount, legacy_mount(source.database_path, "/old")], work)
    hold()
    managed = Mount(DATA_PATH, str(work / "plain" / "database"), type="bind")
    load = load_dump("" if source.filestore_path is None else LIST_ATTACHMENTS)
    run_loader(host, image, ["bash", "-ec", PREPARE_COPY, "prepare", load], [work_mount, managed], work)
    hold()
    if source.filestore_path is None:
        run_loader(host, OVERLAY_IMAGE, ["sh", "-ec", "rm -r /work/source; sync -f /work"], [work_mount], work)
        return
    run_loader(
        host,
        OVERLAY_IMAGE,
        ["python3", "-c", FILE_CHECK, files("launchplane").joinpath("pair_files.py").read_text()],
        [work_mount, legacy_mount(source.filestore_path, "/old")],
        work,
    )
