import json
import shlex
from collections.abc import Callable

from launchplane.sizing import POSTGRES
from tests.bed import wait_for

type Shell = Callable[[str], str]


def server_id(shell: Shell, database: str) -> str:
    return shell(f"docker inspect --format '{{{{.Id}}}}' {database}").strip()


def has_file_room(shell: Shell, database: str) -> bool:
    answer = shell(f"docker exec {database} psql -XAt -U postgres -c 'SHOW max_files_per_process'").strip()
    return POSTGRES[-1] == f"max_files_per_process={answer}"


# Makes the server again on its data as Launchplane did before servers had room for a large Odoo's open files.
def make_old_server(shell: Shell, database: str, image: str | None = None) -> str:
    [found] = json.loads(shell(f"docker inspect {database}"))
    [(network, joined)] = found["NetworkSettings"]["Networks"].items()
    [data] = found["Mounts"]
    words = ["docker", "create", "--name", database, "--restart", "unless-stopped", "--network", network]
    words += [f"--network-alias={alias}" for alias in joined["Aliases"] or ()]
    words += [f"--label={name}={value}" for name, value in found["Config"]["Labels"].items()]
    words += ["--env=POSTGRES_PASSWORD=unused", f"--volume={data['Name']}:{data['Destination']}", image or found["Config"]["Image"]]
    shell(f"docker stop --time 60 {database} && docker rm {database} && {shlex.join(words)} && docker start {database}")
    wait_for(
        lambda: "ready" in shell(f"docker exec {database} psql -XAt -U postgres -d app -c \"SELECT 'ready'\" || true"), seconds=60
    )
    assert not has_file_room(shell, database)
    return server_id(shell, database)
