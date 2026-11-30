from dataclasses import replace

from launchplane.instance import (
    BACK_SOON,
    Conflicting,
    DataSetDatabase,
    LoadedRoute,
    OnHost,
    ProxySeen,
    Reading,
    RunningBackgroundService,
    RunningInstance,
    WrittenRoute,
    web_address_of,
)


def select_products(reading: Reading, products: set[str]) -> Reading:
    parts = scoped_host(reading.parts, products)
    addresses = {web_address_of(product, lane) for product, lane in reading.lanes() if product in products}
    containers = {BACK_SOON, *(part.container for part in parts.instances)}
    proxy = scoped_proxy(reading.proxy, addresses, containers)
    failures = {address: error for address, error in reading.web_address_failures.items() if address in addresses}
    return Reading(reading.read_at, proxy, parts, failures)


def scoped_host(host: OnHost, products: set[str]) -> OnHost:
    instances = [part for part in host.instances if part.product in products]
    other_instances = {part.container for part in host.instances if part.product not in products}
    background = [
        part.model_copy(update={"instance": "another instance"}) if part.instance in other_instances else part
        for part in host.background_services
        if part.product in products
    ]
    data_sets = [part for part in host.data_sets if part.product in products]
    hidden = [data for data in host.data_sets if data.product not in products]
    other_sets = {data.data_set for data in hidden} - {data.data_set for data in data_sets}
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
        [scoped_connections(part, aliases, volumes) for part in instances],
        [scoped_connections(part, aliases, volumes) for part in background],
        [
            data.model_copy(update={"databases": tuple(scoped_connections(db, aliases, volumes) for db in data.databases)})
            for data in data_sets
        ],
        [net.model_copy(update={"name": aliases.get(net.name, net.name)}) for net in host.networks if net.name in networks],
    )


def scoped_connections[T: (RunningInstance, RunningBackgroundService, DataSetDatabase)](
    part: T, networks: dict[str, str], volumes: set[str]
) -> T:
    mounts = tuple(
        mount.model_copy(update={"source": "another product's volume"}) if mount.source in volumes else mount
        for mount in part.mounts
    )
    return part.model_copy(update={"networks": tuple(networks.get(name, name) for name in part.networks), "mounts": mounts})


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
