from dataclasses import dataclass
from typing import Final

from pydantic import BaseModel, Field

MIB: Final = 1024**2
MILLICPU: Final = 1000
NANO_PER_MILLI: Final = 10**6
OS_MEMORY_FLOOR: Final = 512 * MIB
OS_CPU_FLOOR: Final = 100
HEADROOM_PERCENT: Final = 15
LEGACY_HEADROOM_PERCENT: Final = 25
LEGACY_MEMORY_FLOOR: Final = 32 * MIB
LEGACY_CPU_FLOOR: Final = 50
ODOO_BASE_MIB: Final = 128
ODOO_WORKER_MIB: Final = 256
SIZE_LABEL: Final = "launchplane.sizing"
SIZE_SETTING: Final = "sizing"


class Size(BaseModel, extra="forbid", frozen=True):
    cpu_millis: int = Field(strict=True, ge=100, le=1_000_000)
    memory_mib: int = Field(strict=True, ge=64, le=1_048_576)

    @property
    def mark(self) -> str:
        return f"{self.cpu_millis}/{self.memory_mib}"

    @classmethod
    def from_mark(cls, mark: str | None) -> Size | None:
        if mark is None:
            return None
        cpu, memory = mark.split("/", 1)
        return cls(cpu_millis=int(cpu), memory_mib=int(memory))

    @property
    def label(self) -> str:
        return Limit(self.cpu_millis, self.memory_mib * MIB).label

    def parts(self, *, database: bool) -> tuple[Limit, Limit | None]:
        total = Limit(self.cpu_millis, self.memory_mib * MIB)
        if not database:
            return total, None
        server = Limit(total.cpu_millis // 4, self.memory_mib // 4 * MIB)
        return Limit(total.cpu_millis - server.cpu_millis, total.memory - server.memory), server


@dataclass(frozen=True)
class Limit:
    cpu_millis: int
    memory: int

    @property
    def label(self) -> str:
        if not (self.cpu_millis or self.memory):
            return "Uncapped"
        cpu = f"{self.cpu_millis / MILLICPU:g} CPU" if self.cpu_millis else "CPU uncapped"
        mib = self.memory / MIB
        memory = f"{mib / 1024:g} GiB" if mib >= 1024 else f"{mib:g} MiB" if mib else "Memory uncapped"
        return f"{cpu} · {memory}"

    @property
    def nano_cpus(self) -> int:
        return self.cpu_millis * NANO_PER_MILLI

    @property
    def connections(self) -> int:
        return max(20, min(200, self.memory // (16 * MIB)))

    def postgres(self) -> list[str]:
        return ["postgres", "-c", f"max_connections={self.connections}", "-c", f"shared_buffers={self.memory // (4 * MIB)}MB"]


@dataclass(frozen=True)
class OdooSize:
    workers: int
    hard: int
    soft: int
    connections: int

    @classmethod
    def within(cls, app: Limit, database: Limit) -> OdooSize:
        available = app.memory - ODOO_BASE_MIB * MIB
        workers = max(1, min(app.cpu_millis // MILLICPU, available // (ODOO_WORKER_MIB * MIB) - 1))
        hard = available // (workers + 1)
        return cls(workers, hard, hard * 4 // 5, max(1, (database.connections - 5) // (workers + 2)))

    def arguments(self) -> tuple[str, ...]:
        return (
            f"--workers={self.workers}",
            f"--limit-memory-hard={self.hard}",
            f"--limit-memory-soft={self.soft}",
            f"--db_maxconn={self.connections}",
        )


def room_after_reserve(cpu_millis: int, memory: int) -> Limit:
    return Limit(
        cpu_millis - OS_CPU_FLOOR - cpu_millis * HEADROOM_PERCENT // 100,
        memory - OS_MEMORY_FLOOR - memory * HEADROOM_PERCENT // 100,
    )


def legacy_use(cpu_millis: int, memory: int) -> Limit:
    return Limit(
        cpu_millis + max(LEGACY_CPU_FLOOR, cpu_millis * LEGACY_HEADROOM_PERCENT // 100),
        memory + max(LEGACY_MEMORY_FLOOR, memory * LEGACY_HEADROOM_PERCENT // 100),
    )
