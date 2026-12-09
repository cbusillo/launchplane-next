import inspect
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar

import docker
from docker.models.containers import Container

from launchplane.container_host import ContainerHost, RunOptions
from launchplane.data_set import SET_UP_PATH, SET_UP_SCRIPT
from launchplane.docker_answers import CommandResult, tar_of
from launchplane.host_logins import HostLogins
from launchplane.host_secrets import HostSecrets

from .holds import Holds

HOLDS = Path(os.environ.get("LAUNCHPLANE_HOLDS", "/var/lib/launchplane/holds"))
calls = Holds(HOLDS)


class Held:
    held_as: ClassVar[str]

    def __getattribute__(self, name: str) -> Any:  # noqa: ANN401 whatever the part's attribute is
        value = object.__getattribute__(self, name)
        if name.startswith("_") or not inspect.ismethod(value):
            return value
        return calls.around(f"{type(self).held_as}.{name}", value)


class HeldLogins(Held, HostLogins):
    held_as = "logins"


class HeldHost(Held, ContainerHost):
    held_as = "host"

    @staticmethod
    def start_set_up(database: Container) -> None:
        calls.around("host.start_set_up", ContainerHost.start_set_up)(database)

    def __init__(
        self,
        client: docker.DockerClient,
        address: str,
        *,
        secrets: HostSecrets | None = None,
        storage_root: str | None = None,
        restricted: bool = False,
    ) -> None:
        super().__init__(client, address, secrets=secrets, storage_root=storage_root, restricted=restricted)
        self.logins = HeldLogins(client, address, self.secrets, restricted=restricted)

    def create(self, options: RunOptions) -> Container:
        command = options.command
        if command and options.labels.get("launchplane.part") == "initializer":
            commit = "env.cr.commit()"
            pause_at_commit = "from pathlib import Path\nimport time\nPath('/tmp/held-at-commit').touch()\ntime.sleep(300)"
            for when, replacement in (
                ("before", f"{pause_at_commit}\n{commit}"),
                ("after", f"{commit}\n{pause_at_commit}"),
                ("refuse", "raise SystemExit('The bed refused the final transaction.')"),
            ):
                if calls.consume(f"first-start-{when}", f"{options.container} {options.labels.get('launchplane.product', '')}"):
                    assert commit in command[-1]
                    options = replace(options, command=[*command[:-1], command[-1].replace(commit, replacement)])
        made = super().create(options)
        if options.labels.get("launchplane.part") == "database":
            if calls.consume("first-start-postgres", options.container):
                self.pause_postgres_setup(made, "")
            elif calls.consume("first-start-rules", options.container):
                prefix, separator, _ = SET_UP_SCRIPT.partition('cat > "$PGDATA/pg_hba.conf"')
                assert separator
                self.pause_postgres_setup(made, prefix)
        return made

    @staticmethod
    def pause_postgres_setup(database: Container, prefix: str) -> None:
        archive = tar_of("00-pause.sh", f"{prefix}touch /tmp/held-setup\nsleep 300\n".encode())
        database.put_archive(str(SET_UP_PATH.parent), archive)  # pyright: ignore[reportUnknownMemberType]

    def run_in(self, container: str, command: list[str]) -> CommandResult:
        return super().run_in(container, calls.stop_before_rename(command))
