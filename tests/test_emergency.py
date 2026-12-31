import json
from contextlib import nullcontext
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


def web(name: str, generation: str, data: str = "main") -> emergency.Facts:
    return {"Name": f"/{name}", "Config": {"Labels": {"launchplane.generation": generation, "launchplane.data-set": data}}}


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
    assert emergency.name_of(emergency.site_to_restore(webs, "# stuck 2\n{}", [])) == restored


@pytest.mark.parametrize("webs", [[web("one", "a"), web("two", "b")], [web("candidate", "stuck", "copy")]])
def test_a_site_that_cannot_be_told_for_sure_is_never_replaced(webs: list[emergency.Facts]) -> None:
    with pytest.raises(emergency.EmergencyError):
        emergency.site_to_restore(webs, "# stuck 2\n{}", ["launchplane-data-copy-database"])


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


@pytest.mark.parametrize("receipt", [None, "", "{}", '{"finished": '])
def test_merge_records_that_cannot_be_read_count_as_half_merged(tmp_path: Path, receipt: str | None) -> None:
    (tmp_path / "sealed").touch()
    for part, content in {"database": '{"finished": true}', "files": receipt}.items():
        (tmp_path / part).mkdir()
        if content is not None:
            (tmp_path / part / "merge.json").write_text(content)

    assert emergency.may_be_half_merged(tmp_path)


def test_a_release_that_docker_is_already_removing_does_not_stop_the_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [emergency.EmergencyError("removal of container driver is already in progress"), ""]
    docker = Mock(side_effect=answers)
    monkeypatch.setattr(emergency, "run", Mock())
    monkeypatch.setattr(emergency, "containers", Mock(return_value=[{"Id": "driver"}]))
    monkeypatch.setattr(emergency, "docker", docker)
    monkeypatch.setattr(emergency.time, "sleep", Mock())
    emergency.stop_release()
    assert docker.call_count == len(answers)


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


ORIGIN = "https://launchplane.example.com"
SAFE = {"/web": f"303 {ORIGIN}/authentik/login?redirect=/web"}


@pytest.mark.parametrize(
    ("answers", "closed"),
    [
        ({}, False),
        ({"/web/dataset/call_kw": "200"}, True),
        ({"/web/dataset/call_kw": "no answer", "/json/2/res.users/create": "200"}, True),
        ({"/running": "303 https://elsewhere.example.com"}, True),
        ({"/web": "200"}, True),
        ({"/running": "502"}, False),
        ({"/web": "500"}, False),
    ],
)
@pytest.mark.parametrize("obeys", [True, False])
def test_the_door_closes_again_when_a_signed_out_person_gets_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: dict[str, str], *, closed: bool, obeys: bool
) -> None:
    def status_of(_origin: str, path: str, *_options: str) -> str:
        return "503" if obeys and emergency.CLOSED.exists() else (SAFE | answers).get(path, "401")

    docker = Mock()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(emergency, "run", Mock(return_value=""))
    monkeypatch.setattr(emergency, "docker", docker)
    monkeypatch.setattr(emergency, "status_of", status_of)
    emergency.CLOSED.parent.mkdir(parents=True)

    with nullcontext() if not answers else pytest.raises(emergency.EmergencyError):
        emergency.check_door(ORIGIN)

    assert emergency.CLOSED.exists() == closed
    assert docker.called == (closed and not obeys)


@pytest.mark.parametrize("cut_off", [True, False])
def test_the_proxy_that_worked_comes_back_from_a_release_cut_off_in_its_swap(
    monkeypatch: pytest.MonkeyPatch, *, cut_off: bool
) -> None:
    server = {"launchplane-proxy": "new", **({"launchplane-proxy-before": "old"} if cut_off else {})}

    def containers(wanted: str) -> list[emergency.Facts]:
        name = wanted.removeprefix("name=^/").removesuffix("$")
        return [{"Id": name}] if name in server else []

    def docker(command: str, old: str, new: str) -> None:
        assert command == "rename"
        assert new not in server
        server[new] = server.pop(old)

    monkeypatch.setattr(emergency, "containers", containers)
    monkeypatch.setattr(emergency, "docker", docker)
    monkeypatch.setattr(emergency, "remove", server.pop)
    emergency.return_proven_proxy()
    emergency.return_proven_proxy()
    assert server == {"launchplane-proxy": "old" if cut_off else "new"}
