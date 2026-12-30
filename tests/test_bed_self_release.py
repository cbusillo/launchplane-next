import pytest

from launchplane.steps import Outcome
from tests.bed import on_control, wait_for
from tests.test_bed_emergency import (
    DEPLOY,
    FIXTURE,
    SERVICE,
    control_move,
    in_site,
    last_release,
    pytestmark,
    read_today,
    release,
    revision_of,
    serving,
    write_today,
)

__all__ = ["pytestmark"]
WORDS = "written just before the update"


def has_ended() -> bool:
    return on_control(f"test -e {DEPLOY}/private/control-release.json || echo ended").strip() == "ended"


def how_it_ended() -> str:
    last = 'env["launchplane.request"].search([("product", "=", "launchplane")], order="id desc", limit=1)'
    return in_site(f'print("ENDED", ({last}.saved_answer or {{}}).get("outcome"), sep="|")').rpartition("ENDED|")[2].strip()


def ends_by_itself() -> None:
    wait_for(has_ended, 900)
    wait_for(lambda: bool(serving()), 60)


@pytest.mark.isolated_bed(shared_as="self_release")
def test_a_version_that_is_down_in_public_goes_back_by_itself_on_todays_data() -> None:
    release("steady")
    write_today(WORDS)

    control_move("down-in-public")
    ends_by_itself()

    assert serving() == revision_of("steady"), on_control(f"journalctl -u {SERVICE} -n 60 -o cat")
    assert read_today() == [WORDS] * 2
    # It had really switched. A build that fails behind Back soon ends another way.
    assert (last_release(), how_it_ended()) == ("failed", Outcome.PUBLIC_CHECK_FAILED)


# The driver is killed as a restart of the server would kill it. Its service carries on, and nobody touches anything.
@pytest.mark.isolated_bed(shared_as="self_release")
@pytest.mark.parametrize(("name", "point"), [("cut-before", "before-switch"), ("cut-after", "later")])
def test_an_update_that_is_cut_off_ends_by_itself(name: str, point: str) -> None:
    before = serving()
    write_today(f"{WORDS} {name}")
    unit = f"drill-{name}"
    on_control(
        f"systemd-run --unit={unit} --property=RemainAfterExit=yes --working-directory={FIXTURE}/source.git "
        f"python3 -m tests.emergency_watch {point} goes-on"
    )

    control_move(name)
    wait_for(lambda: on_control(f"systemctl show -P SubState {unit}").strip() in ("exited", "failed"), 600)
    assert on_control(f"systemctl show -P Result {unit}").strip() == "success", on_control(f"journalctl -u {unit} -o cat")
    assert not has_ended(), "The update had ended before it was cut off."
    ends_by_itself()

    now, state = serving(), last_release()
    assert (now, state) in ((revision_of(name), "done"), (before, "failed")), on_control(f"journalctl -u {SERVICE} -n 60 -o cat")
    assert read_today() == [f"{WORDS} {name}"] * 2
