from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final, Literal

from pydantic import BaseModel, Field

from launchplane.instance import Mount, RunningInstance, background_service_container_of, odoo_private_mount
from launchplane.odoo import FILES_PATH

type ControlRoleName = Literal["odoo", "worker", "reader", "jobs"]

REPLACED_MOUNTS: Final = {"/etc/odoo.conf", "/var/run/postgresql"}
BACKGROUND_ROLES: Final[tuple[ControlRoleName, ...]] = ("worker", "reader", "jobs")
BACKGROUND_SUFFIXES: Final[Mapping[ControlRoleName, str]] = {"reader": "-host-reader", "jobs": "-scheduled-jobs"}


def control_background_name(instance: str, role: ControlRoleName) -> str:
    suffix = BACKGROUND_SUFFIXES.get(role)
    return f"{instance}{suffix}" if suffix else background_service_container_of(instance)


def control_role_of(instance: str, container: str) -> ControlRoleName:
    for role in BACKGROUND_ROLES:
        if container == control_background_name(instance, role):
            return role
    return "worker"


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


def follows_control_role(mount: Mount) -> bool:
    return mount.path not in REPLACED_MOUNTS and not PurePosixPath(mount.path).is_relative_to(FILES_PATH)


@dataclass(frozen=True)
class ControlScopes:
    current: Mapping[ControlRoleName, ControlRoleScope]
    earlier: RunningInstance | None = None

    def for_instance(
        self, name: ControlRoleName, owner: str, container: str, mounts: tuple[Mount, ...], networks: tuple[str, ...]
    ) -> ControlRoleScope:
        if self.earlier is None or self.earlier.container != owner:
            return self.current[name]
        kept = self.earlier.mounts if name == "odoo" else mounts
        known = odoo_private_mount(container)
        expected = tuple(mount for mount in kept if follows_control_role(mount) and mount != known)
        outside = tuple(network for network in networks if network in self.earlier.networks)
        return ControlRoleScope(mounts=expected, networks=outside)


class ControlRole(ControlRoleScope, frozen=True):
    environment: dict[str, str] = Field(repr=False)
    restart: Literal["on-failure", "unless-stopped"]
    healthcheck: ComposeHealth | None = None


class ControlRoles(BaseModel):
    services: ComposeControlServices
    networks: dict[str, ComposeName]
    volumes: dict[str, ComposeName]

    def role(self, name: ControlRoleName) -> ControlRole:
        # Odoo's scheduled jobs have the web's access and never the worker's keys, as in the installed web that ran them.
        web = self.services.odoo
        service = {"odoo": web, "jobs": web, "worker": self.services.worker, "reader": self.services.reader}[name]
        return ControlRole(
            environment={key: value.replace("$$", "$") for key, value in service.environment.items() if value is not None},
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

    def scopes(self, earlier: RunningInstance | None = None) -> ControlScopes:
        names: tuple[ControlRoleName, ...] = ("odoo", *BACKGROUND_ROLES)
        scopes: dict[ControlRoleName, ControlRoleScope] = {}
        for name in names:
            role = self.role(name)
            scopes[name] = ControlRoleScope(mounts=role.mounts, networks=role.networks)
        return ControlScopes(scopes, earlier)
