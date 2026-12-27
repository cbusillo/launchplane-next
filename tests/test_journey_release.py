from unittest.mock import Mock, call

import pytest

from tests import journey, journey_api
from tests.journey_api import JourneyAPI
from tests.journey_git import FixtureGit
from tests.journey_host import BedHost


@pytest.mark.parametrize("odoo", [True, False])
def test_journey_rolls_back_to_a_baseline_the_client_accepted(monkeypatch: pytest.MonkeyPatch, odoo: bool) -> None:
    product, baseline, changed = "journey-fixture", "fixture@baseline", "fixture@change"
    api = Mock(spec=JourneyAPI, receipt=Mock())
    api.request_release.side_effect = [1, 2, 3]
    api.wait.side_effect = [
        {"release_review": {"standing_acceptance": True, "request": 11}},
        {"release_review": {"review": 21}},
        {"release_review": {"review": 22}},
    ]
    api.prepare_change.return_value = 31
    api.merge_change.return_value = "landed"
    api.testing_follows_main.return_value = {"build": changed}
    api.rollback.return_value = 14

    def accept(_review: int, build: str) -> int:
        return 12 if build == baseline else 13

    api.accept.side_effect = accept
    git = Mock(spec=FixtureGit)
    git.publication.return_value = 103
    bed = object.__new__(BedHost)
    bed.name = "fixture"
    bed.settings = {"guest_domain": "example.invalid", "scratch_origin": "https://scratch.example.invalid"}
    moves = {
        11: {"build": baseline, "data_set": "prelaunch"},
        12: {"build": baseline, "data_set": "first-live"},
        13: {"build": changed, "data_set": "latest"},
        14: {"build": baseline, "data_set": "latest"},
    }

    def production(_api: JourneyAPI, _bed: BedHost, number: int) -> dict[str, str]:
        return moves[number]

    monkeypatch.setattr(journey, "production", production)
    monkeypatch.setattr(journey, "published_change", Mock(side_effect=[(1, "baseline", 101), (2, "change", 102)]))
    monkeypatch.setattr(journey, "move", Mock(return_value={"build": changed}))
    for action in ("page", "refresh", "witness", "clear_merge"):
        monkeypatch.setattr(journey, action, Mock())

    journey.exercise(api, git, bed, product, {"health_path": "/"}, "fixture issue", odoo=odoo)

    assert api.method_calls.index(call.approve_change(31, changed, "change")) < api.method_calls.index(
        call.merge_change(product, 2, "change")
    )
    assert api.accept.call_args_list == [call(21, baseline), call(22, changed)]
    assert api.method_calls.index(call.first_live(product)) < api.method_calls.index(call.accept(21, baseline))
    api.rollback.assert_called_once_with(product, 13, earlier=12)


def test_journey_refuses_a_rollback_to_another_release(monkeypatch: pytest.MonkeyPatch) -> None:
    api = object.__new__(JourneyAPI)
    monkeypatch.setattr(api, "csrf", Mock(return_value="fixture"))
    post = Mock(return_value=(202, {"request": 14, "rollback_to": 11}))
    monkeypatch.setattr(api, "post", post)

    with pytest.raises(RuntimeError):
        api.rollback("journey-fixture", 13, earlier=12)

    post.assert_called_once()


def test_journey_fails_when_testing_does_not_take_the_merged_build_by_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    api = object.__new__(JourneyAPI)
    other = {"id": 7, "product": "journey-fixture", "lane": "testing", "run": "101"}
    reader = Mock()
    reader.get.return_value.json.return_value = {"unfinished": [], "ended": [other]}
    monkeypatch.setattr(api, "guard", Mock(), raising=False)
    monkeypatch.setattr(api, "reader", reader, raising=False)
    monkeypatch.setattr(journey_api, "monotonic", Mock(side_effect=[0, 1, 301]))
    monkeypatch.setattr(journey_api, "sleep", Mock())

    with pytest.raises(TimeoutError):
        api.testing_follows_main("journey-fixture", 103)
