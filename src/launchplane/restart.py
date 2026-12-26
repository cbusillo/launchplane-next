from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from docker.errors import APIError, DockerException
from docker.models.containers import Container
from pydantic import BaseModel, Field

from launchplane.act import Lanes, NeedsOperator, Proxy, Stopped, Waiting
from launchplane.container_host import ContainerHost, RunOptions
from launchplane.docker_answers import ODOO_PRIVATE_VOLUME, ContainerHostError, ContainerHostRefused
from launchplane.docker_sizing import configured_limit
from launchplane.gate import LOST
from launchplane.instance import BACK_SOON, DEFAULT_HTTP_PORT, InstanceState, LaneReading, LaneRoute, RunningInstance
from launchplane.judge import is_loaded_as_written
from launchplane.maintenance import earlier_check
from launchplane.product import Product
from launchplane.sizing import MAX_MEMORY_MIB, ODOO_BASE_MIB, SIZE_LABEL, Limit, WebSize
from launchplane.slowness import LastHour, read_log, summarize
from launchplane.steps import Check, CheckRefused, MaintenanceOutcome, MaintenanceResult
from launchplane.telling import Witness

REPLACES: Final = "launchplane.replaces"
BEFORE_SECONDS: Final = 3


class Restart(BaseModel, frozen=True):
    workers: int | None = Field(default=None, strict=True, gt=0)
    memory_mib: int | None = Field(default=None, strict=True, gt=ODOO_BASE_MIB, le=MAX_MEMORY_MIB)
    name: str = ""
    original: str = ""
    failure: str = ""
    before: LastHour | None = None

    def source(self, lane: LaneReading) -> RunningInstance | None:
        if not self.original:
            return lane.active
        parts = {part.container: part for part in lane.instances}
        parked = parts.get(f"{self.name}-parked")
        return parked.model_copy(update={"container": self.name}) if parked else parts.get(self.name)

    def sized(self, product: Product, old: Container) -> Product:
        if self.workers is None or self.memory_mib is None:
            return product
        size = WebSize(
            workers=self.workers, memory_mib=self.memory_mib, cpu_millis=configured_limit(old).cpu, database=product.database_limit
        )
        return product.model_copy(update={"sizing": size})


def replacement(old: Container, name: str, product: Product) -> RunOptions:
    config = old.attrs["Config"]
    run = product.run
    labels = old.labels | {REPLACES: old.attrs["Id"]}
    command: list[str] = config["Cmd"]
    if run.size_mark != old.labels.get(SIZE_LABEL) and run.size_mark:
        labels[SIZE_LABEL] = run.size_mark
        arguments = {
            arg.partition("=")[0]: arg for arg in run.command if arg.startswith(("--workers=", "--limit-memory-", "--db_maxconn="))
        }
        command = [arg for arg in command if arg.partition("=")[0] not in arguments] + list(arguments.values())
    return RunOptions(
        image=old.attrs["Image"],
        container=name,
        labels=labels,
        networks={key: [] for key in old.attrs["NetworkSettings"]["Networks"]},
        environment={entry.partition("=")[0]: entry.partition("=")[2] for entry in config["Env"]},
        volumes={mount["Name"]: mount["Destination"] for mount in old.attrs["Mounts"] if mount["RW"]},
        private_volume=labels.get(ODOO_PRIVATE_VOLUME),
        command=command,
        user=config["User"],
        entrypoint=config["Entrypoint"],
        limit=run.limit,
    )


def hour_before(web: Container) -> LastHour | None:
    with suppress(ContainerHostError, DockerException, OSError):
        return summarize(read_log(web, seconds=BEFORE_SECONDS), datetime.now(UTC)).last_hour
    return None


@dataclass(frozen=True)
class WebRestart:
    host: ContainerHost
    proxy: Proxy
    lane: LaneReading
    product: Product
    by: Witness

    def route_web(self, route: LaneRoute, name: str) -> LaneRoute:
        address = self.lane.web_address
        closed = name == BACK_SOON
        port = DEFAULT_HTTP_PORT if closed else self.product.port
        events = not closed and self.product.run.events
        if route.written != name:
            self.by.hold()
            if (
                self.proxy.edit(
                    address,
                    self.by.generation,
                    self.by.attempt,
                    route.installed,
                    name,
                    port,
                    events=events,
                    private=route.private,
                    bridge=route.bridge,
                )
                == LOST
            ):
                reason = "The website route changed. Reading it again."
                raise Waiting(reason)
        self.proxy.await_route(
            address, name, enabled=True, port=port, events=events, private=route.private, public_host=route.public_host
        )
        seen = self.proxy.read().route_of(address)
        if not is_loaded_as_written(seen) or seen.written != name or seen.installed_by.partition(" ")[0] != self.by.generation:
            reason = "The proxy has not confirmed the website route."
            raise Waiting(reason)
        self.by.observe_pause(closed, datetime.now(UTC))
        return seen

    def start_checked(self, web: Container, check: Check, limit: Limit | None = None) -> None:
        self.by.hold()
        if web.status != "running":
            web.start()
        result = Lanes(self.host, self.proxy).check_for_move(check, self.by, with_log=False)
        if isinstance(result, CheckRefused):
            raise ContainerHostRefused(result.report)
        if limit and self.host.observe_limit(web.attrs["Id"]) != limit:
            reason = "Docker did not confirm the web limits."
            raise ContainerHostRefused(reason)

    def replace_closed_web(
        self, old: Container, earlier: Check, web: Container | None, plan: Restart, save: Callable[[Restart], None]
    ) -> tuple[Restart, Container]:
        if not plan.failure:
            sized = plan.sized(self.product, old)
            try:
                if old.name == plan.name:
                    self.by.hold()
                    if old.status != "exited":
                        old.stop(timeout=30)
                    self.by.hold()
                    old.rename(f"{plan.name}-parked")
                    web = None
                if not web:
                    self.by.hold()
                    web = self.host.create(replacement(old, plan.name, sized))
                self.start_checked(web, sized.check(plan.name, events=sized.run.events), sized.run.limit if plan.workers else None)
            except (APIError, ContainerHostRefused) as error:
                self.by.tell("The new web container could not start or pass its check.", str(error))
                plan = plan.model_copy(update={"failure": "The replacement web container could not start or pass its check."})
                save(plan)
            else:
                return plan, web
        self.restore(old, plan, earlier)
        return plan, old

    def restore(self, old: Container, plan: Restart, earlier: Check) -> None:
        failed = self.host.find_container(plan.name)
        if failed and failed.id != old.id:
            if failed.labels.get(REPLACES) != plan.original:
                reason = "Another container took the website name. Check the production host."
                raise NeedsOperator(reason)
            self.by.hold()
            failed.remove(force=True)
        self.by.hold()
        old.reload()
        if old.name != plan.name:
            old.rename(plan.name)
            old.reload()
        self.start_checked(old, earlier)

    def prepare(self, active: RunningInstance, plan: Restart) -> Restart:
        if not is_loaded_as_written(self.lane.route) or active.other_image or not self.product.odoo:
            reason = "Restart needs an Odoo website with a confirmed route and build."
            raise Stopped(reason)
        original = self.host.client.containers.get(active.container)
        plan = plan.model_copy(update={"name": active.container, "original": original.id})
        sized = plan.sized(self.product, original)
        if (limit := sized.run.limit) and sized != self.product and limit.memory > configured_limit(original).memory:
            try:
                self.host.deployment_room(limit, self.by, first=False, replacing=original.id)
            except ContainerHostRefused as error:
                raise Stopped(str(error)) from error
        if active.state == InstanceState.RUNNING:
            Lanes(self.host, self.proxy).check_for_move(earlier_check(self.product, active), self.by, with_log=False)
        return plan.model_copy(update={"before": hour_before(original)})

    def run(self, plan: Restart, save: Callable[[Restart], None]) -> MaintenanceResult:
        address, route = self.lane.web_address, self.lane.route
        active = plan.source(self.lane)
        if not active:
            reason = "No web container was found for the restart."
            raise NeedsOperator(reason)
        if not plan.original:
            plan = self.prepare(active, plan)
            save(plan)
        name = plan.name
        own = route.installed_by.partition(" ")[0] == self.by.generation
        web = self.host.find_container(name)
        if web and web.id != plan.original and web.labels.get(REPLACES) != plan.original:
            reason = "Another container has the website name. Check the production host."
            raise NeedsOperator(reason)
        old = self.host.find_container(plan.original)
        if not own or route.in_maintenance:
            if not old or (not own and (route.written != name or not web or web.id != old.id)):
                reason = "The original website changed. Check the production host."
                raise NeedsOperator(reason)
            route = self.route_web(route, BACK_SOON)
            earlier = earlier_check(self.product, active, reopening=True)
            plan, web = self.replace_closed_web(old, earlier, web, plan, save)
        if not web:
            reason = "The website container is missing. Check the production host."
            raise NeedsOperator(reason)
        self.route_web(route, name)
        if old and old.id != web.id:
            self.by.hold()
            try:
                old.remove()
            except APIError as error:
                reason = "The website is serving. Use Restart to retry removing the stopped original."
                raise NeedsOperator(reason) from error
        return MaintenanceResult(
            product=self.lane.product,
            lane=self.lane.lane,
            web_address=address,
            in_maintenance=False,
            outcome=MaintenanceOutcome.WEB_PART_FAILED if plan.failure else MaintenanceOutcome.ENDED,
            error=f"{plan.failure} The original website is serving again." if plan.failure else None,
        )
