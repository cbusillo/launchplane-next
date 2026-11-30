import sys
from dataclasses import dataclass

from docker.types import Mount

from launchplane.container_host import ContainerHost
from launchplane.instance import DataSet
from launchplane.steps import CloneDataSet


@dataclass
class StorageWatch:
    host: ContainerHost
    source: DataSet
    ancestor: DataSet
    parent: DataSet
    child: DataSet

    def bind_volumes(self, pair: DataSet) -> None:
        assert isinstance(pair.generation, str)
        for files in (False, True):
            self.host.create_data_set_volume(
                pair.product, "testing", pair.data_set, files, pair.copy_of, pair.generation, release_copy=True
            )

    def expose_ancestors(self) -> None:
        self.bind_volumes(self.ancestor)
        self.bind_volumes(self.parent)

    def site(self, pair: DataSet, command: list[str], *, writable: bool = False) -> bytes:
        path = str(self.host.lane_storage().directory(pair.data_set))
        return self.host.client.containers.run(
            "busybox:1.37",
            command,
            network_mode="none",
            read_only=True,
            cap_drop=["ALL"],
            remove=True,
            mounts=[Mount("/site", path, type="bind", read_only=not writable)],
        )

    def prepare(self) -> None:
        storage = self.host.lane_storage()
        visible = storage.run("zfs", "list", "-H", "-o", "name").splitlines()
        assert storage.root in visible
        assert all(
            name == storage.root or name.startswith(storage.root + "/") or storage.root.startswith(name + "/") for name in visible
        )
        source = self.source
        for part in ("database", "files"):
            storage.volume_options(source.product, "testing", source.data_set, part, fresh=True)
            self.site(source, ["sh", "-c", f"echo original > /site/{part}/sample"], writable=True)
        for copy in (self.ancestor, self.parent, self.child):
            assert isinstance(copy.generation, str) and copy.copy_of is not None
            storage.clone(CloneDataSet(source.product, "testing", copy.copy_of, copy.data_set, copy.generation, ()))
        for part in ("database", "files"):
            assert self.site(self.child, ["cat", f"/site/{part}/sample"]) == b"original\n"
            self.site(self.child, ["sh", "-c", f"echo changed > /site/{part}/sample"], writable=True)
            assert self.site(source, ["cat", f"/site/{part}/sample"]) == b"original\n"
        self.bind_volumes(self.child)
        child = self.child.data_set
        assert isinstance(self.child.generation, str)
        self.host.create_data_set_network(source.product, "testing", child, self.child.generation)
        [found] = [pair for pair in self.host.read((source.product, "testing")).data_sets if pair.data_set == child]
        [network], [volume] = found.networks, found.volumes
        self.host.create_database(source.product, "testing", child, network.name, volume, "postgres:18-alpine")
        print(child)  # noqa: T201

    def check(self) -> None:
        storage = self.host.lane_storage()
        inventory = storage.inventory()
        assert storage.name(self.ancestor.data_set) not in inventory
        assert all(storage.ready(inventory, pair) for pair in (self.source, self.parent, self.child))
        for part in ("database", "files"):
            assert self.site(self.source, ["cat", f"/site/{part}/sample"]) == b"original\n"
            assert self.site(self.child, ["cat", f"/site/{part}/sample"]) == b"changed\n"

    def clean(self) -> None:
        for pair in (self.child, self.parent, self.ancestor, self.source):
            discovered = self.host.read((pair.product, "testing")).data_sets
            found = next((item for item in discovered if item.data_set == pair.data_set), pair)
            self.host.delete_data_set(found)


def watch(product: str, generations: list[str]) -> StorageWatch:
    pairs: list[DataSet] = []
    births: list[str | None] = [None, *generations]
    for number, generation in enumerate(births):
        pairs.append(
            DataSet(
                product=product,
                lane="testing",
                data_set=f"{product}-{number}",
                networks=(),
                volumes=(),
                databases=(),
                copy_of=pairs[-1].data_set if pairs else None,
                generation=generation,
            )
        )
    source, ancestor, parent, child = pairs
    return StorageWatch(ContainerHost.from_environment(), source, ancestor, parent, child)


if __name__ == "__main__":
    fixture = watch(sys.argv[2], sys.argv[3:])
    {"prepare": fixture.prepare, "expose": fixture.expose_ancestors, "check": fixture.check, "clean": fixture.clean}[sys.argv[1]]()
