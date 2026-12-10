#!/usr/bin/env bash
set -euo pipefail
stage="$1"
cd "$2"
if grep -q '^LAUNCHPLANE_PRODUCTION_REVISION=' .env 2>/dev/null; then
    printf '%s\n' 'The provider fixture needs a disposable Odoo bed.' >&2
    exit 1
fi
(umask 022; tar -xf - -C "$stage")
control="$3"
if test -z "$control"; then control="$(docker compose ps -q odoo)"; fi
image="$(docker inspect --format '{{.Image}}' "$control")"
network="lp-provider-$(basename "$stage")"
sql_container="$network-sql"
sql_image='mcr.microsoft.com/mssql/server@sha256:aa8b3d8c1fcfbc2613c30c9f47df4cdb83cca7d1af3793809be23d9268dc8aff'
downloaded=false
cleanup() {
    status=$?
    if docker container inspect "$sql_container" >/dev/null 2>&1; then
        docker stop --time 3 "$sql_container" >/dev/null || status=1
        for count in $(seq 1 20); do
            if ! docker container inspect "$sql_container" >/dev/null 2>&1; then break; fi
            sleep 0.25
        done
        if docker container inspect "$sql_container" >/dev/null 2>&1; then
            docker container rm "$sql_container" >/dev/null || status=1
        fi
    fi
    docker network rm "$network" >/dev/null || status=1
    if test "$downloaded" = true; then docker image rm "$sql_image" >/dev/null || status=1; fi
    exit "$status"
}
docker network create --internal "$network" >/dev/null
trap cleanup EXIT
if ! docker image inspect "$sql_image" >/dev/null 2>&1; then
    docker pull "$sql_image"
    downloaded=true
fi
owner_password="$(openssl rand -hex 24)Aa9!"
reader_password="$(openssl rand -hex 24)Aa9!"
(umask 077; printf '%s\n' "$reader_password" > "$stage/fixture-password")
docker run --rm -d --network "$network" --name "$sql_container" --memory 3g --cpus 2 \
    -e ACCEPT_EULA=Y -e MSSQL_PID=Developer -e "MSSQL_SA_PASSWORD=$owner_password" "$sql_image" >/dev/null
sqlcmd() {
    docker exec -i -e "SQLCMDPASSWORD=$owner_password" "$sql_container" /opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C -b "$@"
}
ready=false
for count in $(seq 1 60); do
    if sqlcmd -Q 'SELECT 1' >/dev/null 2>&1; then ready=true; break; fi
    sleep 1
done
if test "$ready" != true; then
    docker logs --tail 18 "$sql_container"
    exit 1
fi
sqlcmd >/dev/null <<SQL
CREATE DATABASE TimeXpress;
GO
CREATE LOGIN fixture_reader WITH PASSWORD = '$reader_password';
GO
USE TimeXpress;
CREATE USER fixture_reader FOR LOGIN fixture_reader;
CREATE TABLE dbo.Employees (IDClock varchar(24), CompNum varchar(24));
CREATE TABLE dbo.uData (ID int, Userid varchar(24), CheckTime datetime2, Original_Value datetime2);
CREATE TABLE dbo.uDataBk (ID int, Userid varchar(24), CheckTime datetime2, Original_Value datetime2, [Deleted Date] datetime2);
INSERT INTO dbo.Employees VALUES ('fixture-badge ', '42');
INSERT INTO dbo.uData VALUES (41, '42', '2026-12-01T09:00:00', '2026-12-01T09:00:00');
INSERT INTO dbo.uDataBk VALUES (82, '42', '2026-12-01T08:00:00', '2026-12-01T08:00:00', '2026-12-01T09:00:00');
GRANT SELECT TO fixture_reader;
GO
SQL
sql_address="$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$sql_container")"
docker run --rm --user "$(id -u):$(id -g)" --network "$network" --dns 127.0.0.1 \
    -e PYTHONPATH=/fixture:/fixture/pydeps:/odoo:/opt/project/src:/opt/extra_addons -e "FIXTURE_SQL_ADDRESS=$sql_address" \
    -v "$stage:/fixture:ro" -w /fixture --entrypoint /bin/sh "$image" -ec '
        set -- $(hostname -i)
        exec /venv/bin/python -m tests.provider_client_bed \
            --opw /fixture/opw --cm /fixture/cm --shared /fixture/shared --host "$1" \
            --timexpress-host "$FIXTURE_SQL_ADDRESS" --timexpress-password-file /fixture/fixture-password
    '
