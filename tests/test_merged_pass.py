from pathlib import Path
from unittest.mock import Mock

import pytest

from deploy.odoo.production.bed_pass import BedPass
from launchplane.git_host import ProductionBuild
from tests import merged_pass
from tests.merged_pass import DoesNotCount, carry_over
from tests.release_evidence import DNS_MODULE, GitHubHalf

TESTED, MERGE = "a" * 40, "b" * 40
STUDIO, DNS = "tests/test_bed_real.py::test_real", f"{DNS_MODULE}::test_dns"
BUILD = ProductionBuild(7, 1, "example@sha256:5")


def early() -> BedPass:
    return {"revision": TESTED, "run": "nightly-run-abcdefgh", "collection": {STUDIO: []}, "passed": [STUDIO], "skipped": {}}


@pytest.fixture
def merged(monkeypatch: pytest.MonkeyPatch) -> dict[str, Mock]:
    github = Mock(spec=GitHubHalf, keep_asking=Mock(return_value=({DNS: None}, BUILD, "example@sha256:4")))
    parts = {
        "GitHubHalf": Mock(return_value=github),
        "is_merge_of": Mock(return_value=True),
        "image_differences": Mock(return_value=[]),
        "bed_modules": Mock(return_value=[STUDIO.partition("::")[0], DNS_MODULE]),
    }
    for name, part in parts.items():
        monkeypatch.setattr(merged_pass, name, part)
    return parts


def test_a_merged_heads_pass_takes_the_dns_cases_from_main_and_the_image_that_goes_live(merged: dict[str, Mock]) -> None:
    receipt, build = carry_over(MERGE, early(), {STUDIO: [], DNS: []}, Path("reader"))

    assert build == BUILD
    assert (receipt["revision"], receipt["passed"]) == (TESTED, sorted([STUDIO, DNS]))
    assert merged["image_differences"].call_args.args == ("example@sha256:4", BUILD.image)


@pytest.mark.parametrize(
    ("part", "answer", "reason"),
    [("is_merge_of", False, "other files"), ("image_differences", ["opt/project/addons/page.py"], "opt/project/addons/page.py")],
)
def test_a_merge_or_an_image_with_other_files_needs_its_own_suite(
    merged: dict[str, Mock], part: str, answer: object, reason: str
) -> None:
    merged[part].return_value = answer
    with pytest.raises(DoesNotCount, match=reason):
        carry_over(MERGE, early(), {STUDIO: [], DNS: []}, Path("reader"))


@pytest.mark.usefixtures("merged")
def test_a_case_the_early_run_never_saw_needs_its_own_suite() -> None:
    with pytest.raises(DoesNotCount, match="cases"):
        carry_over(MERGE, early(), {STUDIO: [], "tests/test_bed_real.py::test_new": [], DNS: []}, Path("reader"))
