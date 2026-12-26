from typing import cast
from unittest.mock import Mock

import pytest
from docker.models.containers import Container

from launchplane.act import Stopped
from launchplane.container_host import ContainerHost, RunOptions
from launchplane.docker_answers import GENERATION_LABEL, ODOO_PRIVATE_VOLUME, ContainerHostRefused
from launchplane.instance import BACK_SOON, LaneReading, web_address_of
from launchplane.proxy import TraefikProxy
from launchplane.record import Interrupted
from launchplane.restart import Restart, restart_web
from launchplane.sizing import MIB, SIZE_LABEL, Limit, Size
from launchplane.steps import MaintenanceOutcome, MaintenanceResult
from launchplane.telling import Witness
from tests.odoo_product import first_start_product
from tests.pretend_host import EARLIER, GENERATION, OLD_ON_D1, Given

ADDRESS = web_address_of("site", "production")
NAME = OLD_ON_D1.container


class Website:
    def __init__(self) -> None:
        self.product = first_start_product().with_lane_size({"sizing": {"memory_mib": 2048, "cpu_millis": 2000}})
        self.proxy = Given().proxy()
        self.proxy.route(ADDRESS, NAME, "site.example.invalid")
        self.plan = Restart(workers=4, memory_mib=3072)
        self.host = Mock(spec=ContainerHost, client=Mock())
        self.host.client.containers.get.side_effect = self.find
        self.host.find_container.side_effect = self.find
        self.host.create.side_effect = self.create
        self.host.observe_limit.return_value = Limit(1500, 3072 * MIB)
        self.by = Witness(generation=GENERATION, attempt=1)
        self.original = self.part("original", {GENERATION_LABEL: EARLIER, ODOO_PRIVATE_VOLUME: "private"})
        self.original.status = "running"
        self.parts = [self.original]

    def part(self, identity: str, labels: dict[str, str]) -> Mock:
        item = Mock(spec=Container, id=identity, status="created", labels=labels)
        item.name = NAME
        item.attrs = {
            "Id": identity,
            "Name": "/" + NAME,
            "Image": "exact-image",
            "Config": {"Env": ["PGUSER=web"], "User": "web", "Cmd": ["odoo", "--workers=1", "--keep"], "Entrypoint": []},
            "NetworkSettings": {"Networks": {"internal": {}, "internet": {}}},
            "Mounts": [{"Name": "files", "Destination": "/data", "RW": True}],
            "HostConfig": {"NanoCpus": 1_500_000_000},
        }

        def rename(name: str) -> None:
            item.name = name

        def remove(**_kw: object) -> None:
            self.parts.remove(item)

        def stop(**_kw: object) -> None:
            assert self.proxy.loaded_to(ADDRESS) == BACK_SOON
            item.status = "exited"

        def start() -> None:
            item.status = "running"

        item.rename.side_effect = rename
        item.remove.side_effect = remove
        item.stop.side_effect = stop
        item.start.side_effect = start
        return item

    def find(self, name: str) -> Mock | None:
        return next((part for part in self.parts if name in {part.name, part.id}), None)

    def create(self, options: RunOptions) -> Mock:
        assert self.proxy.loaded_to(ADDRESS) == BACK_SOON
        assert self.original.status == "exited" and not self.find(NAME)
        created = self.part("replacement", options.labels)
        self.parts.append(created)
        return created

    def restart(self) -> MaintenanceResult:
        lane = LaneReading("site", "production", self.proxy.read().route_of(ADDRESS), instances=(OLD_ON_D1,))
        return restart_web(self.host, cast(TraefikProxy, self.proxy), lane, self.product, self.plan, self.save, self.by)

    def save(self, plan: Restart) -> None:
        self.plan = plan


def test_resize_keeps_the_image_login_mounts_and_networks_but_uses_the_chosen_workers() -> None:
    site = Website()
    assert site.restart().outcome == MaintenanceOutcome.ENDED
    options: RunOptions = site.host.create.call_args.args[0]
    assert options.container == NAME and options.image == "exact-image"
    assert options.labels[GENERATION_LABEL] == EARLIER
    assert options.environment == {"PGUSER": "web"}
    assert options.volumes == {"files": "/data"} and options.private_volume == "private"
    assert set(options.networks) == {"internal", "internet"}
    assert (
        options.command and "--workers=4" in options.command and "--workers=1" not in options.command and "--keep" in options.command
    )
    assert options.limit == Limit(1500, 3072 * MIB)
    applied = Size.from_mark(options.labels[SIZE_LABEL])
    assert applied and applied.parts(database=True) == (options.limit, site.product.database_limit)
    assert site.proxy.loaded_to(ADDRESS) == NAME and site.original not in site.parts
    site.host.deployment_room.assert_called_once_with(options.limit, site.by, first=False, replacing=site.original.id)


@pytest.mark.parametrize("interruption", ["parked", "created", "late start", "opened"])
def test_an_interruption_finishes_the_one_replacement(interruption: str) -> None:
    site = Website()
    site.plan = Restart()
    site.host.observe_limit.return_value = site.product.run.limit

    def interrupt(*_args: object) -> None:
        raise Interrupted

    def interrupted_creation(options: RunOptions) -> None:
        site.create(options)
        interrupt()

    if interruption == "parked":
        site.host.create.side_effect = interrupt
    elif interruption == "created":
        site.host.create.side_effect = interrupted_creation
    elif interruption == "late start":
        site.proxy.while_checking = lambda _name: interrupt()
    else:
        site.original.remove.side_effect = interrupt
    with pytest.raises(Interrupted):
        site.restart()
    site.by.attempt += 1
    site.original.remove.side_effect = lambda: site.parts.remove(site.original)
    site.host.create.side_effect = site.create
    site.proxy.while_checking = lambda _name: None
    before = site.find(NAME)
    assert site.restart().outcome == MaintenanceOutcome.ENDED
    if before:
        assert site.find(NAME) is before
    assert site.proxy.loaded_to(ADDRESS) == NAME and site.parts == [site.find(NAME)]
    assert site.original not in site.parts


def test_a_shortage_leaves_the_website_open() -> None:
    site = Website()
    site.host.deployment_room.side_effect = ContainerHostRefused("No room.")
    with pytest.raises(Stopped):
        site.restart()
    site.original.stop.assert_not_called()
    assert site.proxy.loaded_to(ADDRESS) == NAME


def test_unconfirmed_limits_return_the_original_before_reopening() -> None:
    site = Website()
    site.host.observe_limit.side_effect = [None, site.product.run.limit]
    result = site.restart()
    assert result.outcome == MaintenanceOutcome.WEB_PART_FAILED and result.error
    assert site.proxy.loaded_to(ADDRESS) == NAME
    assert site.parts == [site.original] and site.original.status == "running"


def test_a_second_failed_check_leaves_back_soon_and_restart_rechecks_the_original() -> None:
    site = Website()
    site.proxy.failing.add(NAME)
    with pytest.raises(ContainerHostRefused):
        site.restart()
    assert site.proxy.loaded_to(ADDRESS) == BACK_SOON
    assert site.parts == [site.original]
    site.proxy.failing.clear()
    site.host.observe_limit.return_value = site.product.run.limit
    assert site.restart().outcome == MaintenanceOutcome.WEB_PART_FAILED
    assert site.proxy.loaded_to(ADDRESS) == NAME and site.find(NAME) is site.original
    site.host.create.assert_called_once()
