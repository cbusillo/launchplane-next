from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Final, Literal

from pydantic import BaseModel, Field

from launchplane.instance import Mount, background_service_container_of
from launchplane.odoo import FILES_PATH

type ControlRoleName = Literal["odoo", "worker", "reader"]

REPLACED_MOUNTS: Final = {"/etc/odoo.conf", "/var/run/postgresql"}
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
    interval: str
    timeout: str
    retries: int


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


class ControlRoleScope(BaseModel, frozen=True):
    mounts: tuple[Mount, ...]
    networks: tuple[str, ...]


type ControlScopes = Mapping[ControlRoleName, ControlRoleScope]


class ControlRole(ControlRoleScope, frozen=True):
    environment: dict[str, str] = Field(repr=False)
    restart: Literal["on-failure", "unless-stopped"]
    healthcheck: ComposeHealth | None = None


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
                if mount.target not in REPLACED_MOUNTS and not PurePosixPath(mount.target).is_relative_to(FILES_PATH)
            ),
            networks=tuple(self.networks[key].name for key in service.networks),
            restart=service.restart,
            healthcheck=service.healthcheck,
        )

    def scopes(self) -> ControlScopes:
        names: tuple[ControlRoleName, ...] = ("odoo", *BACKGROUND_ROLES)
        scopes: dict[ControlRoleName, ControlRoleScope] = {}
        for name in names:
            role = self.role(name)
            scopes[name] = ControlRoleScope(mounts=role.mounts, networks=role.networks)
        return scopes
