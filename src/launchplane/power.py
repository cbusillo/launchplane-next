from typing import Final

from docker.models.containers import Container
from pydantic import BaseModel

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.docker_sizing import HostCapacity, charged_for
from launchplane.sizing import MAX_MEMORY_MIB, MIB, MILLICPU, ODOO_BASE_MIB, Limit, OdooSize, WebSize

STEP_MIB: Final = 512
UNLIMITED_START_MIB: Final = 4096
UNLIMITED_SHARE_MIB: Final = 1024


def plain_memory(mib: int) -> str:
    return f"{mib / 1024:.3g} GB"


def plain_pages(workers: int) -> str:
    return "1 page at a time" if workers == 1 else f"{workers} pages at the same time"


class WebPower(BaseModel, frozen=True):
    workers: int
    memory_mib: int
    used_mib: int
    cpu_millis: int
    cpu_count: int
    room_mib: int

    @property
    def page_memory(self) -> int:
        if self.memory_mib:
            return OdooSize.within(Limit(self.cpu_millis, self.memory_mib * MIB), None, self.workers).hard
        return max(self.used_mib, UNLIMITED_SHARE_MIB) * MIB

    @property
    def is_full(self) -> bool:
        return self.room_mib < (self.memory_mib + STEP_MIB if self.memory_mib else UNLIMITED_START_MIB)

    @property
    def suggested(self) -> WebSize | None:
        wanted = 2 * self.memory_mib or max(2 * self.used_mib, UNLIMITED_START_MIB)
        memory = min(-(-wanted // STEP_MIB) * STEP_MIB, self.room_mib // STEP_MIB * STEP_MIB, MAX_MEMORY_MIB)
        if self.is_full or memory <= self.memory_mib:
            return None
        cpu = self.cpu_millis or self.cpu_count * MILLICPU
        by_memory = (memory - ODOO_BASE_MIB) * MIB // self.page_memory - 1
        workers = max(self.workers, min(OdooSize.within(Limit(cpu, memory * MIB), None).workers, by_memory))
        if not self.memory_mib and workers == self.workers:
            return None
        return WebSize(workers=workers, memory_mib=memory, cpu_millis=self.cpu_millis)


def serving_workers(web: Container) -> int:
    command: list[str] = web.attrs["Config"]["Cmd"] or []
    chosen = [int(argument.partition("=")[2]) for argument in command if argument.startswith("--workers=")]
    return max([1, *chosen[-1:]])


def read_power(host: ContainerHost, name: str) -> WebPower:
    web = host.client.containers.get(name)
    capacity = HostCapacity.model_validate(host.system_information())
    limit = host.observed_sizing([name])[name]
    if limit is None:
        reason = "The server could not confirm the website's limits."
        raise ContainerHostError(reason)
    used, _ = charged_for(capacity, web)
    return WebPower(
        workers=serving_workers(web),
        memory_mib=limit.memory // MIB,
        used_mib=used.memory // MIB,
        cpu_millis=limit.cpu_millis,
        cpu_count=capacity.cpu_count,
        room_mib=max(0, host.room_left(web.attrs["Id"]).memory) // MIB,
    )
