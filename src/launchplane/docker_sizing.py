from typing import cast

from docker.models.containers import Container
from pydantic import BaseModel, Field

from launchplane.sizing import MILLICPU, NANO_PER_MILLI, Limit, legacy_use


class HostCapacity(BaseModel):
    cpu_count: int = Field(alias="NCPU", gt=0)
    memory: int = Field(alias="MemTotal", gt=0)
    memory_limit: bool = Field(default=False, alias="MemoryLimit")
    swap_limit: bool = Field(default=False, alias="SwapLimit")


class ConfiguredLimit(BaseModel):
    nano_cpus: int = Field(default=0, alias="NanoCpus")
    memory: int = Field(default=0, alias="Memory")
    swap: int = Field(default=0, alias="MemorySwap")
    cpu_quota: int = Field(default=0, alias="CpuQuota")
    cpu_period: int = Field(default=0, alias="CpuPeriod")

    @property
    def cpu(self) -> int:
        if self.nano_cpus > 0:
            return (self.nano_cpus + NANO_PER_MILLI - 1) // NANO_PER_MILLI
        if self.cpu_quota > 0:
            period = self.cpu_period or 100_000
            return (self.cpu_quota * MILLICPU + period - 1) // period
        return 0


class CpuSample(BaseModel):
    cpu_usage: dict[str, object] = {}
    system_cpu_usage: int = 0
    online_cpus: int = 0

    @property
    def used(self) -> int:
        value = self.cpu_usage.get("total_usage")
        return value if isinstance(value, int) else 0


class UsageSample(BaseModel):
    cpu_stats: CpuSample = CpuSample()
    precpu_stats: CpuSample = CpuSample()
    memory_stats: dict[str, object] = {}

    @property
    def memory_kept(self) -> int:
        usage, details = self.memory_stats.get("usage"), self.memory_stats.get("stats")
        # noinspection PyUnnecessaryCast
        idle = cast(dict[str, object], details).get("inactive_file") if isinstance(details, dict) else 0
        return max(0, usage - (idle if isinstance(idle, int) else 0)) if isinstance(usage, int) else 0

    def with_headroom(self, cpu_count: int) -> Limit:
        now, before = self.cpu_stats, self.precpu_stats
        elapsed = now.system_cpu_usage - before.system_cpu_usage
        cpu = max(now.used - before.used, 0) * (now.online_cpus or cpu_count) * MILLICPU // elapsed if elapsed > 0 else 0
        memory = self.memory_stats.get("usage")
        return legacy_use(cpu, memory if isinstance(memory, int) else 0)


def configured_limit(container: Container) -> ConfiguredLimit:
    return ConfiguredLimit.model_validate(container.attrs.get("HostConfig", {}))


def charged_for(host: HostCapacity, container: Container) -> tuple[Limit, bool]:
    caps = configured_limit(container)
    memory = caps.memory if host.memory_limit and caps.memory > 0 else 0
    if caps.cpu and memory:
        return Limit(caps.cpu, memory), False
    sample = UsageSample.model_validate(container.stats(stream=False)).with_headroom(host.cpu_count)
    return Limit(caps.cpu or sample.cpu_millis, memory or sample.memory), True


# The server takes back a container's idle file cache when it runs short, so an uncapped one is not charged for it.
def held_by_container(host: HostCapacity, container: Container, sample: UsageSample) -> Limit:
    caps = configured_limit(container)
    if host.memory_limit and caps.memory > 0:
        return Limit(caps.cpu, caps.memory)
    return Limit(caps.cpu, legacy_use(0, sample.memory_kept).memory)


def observed_limit(caps: ConfiguredLimit, answer: str) -> Limit | None:
    fields = answer.split()
    if len(fields) != 4 or not all(value == "max" or (value.isascii() and value.isdecimal()) for value in fields):
        return None
    memory, _swap, quota, period = (0 if value == "max" else int(value) for value in fields)
    if period <= 0 or memory != caps.memory or (fields[0] == "max") != (caps.memory == 0):
        return None
    if (fields[2] == "max") != (caps.cpu == 0) or (quota == 0 and fields[2] != "max"):
        return None
    if caps.nano_cpus and quota * 10**9 != caps.nano_cpus * period:
        return None
    if caps.cpu_quota > 0 and quota * (caps.cpu_period or 100_000) != caps.cpu_quota * period:
        return None
    if caps.memory and (caps.swap != caps.memory or fields[1] != "0"):
        return None
    return Limit(caps.cpu, memory)
