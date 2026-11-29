"""Run on the control guest with the installed service's Docker connection."""

import secrets

from docker.types import Mount

from launchplane.container_host import ContainerHost
from launchplane.instance import DataSet, new_generation
from launchplane.steps import CloneDataSet


def prove() -> None:
    host = ContainerHost.from_environment()
    storage = host.lane_storage()
    visible = storage.run("zfs", "list", "-H", "-o", "name").splitlines()
    assert storage.root in visible
    assert all(
        name == storage.root or name.startswith(storage.root + "/") or storage.root.startswith(name + "/") for name in visible
    )

    def site(data_set: str, command: list[str], *, writable: bool = False) -> str:
        return (
            host.client.containers.run(
                "busybox:1.37",
                command,
                network_mode="none",
                read_only=True,
                cap_drop=["ALL"],
                remove=True,
                mounts=[Mount("/site", str(storage.directory(data_set)), type="bind", read_only=not writable)],
            )
            .decode()
            .strip()
        )

    source = DataSet(product="storage-watch", lane="testing", data_set=secrets.token_hex(6), networks=(), volumes=(), databases=())
    copies = [source]
    try:
        for part in ("database", "files"):
            storage.volume_options(source.product, "testing", source.data_set, part, fresh=True)
            site(source.data_set, ["sh", "-c", f"echo original > /site/{part}/sample"], writable=True)
        for _ in range(3):
            previous = copies[-1]
            name, generation = secrets.token_hex(6), new_generation()
            clone = source.model_copy(update={"data_set": name, "copy_of": previous.data_set, "generation": generation})
            copies.append(clone)
            storage.clone(CloneDataSet(source.product, "testing", previous.data_set, name, generation, ()))
        for part in ("database", "files"):
            assert site(copies[-1].data_set, ["cat", f"/site/{part}/sample"]) == "original"
            site(copies[-1].data_set, ["sh", "-c", f"echo changed > /site/{part}/sample"], writable=True)
            assert site(source.data_set, ["cat", f"/site/{part}/sample"]) == "original"
        storage.remove(copies[1])
        inventory = storage.inventory()
        assert storage.name(copies[1].data_set) not in inventory
        assert all(storage.ready(inventory, survivor) for survivor in (source, *copies[2:]))
    finally:
        for item in reversed(copies):
            storage.remove(item)


if __name__ == "__main__":
    prove()
