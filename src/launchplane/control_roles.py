from typing import Literal

from pydantic import BaseModel, Field

from launchplane.instance import Mount, background_service_container_of

type ControlRoleName = Literal["odoo", "worker", "reader"]

DATA_MOUNTS = {"/etc/odoo.conf", "/var/run/postgresql", "/volumes/data"}
BACKGROUND_ROLES: tuple[ControlRoleName, ...] = ("worker", "reader")


def control_background_name(instance: str, role: ControlRoleName) -> str:
    return f"{instance}-host-reader" if role == "reader" else background_service_container_of(instance)


class ComposeMount(BaseModel):
    type: Literal["bind", "volume"]
    source: str
    target: str
    read_only: bool = False


class ComposeName(BaseModel):
    name: str


class ComposeHealth(BaseModel):
    test: list[str]


class ComposeRole(BaseModel):
    environment: dict[str, str | None] = Field(repr=False)
    networks: dict[str, object]
    volumes: tuple[ComposeMount, ...]
    restart: Literal["on-failure", "unless-stopped"]
    healthcheck: ComposeHealth | None = None


class ComposeControlServices(BaseModel):
    odoo: ComposeRole
    worker: ComposeRole
    reader: ComposeRole


class ControlRole(BaseModel):
    environment: dict[str, str] = Field(repr=False)
    mounts: tuple[Mount, ...]
    networks: tuple[str, ...]
    restart: Literal["on-failure", "unless-stopped"]
    healthcheck: tuple[str, ...] = ()


class ControlRoles(BaseModel):
    services: ComposeControlServices
    networks: dict[str, ComposeName]
    volumes: dict[str, ComposeName]

    def role(self, name: ControlRoleName) -> ControlRole:
        service = {"odoo": self.services.odoo, "worker": self.services.worker, "reader": self.services.reader}[name]
        return ControlRole(
            environment={key: value for key, value in service.environment.items() if value is not None},
            mounts=tuple(
                Mount(
                    source=self.volumes[mount.source].name if mount.type == "volume" else mount.source,
                    path=mount.target,
                    read_only=mount.read_only,
                )
                for mount in service.volumes
                if mount.target not in DATA_MOUNTS
            ),
            networks=tuple(self.networks[key].name for key in service.networks),
            restart=service.restart,
            healthcheck=tuple(service.healthcheck.test) if service.healthcheck else (),
        )
