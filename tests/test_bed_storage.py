import os
import secrets
import shlex

from launchplane.instance import DataSet, new_generation
from launchplane.steps import CloneDataSet
from launchplane.storage import DATA, Storage
from tests.bed import needs_test_bed, on_scratch

pytestmark = needs_test_bed


def test_a_writable_clone_keeps_both_original_directories_intact_and_outlives_a_pruned_ancestor() -> None:
    storage = Storage(os.environ["LAUNCHPLANE_STORAGE_DATASET"], lambda *args: on_scratch(shlex.join(args)))
    source = DataSet(product="storage-watch", lane="testing", data_set=secrets.token_hex(6), networks=(), volumes=(), databases=())
    copies = [source]
    try:
        for part in ("database", "files"):
            storage.volume_options(source.product, "testing", source.data_set, part, fresh=True)
            on_scratch(f"echo original > {DATA}/{source.data_set}/{part}/sample")
        for _ in range(3):
            previous = copies[-1]
            name, generation = secrets.token_hex(6), new_generation()
            clone = source.model_copy(update={"data_set": name, "copy_of": previous.data_set, "generation": generation})
            copies.append(clone)
            storage.clone(CloneDataSet(source.product, "testing", previous.data_set, name, generation, ()))
        for part in ("database", "files"):
            assert on_scratch(f"cat {DATA}/{copies[-1].data_set}/{part}/sample").strip() == "original"
            on_scratch(f"echo changed > {DATA}/{copies[-1].data_set}/{part}/sample")
            assert on_scratch(f"cat {DATA}/{source.data_set}/{part}/sample").strip() == "original"
        storage.remove(copies[1])
        inventory = storage.inventory()
        assert storage.name(copies[1].data_set) not in inventory
        assert all(storage.ready(inventory, survivor) for survivor in (source, *copies[2:]))
    finally:
        for item in reversed(copies):
            storage.remove(item)
