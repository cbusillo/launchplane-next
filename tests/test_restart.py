from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import Mock

import pytest
from docker.errors import APIError

from launchplane.act import NeedsOperator, Stopped
from launchplane.container_host import RunOptions
from launchplane.docker_answers import GENERATION_LABEL, ODOO_PRIVATE_VOLUME, CommandResult, ContainerHostRefused
from launchplane.instance import BACK_SOON, LaneReading, web_address_of
from launchplane.odoo import SERVER
from launchplane.proxy import CheckFailed, kind_check_failure
from launchplane.record import Interrupted
from launchplane.restart import Restart, WebRestart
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
        self.host = Mock()
        self.host.run_in.return_value = CommandResult(0, "")
        self.host.client.containers.get.side_effect = self.find
        self.host.find_container.side_effect = self.find
        self.host.create.side_effect = self.create
        self.host.observe_limit.return_value = Limit(1500, 3072 * MIB)
        self.by = Witness(generation=GENERATION, attempt=1)
        self.original = self.part("original", {GENERATION_LABEL: EARLIER, ODOO_PRIVATE_VOLUME: "private"})
        self.original.status = "running"
        self.parts = [self.original]

    def part(self, identity: str, labels: dict[str, str]) -> Mock:
        item = Mock(id=identity, status="created", labels=labels)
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
        item.logs.side_effect = lambda **_kw: BytesIO(b"")  # pyright: ignore[reportUnknownLambdaType]
        return item

    def find(self, name: str) -> Mock | None:
        return next((part for part in self.parts if name in {part.name, part.id}), None)

    def create(self, options: RunOptions) -> Mock:
        assert self.proxy.loaded_to(ADDRESS) == BACK_SOON
        assert self.original.status == "exited"
        assert not self.find(NAME)
        created = self.part("replacement", options.labels)
        self.parts.append(created)
        return created

    def restart(self) -> MaintenanceResult:
        lane = LaneReading("site", "production", self.proxy.read().route_of(ADDRESS), instances=(OLD_ON_D1,))
        return WebRestart(self.host, self.proxy, lane, self.product, self.by).run(self.plan, self.save)

    def save(self, plan: Restart) -> None:
        self.plan = plan


def test_resize_keeps_the_image_login_mounts_and_networks_but_uses_the_chosen_workers() -> None:
    site = Website()
    assert site.restart().outcome == MaintenanceOutcome.ENDED
    options: RunOptions = site.host.create.call_args.args[0]
    assert options.container == NAME
    assert options.image == "exact-image"
    assert options.labels[GENERATION_LABEL] == EARLIER
    assert options.environment == {"PGUSER": "web"}
    assert options.volumes == {"files": "/data"}
    assert options.private_volume == "private"
    assert set(options.networks) == {"internal", "internet"}
    assert options.command
    assert "--workers=4" in options.command
    assert "--workers=1" not in options.command
    assert "--keep" in options.command
    assert options.limit == Limit(1500, 3072 * MIB)
    applied = Size.from_mark(options.labels[SIZE_LABEL])
    assert applied
    assert applied.parts(database=True) == (options.limit, site.product.database_limit)
    assert site.proxy.loaded_to(ADDRESS) == NAME
    assert site.original not in site.parts
    site.host.deployment_room.assert_called_once_with(Limit(1500, 3072 * MIB), site.by, first=False, replacing=site.original.id)


def test_a_resized_site_still_starts_through_its_own_start_command() -> None:
    site = Website()
    serving = [*site.product.model_copy(update={"sizing": None}).run.command]
    start = serving[: serving.index(SERVER) + 1]
    site.original.attrs["Config"]["Cmd"] = serving
    assert site.restart().outcome == MaintenanceOutcome.ENDED
    options: RunOptions = site.host.create.call_args.args[0]
    assert options.command
    assert len(start) > 1
    assert options.command[: len(start)] == start
    assert "--workers=4" in options.command[len(start) :]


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
    assert site.proxy.loaded_to(ADDRESS) == NAME
    assert site.parts == [site.find(NAME)]
    assert site.original not in site.parts


def test_the_restart_keeps_the_numbers_from_the_log_it_replaces() -> None:
    site = Website()
    line = b' 2026-12-26 10:00:00,000 1 INFO shop odoo.http.server: - "GET /customer HTTP/1.1" 200 1 2 2.0 1.0 rw'
    site.original.logs.side_effect = lambda **_kw: BytesIO(  # pyright: ignore[reportUnknownLambdaType]
        datetime.now(UTC).isoformat().encode() + line
    )
    assert site.restart().outcome == MaintenanceOutcome.ENDED
    assert site.plan.before
    assert site.plan.before.traffic.slow == 1
    assert Restart.model_validate(site.plan.model_dump(mode="json")) == site.plan
    assert "customer" not in site.plan.model_dump_json()


def test_an_unreadable_log_never_stops_a_restart() -> None:
    site = Website()
    site.original.logs.side_effect = APIError("No log.")
    assert site.restart().outcome == MaintenanceOutcome.ENDED
    assert site.plan.before is None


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
    assert result.outcome == MaintenanceOutcome.WEB_PART_FAILED
    assert result.error
    assert site.proxy.loaded_to(ADDRESS) == NAME
    assert site.parts == [site.original]
    assert site.original.status == "running"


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
    assert site.proxy.loaded_to(ADDRESS) == NAME
    assert site.find(NAME) is site.original
    site.host.create.assert_called_once()


def test_an_unreadable_memory_limit_cannot_hold_the_original_behind_back_soon() -> None:
    site = Website()
    site.host.observe_limit.return_value = None
    assert site.restart().outcome == MaintenanceOutcome.WEB_PART_FAILED
    assert site.proxy.loaded_to(ADDRESS) == NAME
    assert site.original.status == "running"
    site.plan, site.by = Restart(), Witness(generation=EARLIER, attempt=2)
    assert site.restart().outcome == MaintenanceOutcome.ENDED


def test_the_same_existing_odoo_problem_does_not_block_the_original_website() -> None:
    site = Website()
    site.host.run_in.return_value = CommandResult(1, "One attachment is missing.")

    def same_problem(container: str, _path: str, command: tuple[str, ...], _port: int, **_kwargs: object) -> None:
        if command:
            raise CheckFailed(kind_check_failure(container, "One attachment is missing."))

    site.proxy.ports[NAME] = site.product.port
    site.proxy.check_instance = Mock(side_effect=same_problem)
    assert site.restart().outcome == MaintenanceOutcome.WEB_PART_FAILED
    assert site.proxy.loaded_to(ADDRESS) == NAME
    assert site.find(NAME) is site.original


def test_a_refused_cleanup_retries_without_closing_the_new_website() -> None:
    site = Website()
    site.original.remove.side_effect = APIError("Conflict")
    with pytest.raises(NeedsOperator, match="serving"):
        site.restart()
    assert site.proxy.loaded_to(ADDRESS) == NAME
    site.original.remove.side_effect = lambda: site.parts.remove(site.original)
    site.by.attempt += 1
    assert site.restart().outcome == MaintenanceOutcome.ENDED
    site.host.create.assert_called_once()
