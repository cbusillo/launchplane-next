from collections import defaultdict
from dataclasses import replace

from launchplane.instance import (
    BACK_SOON,
    Conflicting,
    DataSet,
    DataSetDatabase,
    LoadedRoute,
    OnHost,
    ProxySeen,
    Reading,
    RunningBackgroundService,
    RunningInstance,
    WrittenRoute,
    lane_at_address,
)

type Owners = dict[tuple[str, str, str], int]


def part_generations(parts: OnHost) -> set[str]:
    generations = {
        part.generation
        for part in (*parts.instances, *parts.background_services, *parts.data_sets)
        if isinstance(part.generation, str)
    }
    generations.update(stamp for data in parts.data_sets for stamp in data.other_generations if stamp is not None)
    return generations


def host_generations(reading: Reading) -> set[str]:
    generations = part_generations(reading.parts)
    for route in reading.proxy.written.values():
        if isinstance(route, WrittenRoute) and route.by:
            generations.add(route.by.partition(" ")[0])
    return generations


def owner(owners: Owners, product: str, lane: str | None, generation: object) -> int | None:
    return owners.get((product, lane, generation)) if lane is not None and isinstance(generation, str) else None


def part_owner(owners: Owners, part: RunningInstance | RunningBackgroundService | DataSet) -> int | None:
    product_id = owner(owners, part.product, part.lane, part.generation)
    if isinstance(part, DataSet) and any(
        owner(owners, part.product, part.lane, gen) != product_id for gen in part.other_generations
    ):
        return None
    return product_id


def route_owners(reading: Reading, owners: Owners) -> dict[str, int | None]:
    instances = {part.container: part for part in reading.parts.instances}
    found: dict[str, int | None] = {}
    for address in reading.proxy.written.keys() | reading.proxy.loaded.keys():
        if not (lane := lane_at_address(address)):
            continue
        route = reading.proxy.route_of(address)
        if isinstance(route.file, WrittenRoute) and route.file.by:
            found[address] = owner(owners, *lane, route.file.by.partition(" ")[0])
            continue
        targets: set[int | None] = set()
        for name in route.names:
            part = instances.get(name)
            if part is not None and (part.product, part.lane) == lane:
                targets.add(owner(owners, *lane, part.generation))
        found[address] = targets.pop() if len(targets) == 1 else None
    return found


def lane_owners(reading: Reading, owners: Owners) -> dict[tuple[str, str], int | None]:
    claimed: dict[tuple[str, str], set[int | None]] = defaultdict(set)
    parts = reading.parts
    for part in (*parts.instances, *parts.background_services, *parts.data_sets):
        if part.lane is not None:
            claimed[part.product, part.lane].add(part_owner(owners, part))
    for address, product_id in route_owners(reading, owners).items():
        if lane := lane_at_address(address):
            claimed[lane].add(product_id)
    return {lane: ids.pop() if len(ids) == 1 else None for lane, ids in claimed.items()}


def select_products(reading: Reading, owners: Owners) -> Reading:
    parts = scoped_host(reading.parts, owners)
    addresses = {address for address, product_id in route_owners(reading, owners).items() if product_id is not None}
    containers = {BACK_SOON, *(part.container for part in parts.instances)}
    proxy = scoped_proxy(reading.proxy, addresses, containers)
    failures = {address: error for address, error in reading.web_address_failures.items() if address in addresses}
    return Reading(reading.read_at, proxy, parts, failures)


def scoped_host(host: OnHost, owners: Owners) -> OnHost:
    def visible(part: RunningInstance | RunningBackgroundService | DataSet) -> bool:
        return part_owner(owners, part) is not None

    instances = [part for part in host.instances if visible(part)]
    other_instances = {part.container for part in host.instances if not visible(part)}
    background = [
        part.model_copy(update={"instance": "another instance"}) if part.instance in other_instances else part
        for part in host.background_services
        if visible(part)
    ]
    data_sets = [part for part in host.data_sets if visible(part)]
    hidden = [data for data in host.data_sets if not visible(data)]
    other_sets = {data.data_set for data in hidden}
    data_sets = [
        data.model_copy(update={"copy_of": "another product's data set"}) if data.copy_of in other_sets else data
        for data in data_sets
    ]
    volumes = {v for data in hidden for v in (*data.volumes, *data.files)} - {
        v for data in data_sets for v in (*data.volumes, *data.files)
    }
    databases = [db for data in data_sets for db in data.databases]
    networks = {network for part in (*instances, *background, *databases) for network in part.networks}
    networks.update(network.name for data in data_sets for network in data.networks)
    crossed: set[str] = networks.intersection(network.name for data in hidden for network in data.networks)
    aliases: dict[str, str] = {
        name: f"another product's network {number}" for number, name in enumerate(sorted(crossed, key=str), 1)
    }
    return OnHost(
        [scoped_connections(part, aliases, volumes, other_sets) for part in instances],
        [scoped_connections(part, aliases, volumes, other_sets) for part in background],
        [
            data.model_copy(
                update={
                    "databases": tuple(scoped_connections(db, aliases, volumes, other_sets) for db in data.databases),
                    "storage_error": "Could not verify the data set storage." if data.storage_error else None,
                }
            )
            for data in data_sets
        ],
        [net.model_copy(update={"name": aliases.get(net.name, net.name)}) for net in host.networks if net.name in networks],
    )


def scoped_connections[T: (RunningInstance, RunningBackgroundService, DataSetDatabase)](
    part: T, networks: dict[str, str], volumes: set[str], other_sets: set[str]
) -> T:
    mounts = tuple(
        mount.model_copy(update={"source": "another product's volume"}) if mount.source in volumes else mount
        for mount in part.mounts
    )
    updated = part.model_copy(update={"networks": tuple(networks.get(name, name) for name in part.networks), "mounts": mounts})
    if isinstance(part, (RunningInstance, RunningBackgroundService)) and part.data_set in other_sets:
        return updated.model_copy(update={"data_set": "another product's data set"})
    return updated


def scoped_proxy(proxy: ProxySeen, addresses: set[str], containers: set[str]) -> ProxySeen:
    def visible_target(route: LoadedRoute) -> LoadedRoute:
        return route if route.container in containers else replace(route, container="another instance", router="another router")

    loaded = {
        address: replace(route, seen=tuple(visible_target(target) for target in route.seen))
        if isinstance(route, Conflicting)
        else visible_target(route)
        for address, route in proxy.loaded.items()
        if address in addresses
    }
    written = {
        address: replace(route, container="another instance", text="")
        if isinstance(route, WrittenRoute) and route.container not in containers
        else route
        for address, route in proxy.written.items()
        if address in addresses
    }
    return replace(proxy, loaded=loaded, written=written)
