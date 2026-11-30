from unittest.mock import Mock

import pytest
from docker.errors import APIError

from launchplane import zfs_clone
from launchplane.container_host import ContainerHost
from launchplane.docker_answers import DATA_SET_LABEL, ContainerHostError, ContainerHostRefused
from launchplane.instance import DataSet
from launchplane.steps import CloneDataSet
from launchplane.storage import DATA, HELPER_IMAGE, Storage
from launchplane.zfs_clone import BIRTH, OWNER
from tests.pretend_host import GENERATION


class Scratch:
    def __init__(self) -> None:
        self.rows = {"pool/guest": ["-", "no", "none", "-", "-"]}
        self.changed: list[str] = []

    def run(self, program: str, verb: str, *args: str) -> str:
        if program == "clone-data":
            try:
                zfs_clone.clone(self.run, verb, *args)
            except ValueError as error:
                raise ContainerHostRefused(str(error)) from error
            return ""
        if program == "mkdir":
            return ""
        if verb == "list":
            return "\n".join("\t".join([name, *fields]) for name, fields in self.rows.items())
        self.changed.append(verb)
        name = args[-1]
        properties = dict(arg.split("=", 1) for arg in args if "=" in arg)
        if verb in {"clone", "create"}:
            self.rows[name] = [
                args[-2] if verb == "clone" else "-",
                "yes",
                properties["mountpoint"],
                properties[OWNER],
                properties.get(BIRTH, "-"),
            ]
        elif verb == "snapshot":
            self.rows[name] = ["-", "-", "-", "shop/testing", properties[BIRTH]]
        elif verb == "destroy":
            del self.rows[name]
        else:
            raise AssertionError(verb)
        return ""


def test_a_lost_snapshot_or_clone_reply_reuses_the_same_pair_and_proves_its_origin_and_mount() -> None:
    guest = Scratch()
    storage = Storage("pool/guest", guest.run)
    storage.volume_options("shop", "testing", "old", "database", fresh=True)
    copy = CloneDataSet("shop", "testing", "old", "new", GENERATION, ("database-vol", "file-vol"))
    snapshot = f"pool/guest/old@{GENERATION}"
    guest.run("zfs", "snapshot", "-o", f"{BIRTH}={GENERATION}", snapshot)
    storage.clone(copy)
    storage.clone(copy)
    assert guest.changed == ["create", "snapshot", "clone"]
    found = DataSet(
        product="shop", lane="testing", data_set="new", copy_of="old", generation=GENERATION, volumes=(), databases=(), networks=()
    )
    assert storage.ready(storage.inventory(), found)
    for origin, path in (("pool/guest/foreign@snap", str(DATA / "new")), (snapshot, "/other")):
        guest.rows["pool/guest/new"][:3] = [origin, "yes", path]
        assert not storage.ready(storage.inventory(), found)
        with pytest.raises(ContainerHostRefused):
            storage.clone(copy)
    assert guest.changed == ["create", "snapshot", "clone"]


def test_a_snapshot_name_collision_cannot_supply_a_clone() -> None:
    guest = Scratch()
    storage = Storage("pool/guest", guest.run)
    storage.volume_options("shop", "testing", "old", "database", fresh=True)
    guest.rows[f"pool/guest/old@{GENERATION}"] = ["-", "-", "-", "-", "-"]
    with pytest.raises(ContainerHostRefused, match="another operation"):
        storage.clone(CloneDataSet("shop", "testing", "old", "new", GENERATION, ("db",)))
    assert guest.changed == ["create"]


def test_a_promoted_clone_requires_its_birth_snapshot_to_belong_to_the_same_operation() -> None:
    guest = Scratch()
    storage = Storage("pool/guest", guest.run)
    storage.volume_options("shop", "testing", "old", "database", fresh=True)
    storage.clone(CloneDataSet("shop", "testing", "old", "new", GENERATION, ("db",)))
    found = DataSet(
        product="shop", lane="testing", data_set="new", copy_of="old", generation=GENERATION, volumes=(), databases=(), networks=()
    )
    snapshot = guest.rows.pop(f"pool/guest/old@{GENERATION}")
    guest.rows[f"pool/guest/new@{GENERATION}"] = snapshot
    guest.rows["pool/guest/new"][0] = "-"
    assert storage.ready(storage.inventory(), found)
    snapshot[-1] = "-"
    assert not storage.ready(storage.inventory(), found)


def test_a_source_database_waits_if_its_old_snapshot_cannot_be_stopped_and_leaves_other_helpers_alone() -> None:
    storage = Storage("pool/guest", Scratch().run)

    def helper(data_set: str) -> Mock:
        command = ["python3", "-c", "helper", "clone-data", storage.root, storage.name(data_set)]
        return Mock(attrs={"Config": {"Image": HELPER_IMAGE, "Cmd": command}})

    other, pending = helper("other"), helper("source")
    pending.remove.side_effect = APIError("storage helper removal is still pending")
    client = Mock()
    client.containers.list.return_value = [other, pending]
    host = ContainerHost(client, "scratch")
    host.storage = storage
    database = Mock(labels={DATA_SET_LABEL: "source"})
    with pytest.raises(ContainerHostError, match="Could not confirm"):
        host.start_set_up(database)
    other.remove.assert_not_called()
    database.start.assert_not_called()
