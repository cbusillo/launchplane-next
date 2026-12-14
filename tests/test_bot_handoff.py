from unittest.mock import Mock

import pytest

from launchplane.act import Lanes, Stopped
from launchplane.bot_handoff import Rehearsal
from launchplane.instance import InstanceState, LaneBuild
from launchplane.product import Product
from launchplane.steps import Outcome
from tests.pretend_host import GENERATION, PretendHost, PretendProxy, numbered_names

BOT = Product(single_instance=True, health_path="/health")
TESTING = LaneBuild(product="bot", lane="testing", build="image-a", run=BOT.run)
RELEASE = TESTING.model_copy(update={"lane": "production", "build": "image-b"})


def pair() -> tuple[Rehearsal, PretendProxy, PretendProxy, Mock]:
    testing, release = PretendProxy(PretendHost()), PretendProxy(PretendHost())
    testing.host.place(TESTING, "previous")
    previous = Lanes(testing.host, testing, lambda _: BOT)
    transfer = Mock()
    return (
        Rehearsal(release.host, release, lambda _: BOT, previous, transfer, name_fresh=numbered_names()),
        testing,
        release,
        transfer,
    )


def test_no_transfer_until_the_other_host_reports_the_previous_bot_stopped() -> None:
    lanes, testing, release, transfer = pair()
    testing.host.stop_part = Mock()
    with pytest.raises(Stopped):
        lanes.move(RELEASE, GENERATION, 1)
    assert not transfer.called and not release.host.instances


def test_handoff_and_failed_check_return_the_current_state_to_the_only_writer() -> None:
    lanes, testing, release, transfer = pair()
    release.failing.add("bot-production-0")
    result = lanes.move(RELEASE, GENERATION, 1)
    assert result.outcome == Outcome.CHECK_FAILED
    assert [c.args for c in transfer.call_args_list] == [(testing.host, release.host), (release.host, testing.host)]
    assert testing.host.instances["previous"].state == InstanceState.RUNNING
    assert not release.host.instances


def test_a_handoff_with_a_writer_on_each_host_stops_before_changing_either() -> None:
    lanes, testing, release, transfer = pair()
    release.host.place(RELEASE, "other")
    with pytest.raises(Stopped):
        lanes.move(RELEASE, GENERATION, 1)
    assert testing.host.instances["previous"].state == release.host.instances["other"].state == InstanceState.RUNNING
    assert not transfer.called


def test_a_silent_state_transfer_failure_cannot_start_the_other_bot() -> None:
    lanes, testing, release, transfer = pair()
    transfer.side_effect = Stopped("state could not be copied")
    with pytest.raises(Stopped):
        lanes.move(RELEASE, GENERATION, 1)
    assert not release.host.instances
    assert testing.host.instances["previous"].state == InstanceState.RUNNING


def test_a_rehearsal_checks_both_guest_identities_and_tags_before_delivering_any_inputs() -> None:
    from launchplane.bot_handoff import verify_pair
    from launchplane.guest_backup import GuestBinding

    product = "lp-journey-example-01"
    binding = GuestBinding(
        origin="https://host.example", node="host", storage="backup", vmid=331, hostname=f"lp-tb330-{product}-host"
    )
    testing, release = Mock(), Mock()
    testing.system_information.return_value = {"ID": "testing", "Name": "lp-tb300-host"}
    release.system_information.return_value = {"ID": "release", "Name": binding.hostname}
    release.rehearsal_release = None
    guest = release.open_guest_backup.return_value
    guest.vmid = binding.vmid
    guest.node = "/nodes/host"
    scratch = {"hostname": "lp-tb300-host", "tags": "lp-throwaway"}
    destination = {"hostname": binding.hostname, "tags": "lp-throwaway"}
    for left, right in (
        (dict(scratch, tags=""), destination),
        (scratch, dict(destination, tags="")),
        (scratch, dict(destination, hostname="another")),
    ):
        guest.ask.side_effect = [left, right]
        with pytest.raises(Stopped):
            verify_pair(product, testing, release, binding)
        assert release.rehearsal_release is None
    guest.ask.side_effect = [scratch, destination]
    verify_pair(product, testing, release, binding)
    assert release.rehearsal_release == product


def test_a_transfer_requires_a_checkpoint_and_rejects_escaping_files() -> None:
    from launchplane.bot_handoff import bot_state
    from launchplane.container_host import BOT_CHECKPOINT
    from launchplane.docker_answers import tar_of

    saved = tar_of(BOT_CHECKPOINT.name, b"session")
    assert bot_state(iter([saved])) == saved
    for other in ("unknown", f"../{BOT_CHECKPOINT.name}", f"/{BOT_CHECKPOINT.name}"):
        with pytest.raises(Stopped):
            bot_state(iter([tar_of(other, b"session")]))
