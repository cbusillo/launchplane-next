from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final

from docker.errors import APIError
from docker.models.containers import Container
from pydantic import BaseModel, Field

from launchplane.act import Lanes, NeedsOperator, Stopped, Waiting
from launchplane.container_host import ContainerHost, RunOptions
from launchplane.docker_answers import ODOO_PRIVATE_VOLUME, ContainerHostRefused
from launchplane.docker_sizing import configured_limit
from launchplane.gate import LOST
from launchplane.instance import BACK_SOON, DEFAULT_HTTP_PORT, LaneReading, LaneRoute
from launchplane.judge import is_loaded_as_written
from launchplane.product import Product
from launchplane.proxy import TraefikProxy
from launchplane.sizing import ODOO_BASE_MIB, SIZE_LABEL, WebSize
from launchplane.steps import CheckRefused, MaintenanceOutcome, MaintenanceResult
from launchplane.telling import Witness

REPLACES: Final = "launchplane.replaces"


class Restart(BaseModel, frozen=True):
    workers: int | None = Field(default=None, strict=True, gt=0)
    memory_mib: int | None = Field(default=None, strict=True, gt=ODOO_BASE_MIB, le=1_048_576)
    name: str = ""
    original: str = ""
    failure: str = ""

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


def route_web(proxy: TraefikProxy, address: str, route: LaneRoute, name: str, product: Product, by: Witness) -> LaneRoute:
    closed = name == BACK_SOON
    port = DEFAULT_HTTP_PORT if closed else product.port
    events = not closed and product.run.events
    if route.written != name:
        by.hold()
        if (
            proxy.edit(
                address,
                by.generation,
                by.attempt,
                route.installed,
                name,
                port,
                events=events,
                private=route.private,
                bridge=route.bridge,
            )
            == LOST
        ):
            raise Waiting("The website route changed. Reading it again.")
    proxy.await_route(address, name, enabled=True, port=port, events=events, private=route.private, public_host=route.public_host)
    seen = proxy.read().route_of(address)
    if not is_loaded_as_written(seen) or seen.written != name or seen.installed_by.partition(" ")[0] != by.generation:
        raise Waiting("The proxy has not confirmed the website route.")
    by.observe_pause(closed, datetime.now(UTC))
    return seen


def start_checked(host: ContainerHost, proxy: TraefikProxy, web: Container, product: Product, by: Witness) -> None:
    by.hold()
    if web.status != "running":
        web.start()
    check = product.check(web.attrs["Name"].removeprefix("/"), events=product.run.events)
    result = Lanes(host, proxy).check(check, with_log=False)
    if isinstance(result, CheckRefused):
        raise ContainerHostRefused(result.report)
    if product.run.limit and host.observe_limit(web.attrs["Id"]) != product.run.limit:
        raise ContainerHostRefused("Docker did not confirm the web limits.")


def replace_closed_web(
    host: ContainerHost,
    proxy: TraefikProxy,
    old: Container,
    web: Container | None,
    product: Product,
    plan: Restart,
    save: Callable[[Restart], None],
    by: Witness,
) -> tuple[Restart, Container]:
    if not plan.failure:
        sized = plan.sized(product, old)
        try:
            if old.name == plan.name:
                by.hold()
                if old.status != "exited":
                    old.stop(timeout=30)
                by.hold()
                old.rename(f"{plan.name}-parked")
                web = None
            if not web:
                by.hold()
                web = host.create(replacement(old, plan.name, sized))
            start_checked(host, proxy, web, sized, by)
            return plan, web
        except (APIError, ContainerHostRefused) as error:
            by.tell("The new web container could not start or pass its check.", str(error))
            plan = plan.model_copy(update={"failure": "The replacement web container could not start or pass its check."})
            save(plan)
    failed = host.find_container(plan.name)
    if failed and failed.id != old.id:
        if failed.labels.get(REPLACES) != plan.original:
            raise NeedsOperator("Another container took the website name. Check the production host.")
        by.hold()
        failed.remove(force=True)
    by.hold()
    old.reload()
    if old.name != plan.name:
        old.rename(plan.name)
        old.reload()
    start_checked(host, proxy, old, product, by)
    return plan, old


def restart_web(
    host: ContainerHost,
    proxy: TraefikProxy,
    lane: LaneReading,
    product: Product,
    plan: Restart,
    save: Callable[[Restart], None],
    by: Witness,
) -> MaintenanceResult:
    address, route = lane.web_address, lane.route
    if not plan.original:
        active = lane.active
        if not active or not is_loaded_as_written(route) or active.other_image or not product.odoo:
            raise Stopped("Restart needs an Odoo website with a confirmed route and build.")
        original = host.client.containers.get(active.container)
        plan = plan.model_copy(update={"name": active.container, "original": original.id})
        sized = plan.sized(product, original)
        if (limit := sized.run.limit) and sized != product and limit.memory > configured_limit(original).memory:
            try:
                host.deployment_room(limit, by, first=False, replacing=original.id)
            except ContainerHostRefused as error:
                raise Stopped(str(error)) from error
        save(plan)
    name = plan.name
    own = route.installed_by.partition(" ")[0] == by.generation
    web = host.find_container(name)
    if web and web.id != plan.original and web.labels.get(REPLACES) != plan.original:
        raise NeedsOperator("Another container has the website name. Check the production host.")
    old = host.find_container(plan.original)
    if not own or route.in_maintenance:
        if not old or (not own and (route.written != name or not web or web.id != old.id)):
            raise NeedsOperator("The original website changed. Check the production host.")
        route = route_web(proxy, address, route, BACK_SOON, product, by)
        plan, web = replace_closed_web(host, proxy, old, web, product, plan, save, by)
    if not web:
        raise NeedsOperator("The website container is missing. Check the production host.")
    route_web(proxy, address, route, name, product, by)
    if old and old.id != web.id:
        by.hold()
        old.remove()
    return MaintenanceResult(
        product=lane.product,
        lane=lane.lane,
        web_address=address,
        in_maintenance=False,
        outcome=MaintenanceOutcome.WEB_PART_FAILED if plan.failure else MaintenanceOutcome.ENDED,
        error=f"{plan.failure} The original website is serving again." if plan.failure else None,
    )
