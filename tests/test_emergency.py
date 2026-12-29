import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from deploy.odoo.production import bed_pass, emergency
from launchplane.container_host import CONTROL_COMMANDS
from launchplane.control_roles import BACKGROUND_ROLES, control_background_name
from launchplane.overlay_copy import Overlay, copy_state
from launchplane.proxy import route_text
from tests.test_production_release_branch import PASSED, commit, git, qualify

WEB = "launchplane-production-0123456789ab"


def web(name: str, generation: str) -> emergency.Facts:
    return {"Name": f"/{name}", "Config": {"Labels": {"launchplane.generation": generation}}}


def test_the_next_release_recognises_the_route_the_tool_writes() -> None:
    written = emergency.route_for(WEB, "# stuck 3", "launchplane.example.com")

    ours = route_text(emergency.ADDRESS, WEB, "stuck", 3, emergency.PORT, events=True, public_host="launchplane.example.com")
    assert written == ours


def test_the_tool_runs_the_same_background_parts_as_a_release() -> None:
    parts = {WEB + ending: command for ending, _, command in emergency.ROLES.values()}

    assert parts == {control_background_name(WEB, role): CONTROL_COMMANDS[role] for role in BACKGROUND_ROLES}


@pytest.mark.parametrize(
    ("webs", "restored"),
    [
        ([web("earlier", "before"), web("candidate", "stuck")], "earlier"),
        ([web("switched", "stuck")], "switched"),
        ([web("earlier", "before")], "earlier"),
        ([web(f"switched{emergency.TEMPLATE}", "stuck"), web("switched", "stuck")], f"switched{emergency.TEMPLATE}"),
    ],
)
def test_a_stuck_releases_own_web_is_used_only_when_no_earlier_one_is_left(webs: list[emergency.Facts], restored: str) -> None:
    assert emergency.name_of(emergency.site_to_restore(webs, "# stuck 2\n{}")) == restored


def test_two_possible_sites_are_never_guessed_between() -> None:
    with pytest.raises(emergency.EmergencyError, match="Nothing was replaced"):
        emergency.site_to_restore([web("one", "a"), web("two", "b")], "# stuck 2\n{}")


@pytest.mark.parametrize("finished", [(), (False, False), (True, False), (True, True)])
def test_data_that_may_be_half_merged_is_told_from_whole_data(tmp_path: Path, finished: tuple[bool, ...]) -> None:
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "parts").write_text("database\nfiles")
    if finished:
        (copy / "sealed").write_text("snapshot")
    for part, done in zip(("database", "files"), finished, strict=False):
        (copy / part).mkdir()
        (copy / part / "merge.json").write_text(json.dumps({"snapshot": "snapshot", "expected": "", "finished": done}))

    assert emergency.may_be_half_merged(copy) == (copy_state(Overlay(tmp_path / "base", copy)) == "sealed")


def test_only_a_build_that_passed_the_full_suite_is_named_however_long_ago(tmp_path: Path) -> None:
    git(tmp_path, "init", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_bed_example.py").touch()
    git(tmp_path, "add", ".")
    registry = "ghcr.io/example/launchplane"
    published = [f"{run} 1 {registry}@sha256:{run:064x}" for run in (1, 2)]
    earlier = commit(tmp_path, "Passed first")
    first = qualify(tmp_path, earlier, published[0])
    untested = commit(tmp_path, "Never tested")
    latest = commit(tmp_path, "Passed second")
    second = qualify(tmp_path, latest, published[1])
    joined = git(tmp_path, "commit-tree", f"{second}^{{tree}}", "-p", latest, "-p", first, "-m", "Suite receipt")
    git(tmp_path, "update-ref", PASSED, joined)

    assert [bed_pass.passed_build(tmp_path, registry, build) for build in (earlier, latest)] == published
    with pytest.raises(ValueError, match="never passed"):
        bed_pass.passed_build(tmp_path, registry, untested)


@pytest.fixture
def opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(emergency, "run", Mock(return_value=""))
    emergency.CLOSED.parent.mkdir(parents=True)
    emergency.CLOSED.write_text(emergency.OURS)
    return emergency.CLOSED


@pytest.mark.parametrize(
    ("answers", "problem", "closed"),
    [
        ({}, None, False),
        ({"/web/dataset/call_kw": "200 "}, "door was closed again", True),
        ({"/running": "200 "}, "door was closed again", True),
        ({"/running": "502 "}, "Check the site now", False),
        ({"/web": "500 "}, "does not offer sign-in", False),
    ],
)
def test_the_door_closes_again_only_when_a_signed_out_person_gets_in(
    opened: Path, monkeypatch: pytest.MonkeyPatch, answers: dict[str, str], problem: str | None, *, closed: bool
) -> None:
    origin = "https://launchplane.example.com"
    usual = {"/web": f"303 {origin}/authentik/login?redirect=/web"}

    def answer(_origin: str, path: str, *_options: str) -> str:
        return (usual | answers).get(path, "401 ")

    monkeypatch.setattr(emergency, "answer", answer)

    if problem is None:
        emergency.open_door(origin)
    else:
        with pytest.raises(emergency.EmergencyError, match=problem):
            emergency.open_door(origin)

    assert opened.exists() == closed
