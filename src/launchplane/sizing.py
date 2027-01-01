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
MAX_MEMORY_MIB: Final = 1024**2
# A process of a large Odoo's database holds more files open than PostgreSQL's own limit of 1,000.
DATABASE_OPEN_FILES: Final = 8192
POSTGRES: Final = ("postgres", "-c", f"max_files_per_process={DATABASE_OPEN_FILES // 2}")
SIZE_LABEL: Final = "launchplane.sizing"
SIZE_SETTING: Final = "sizing"


class Size(BaseModel, extra="forbid", frozen=True):
    cpu_millis: int = Field(strict=True, ge=100, le=1_000_000)
    memory_mib: int = Field(strict=True, ge=64, le=MAX_MEMORY_MIB)

    @property
    def mark(self) -> str:
        return f"{self.cpu_millis}/{self.memory_mib}"

    @classmethod
    def from_mark(cls, mark: str | None) -> Size | WebSize | None:
        if mark is None:
            return None
        if mark.startswith("web/"):
            _, workers, memory, cpu, database_cpu, database_memory = mark.split("/")
            database = Limit(int(database_cpu), int(database_memory)) if int(database_memory) else None
            return WebSize(workers=int(workers), memory_mib=int(memory), cpu_millis=int(cpu), database=database)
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
        return [*POSTGRES, "-c", f"max_connections={self.connections}", "-c", f"shared_buffers={self.memory // (4 * MIB)}MB"]


class WebSize(BaseModel, extra="forbid", frozen=True):
    workers: int = Field(strict=True, gt=0)
    memory_mib: int = Field(strict=True, gt=ODOO_BASE_MIB)
    cpu_millis: int = 0
    database: Limit | None = None

    @property
    def mark(self) -> str:
        db = self.database or Limit(0, 0)
        return f"web/{self.workers}/{self.memory_mib}/{self.cpu_millis}/{db.cpu_millis}/{db.memory}"

    def parts(self, *, database: bool) -> tuple[Limit, Limit | None]:
        return Limit(self.cpu_millis, self.memory_mib * MIB), self.database if database else None

    @property
    def label(self) -> str:
        return f"{self.workers} HTTP workers · Web {self.parts(database=False)[0].label}"


@dataclass(frozen=True)
class OdooSize:
    workers: int
    hard: int
    soft: int
    connections: int

    @classmethod
    def within(cls, app: Limit, database: Limit | None, workers: int | None = None) -> OdooSize:
        available = app.memory - ODOO_BASE_MIB * MIB
        workers = workers or max(1, min(app.cpu_millis // MILLICPU, available // (ODOO_WORKER_MIB * MIB) - 1))
        hard = available // (workers + 1)
        connections = database.connections if database else 100
        return cls(workers, hard, hard * 4 // 5, max(1, (connections - 5) // (workers + 2)))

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


def unclaimed(room: Limit, observed: list[tuple[Limit, bool]]) -> Limit:
    return Limit(
        room.cpu_millis - sum(used.cpu_millis for used, _ in observed), room.memory - sum(used.memory for used, _ in observed)
    )


def legacy_use(cpu_millis: int, memory: int) -> Limit:
    return Limit(
        cpu_millis + max(LEGACY_CPU_FLOOR, cpu_millis * LEGACY_HEADROOM_PERCENT // 100),
        memory + max(LEGACY_MEMORY_FLOOR, memory * LEGACY_HEADROOM_PERCENT // 100),
    )
