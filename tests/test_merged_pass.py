import io
import json
import zipfile
from pathlib import Path
from unittest.mock import Mock

import httpx2
import pytest

from deploy.odoo.production.bed_pass import BedPass
from tests import merged_pass
from tests.merged_pass import DoesNotCount, carry_over
from tests.release_evidence import CI_WORKFLOW, HOSTED_WORKFLOW, PUBLISHER
from tests.test_release_evidence import DNS, HOSTED, SERVER, Actions
from tests.test_release_evidence import SHA as MERGE
from tests.test_release_evidence import actions as actions

TESTED = "a" * 40
HEAD_RUN, MANIFEST = 31, 32
COLLECTION: dict[str, list[str]] = {HOSTED: [], DNS: [], SERVER: []}


def early() -> BedPass:
    cases = [HOSTED, SERVER]
    collection: dict[str, list[str]] = {case: [] for case in cases}
    return {"revision": TESTED, "run": "nightly-run-abcdefgh", "collection": collection, "passed": sorted(cases), "skipped": {}}


@pytest.fixture
def merged(actions: Actions, monkeypatch: pytest.MonkeyPatch) -> dict[str, Mock]:
    """Main's own runs, as GitHub reports them, and the image CI published from the head."""
    on_main = actions.answer
    build = actions.runs[CI_WORKFLOW] | {"id": HEAD_RUN, "event": "pull_request", "head_branch": "work/a", "head_sha": TESTED}
    image = {"repository": PUBLISHER.image, "digest": f"sha256:{'4' * 64}"}
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("artifact-manifest.json", json.dumps({"source_commit": TESTED, "image": image}))
    manifest = actions.artifacts[2] | {"id": MANIFEST, "name": "artifact-manifest-1"}

    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("event") == "pull_request":
            return httpx2.Response(200, json={"total_count": 1, "workflow_runs": [build]})
        if request.url.path.endswith(f"/runs/{HEAD_RUN}"):
            return httpx2.Response(200, json=build)
        if request.url.path.endswith(f"/runs/{HEAD_RUN}/artifacts"):
            return httpx2.Response(200, json={"total_count": 1, "artifacts": [manifest]})
        if f"/artifacts/{MANIFEST}/" in request.url.path:
            return httpx2.Response(200, content=data.getvalue())
        return on_main(request)

    actions.answer = answer
    parts = {
        "is_merge_of": Mock(return_value=True),
        "image_differences": Mock(return_value=[]),
        "bed_modules": Mock(return_value=sorted({case.partition("::")[0] for case in COLLECTION})),
    }
    for name, part in parts.items():
        monkeypatch.setattr(merged_pass, name, part)
    return parts


def test_a_merged_heads_pass_needs_only_mains_dns_cases_and_its_image(merged: dict[str, Mock]) -> None:
    receipt, build = carry_over(MERGE, early(), COLLECTION, Path("reader"))

    assert (receipt["revision"], receipt["passed"]) == (TESTED, sorted(COLLECTION))
    assert build.image == f"{PUBLISHER.image}@sha256:{'5' * 64}"
    tested, published = merged["image_differences"].call_args.args
    assert (tested, published) == ((f"{PUBLISHER.image}@sha256:{'4' * 64}", TESTED), (build.image, MERGE))


@pytest.mark.usefixtures("merged")
@pytest.mark.parametrize("conclusion", [None, "failure"])
def test_a_hosted_case_that_failed_on_main_stops_the_release_but_a_running_one_does_not(
    actions: Actions, conclusion: str | None
) -> None:
    actions.runs[HOSTED_WORKFLOW].update(status="in_progress", conclusion=None)
    actions.jobs[1][0]["conclusion"] = conclusion
    if conclusion:
        with pytest.raises(ValueError, match="ended with failure") as refused:
            carry_over(MERGE, early(), COLLECTION, Path("reader"))
        assert not isinstance(refused.value, DoesNotCount)
    else:
        receipt, _ = carry_over(MERGE, early(), COLLECTION, Path("reader"))
        assert receipt["passed"] == sorted(COLLECTION)


@pytest.mark.usefixtures("merged")
def test_a_dns_case_that_failed_on_main_stops_the_release(actions: Actions) -> None:
    actions.jobs[2][0]["conclusion"] = "failure"
    with pytest.raises(ValueError, match="tests") as refused:
        carry_over(MERGE, early(), COLLECTION, Path("reader"))
    assert not isinstance(refused.value, DoesNotCount)


@pytest.mark.parametrize(
    ("part", "answer", "reason"),
    [
        ("is_merge_of", False, "other files"),
        ("image_differences", ["opt/project/addons/page.py"], "opt/project/addons/page.py"),
        ("image_differences", OSError("no Docker"), "no Docker"),
    ],
)
def test_a_merge_or_an_image_that_may_hold_other_files_needs_its_own_suite(
    merged: dict[str, Mock], part: str, answer: object, reason: str
) -> None:
    merged[part].configure_mock(**{"side_effect" if isinstance(answer, Exception) else "return_value": answer})
    with pytest.raises(DoesNotCount, match=reason):
        carry_over(MERGE, early(), COLLECTION, Path("reader"))


@pytest.mark.usefixtures("merged")
def test_a_case_the_early_run_never_saw_needs_its_own_suite() -> None:
    with pytest.raises(DoesNotCount, match="cases"):
        carry_over(MERGE, early(), COLLECTION | {"tests/test_bed_real.py::test_new": []}, Path("reader"))
