from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from launchplane import plan, steps
from launchplane.act import Lanes, Stopped, Waiting
from launchplane.backup import BackupFacts, Snapshot
from launchplane.instance import DataSetUse, HostNetwork
from launchplane.judge import Work
from launchplane.record import Asked
from launchplane.telling import LOOKS, NAMED, named
from tests.pretend_host import D1, EARLIER, GENERATION, WEB_ADDRESS
from tests.test_act import BUILD_A, lane_brought_up_with_a, lanes_on

DATABASE = "database-data-1"
RETIRE = Asked(product="site", lane="testing", work=Work.RETIRE)
BEGIN = Asked(product="site", lane="testing", work=Work.BEGIN_MAINTENANCE)
END = Asked(product="site", lane="testing", work=Work.END_MAINTENANCE)


NETWORKS = (HostNetwork(name="network-data-1", is_quiet=True), HostNetwork(name="network-beside-it", is_quiet=True))
DOUBLED: dict[str, tuple[tuple[object, ...], str]] = {
    "volumes": (("volume-data-1", "volume-put-beside-it"), r"2 volumes \(volume-data-1, volume-put-beside-it\)"),
    "networks": (NETWORKS, r"2 networks \(network-data-1, network-beside-it\)"),
}


@pytest.mark.parametrize("part", DOUBLED)
def test_a_retire_naming_a_data_set_that_has_two_of_these_deletes_nothing_of_it_names_both_and_retires_the_rest(part: str) -> None:
    twice, both = DOUBLED[part]
    proxy = lane_brought_up_with_a()
    host = proxy.host
    host.change_data_set("site", "testing", "data-1", **{part: twice})
    with pytest.raises(Stopped, match=f"{both}.*nothing of the data set was deleted"):
        lanes_on(proxy).retire("site", "testing", delete_data_set="data-1")
    assert (list(host.data_sets), host.instances, host.background_services) == (["data-1"], {}, {})
    assert not any(action.startswith("delete") for action in host.actions)


NO_MOVE: dict[str, Callable[[Lanes], object]] = {
    "a retire": lambda lanes: lanes.retire("site", "testing"),
    "beginning maintenance": lambda lanes: lanes.begin_maintenance("site", "testing"),
    "ending maintenance": lambda lanes: lanes.end_maintenance("site", "testing"),
    "cleaning up after a failed move": lambda lanes: lanes.clean_up("site", "testing", GENERATION, 1, logins=True),
    "cleaning up after the move that made what serves": lambda lanes: lanes.clean_up("site", "testing", EARLIER, 1, logins=True),
}


@pytest.mark.parametrize("call", NO_MOVE.values(), ids=NO_MOVE.keys())
def test_under_two_routers_for_its_web_address_this_call_changes_nothing_and_does_not_answer(
    call: Callable[[Lanes], object],
) -> None:
    proxy = lane_brought_up_with_a()
    proxy.route_twice(WEB_ADDRESS, proxy.written[WEB_ADDRESS], "another")
    with pytest.raises(Waiting, match="has 2 answers where it must have one"):
        call(lanes_on(proxy))
    assert proxy.host.actions == []


LOOKING = (
    steps.VerifyRollback("database"),
    steps.PrepareBuild(BUILD_A),
    steps.ReadOdooUpdate(BUILD_A, "database"),
    steps.AwaitRoute(WEB_ADDRESS, "a"),
    steps.AwaitDatabase("database"),
    steps.Check("a"),
    steps.Check("a", source_attachment=True),
    steps.AwaitBackgroundService("a"),
    steps.ReadLog("a"),
    steps.Abandon(WEB_ADDRESS, GENERATION),
    steps.VerifyReleaseBackup(
        BackupFacts(
            product="site",
            lane="production",
            data_set="d1",
            generation=GENERATION,
            build=BUILD_A.build,
            settings_revision="first",
            files=False,
        ),
        "d2",
    ),
)
CHANGING = (
    steps.ConnectTestingWebsite("a", ()),
    steps.StartProxy(),
    steps.EditRoute(WEB_ADDRESS, "a", ""),
    steps.CreateDataSetNetwork("site", "testing", "d1"),
    steps.CreateDataSetVolume("site", "testing", "d1"),
    steps.CreateDatabase("site", "testing", "d1", "network", "volume", "image"),
    steps.CloneDataSet("site", "testing", "d1", "d2", GENERATION, ("volume",)),
    steps.SavePreviewSource(
        BackupFacts(
            product="site",
            lane="testing",
            data_set="d1",
            generation=GENERATION,
            build=BUILD_A.build,
            settings_revision="first",
            files=False,
        ),
        ("volume",),
    ),
    steps.RestoreDataSet(
        Snapshot(
            f"pool/copy@{GENERATION}",
            "123",
            datetime.now(UTC),
            BackupFacts(
                product="site",
                lane="production",
                data_set="d1",
                generation=GENERATION,
                build=BUILD_A.build,
                settings_revision="first",
                files=False,
            ),
        ),
        "site",
        "testing",
        "d2",
        GENERATION,
    ),
    steps.GiveUp("The database did not stop cleanly."),
    steps.OverlayStep("merge", "d1", "d2"),
    steps.Initialize(BUILD_A, D1, ()),
    steps.Update(BUILD_A, "a", DataSetUse("d1", "network", "database"), ("update",)),
    steps.StartDatabase("database"),
    steps.OpenControlDatabase("database"),
    steps.OpenControlDoor("a"),
    steps.DisarmControlBarrier("database"),
    steps.DeleteDataSet(D1),
    steps.SetAside(D1.data_set, GENERATION),
    steps.StartInstance(BUILD_A, "a"),
    steps.StartBackgroundService(BUILD_A, "a", None, ()),
    steps.Retire("a"),
    steps.RemoveLogins("database"),
    steps.StopPart("a"),
    steps.StopParts(("a", "b")),
    steps.StopDatabase("database"),
    steps.StartStopped("a"),
    steps.Switch(WEB_ADDRESS, "a", GENERATION, 1),
    steps.Discard(WEB_ADDRESS, "a", GENERATION, 1),
)


def test_every_step_is_told_as_a_change_or_as_a_look_and_a_request_s_account_of_what_it_did_takes_only_the_changes() -> None:
    assert {type(each) for each in (*LOOKING, *CHANGING)} == set(NAMED)
    assert [named(each).startswith(LOOKS) for each in LOOKING] == [True] * len(LOOKING)
    assert [named(each).startswith(LOOKS) for each in CHANGING] == [False] * len(CHANGING)
    assert [plan.change_made_by(each) is None for each in LOOKING] == [True] * len(LOOKING)
