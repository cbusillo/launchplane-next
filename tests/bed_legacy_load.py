from contextlib import closing
from time import monotonic
from uuid import uuid4

from docker.types import Mount

from launchplane.container_host import ContainerHost
from launchplane.data_set import DATA_PATH, PSQL
from launchplane.instance import new_generation
from launchplane.legacy_load import LEGACY_LOAD, StoppedPair, fence_loader, load_stopped_pair
from launchplane.storage import OVERLAY_IMAGE

SEED = f"""
as_postgres=$(command -v gosu || command -v su-exec)
install -d -m 0700 -o postgres -g postgres "$PGDATA"
"$as_postgres" postgres initdb -A trust >/dev/null
"$as_postgres" postgres pg_ctl -o "-c listen_addresses=" -w start >/dev/null
{PSQL} --dbname=postgres <<'SQL'
CREATE DATABASE legacy TEMPLATE template0 LC_COLLATE 'C' LC_CTYPE 'C';
SQL
{PSQL} --dbname=legacy <<'SQL'
CREATE TABLE crm_lead (id serial PRIMARY KEY, name text);
CREATE TABLE ir_attachment (store_fname text, checksum text);
INSERT INTO crm_lead(name) VALUES ('Lead before pause');
SELECT setval('crm_lead_id_seq', 42);
INSERT INTO ir_attachment VALUES ('aa/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'a94a8fe5ccb19ba61c4c0873d391e987982fbbd3');
SQL
"$as_postgres" postgres pg_ctl -m fast -w stop >/dev/null
printf '%s\n' "${{PGDATA#{DATA_PATH}/}}"
"""  # noqa: S608 fixed SQL for this fixture
CHECK = f"""
as_postgres=$(command -v gosu || command -v su-exec)
"$as_postgres" postgres pg_ctl -o "-c listen_addresses=" -w start >/dev/null
trap '"$as_postgres" postgres pg_ctl -m fast -w stop >/dev/null' EXIT
{PSQL} --dbname=app <<'SQL'
SELECT name FROM crm_lead;
SELECT last_value FROM crm_lead_id_seq;
SELECT tableowner FROM pg_tables WHERE tablename='crm_lead';
SQL
"""  # noqa: S608 fixed SQL for this fixture


def inside(host: ContainerHost, image: str, command: list[str], mounts: list[Mount]) -> bytes:
    return host.client.containers.run(image, command, mounts=mounts, network_mode="none", remove=True)


def exercise(host: ContainerHost, image: str) -> None:
    host.images.ensure(image)
    storage = host.lane_storage()
    generation = new_generation()
    legacy = f"legacy-{uuid4().hex}"
    target = f"adopted-{generation}"
    owner = "local-rehearsal/production"
    source_folder, target_folder = storage.directory(legacy), storage.directory(target)
    for part in ("database", "files"):
        storage.overlay("prepare", legacy, part, owner)
    try:
        database = source_folder / "plain" / "database"
        cluster = inside(host, image, ["bash", "-ec", SEED], [Mount(DATA_PATH, str(database), type="bind")])
        filestore = source_folder / "plain" / "files"
        inside(
            host,
            OVERLAY_IMAGE,
            ["sh", "-ec", "mkdir -p /old/aa; printf test > /old/aa/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
            [Mount("/old", str(filestore), type="bind")],
        )
        storage.overlay("prepare", target, "database", owner)
        storage.overlay("prepare", target, "files", owner)
        abandoned = f"{target}-abandoned"
        host.client.containers.run(
            OVERLAY_IMAGE,
            ["sleep", "60"],
            name=abandoned,
            network_mode="none",
            detach=True,
            labels={LEGACY_LOAD: str(target_folder)},
        )
        started = monotonic()
        source = StoppedPair(database / cluster.decode().strip().splitlines()[-1], filestore, "postgres", "legacy")
        load_stopped_pair(host, source, image, target_folder)
        assert host.find_container(abandoned) is None
        observed = inside(
            host, image, ["bash", "-ec", CHECK], [Mount(DATA_PATH, str(target_folder / "plain" / "database"), type="bind")]
        )
        assert observed.splitlines() == [b"Lead before pause", b"42", b"app"], observed
        saved = inside(
            host,
            OVERLAY_IMAGE,
            ["cat", "/files/filestore/app/aa/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
            [Mount("/files", str(target_folder / "plain" / "files"), type="bind", read_only=True)],
        )
        assert saved == b"test"
        print(f"Stopped-source copy, load and readback took {monotonic() - started:.2f}s.")  # noqa: T201
    finally:
        fence_loader(host, target_folder, image)
        for name in (target, legacy):
            storage.overlay("remove", name, "record", owner)
        for name in (target, legacy):
            assert storage.owner(name) == ""


def main(image: str) -> None:
    host = ContainerHost.from_environment()
    with closing(host.client):
        exercise(host, image)


if __name__ == "__main__":
    import sys

    main(sys.argv[1])
