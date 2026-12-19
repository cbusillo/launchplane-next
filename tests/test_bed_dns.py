from pathlib import Path

import pytest

from tests import bed_dns


@pytest.mark.parametrize("answers", [[], ["192.0.2.44"], ["192.0.2.2", "192.0.2.44"]])
def test_wrapper_is_not_published_while_dns_disagrees_with_the_guest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: list[str]
) -> None:
    wrapper = tmp_path / "lp-control-tb300"
    monkeypatch.setattr(bed_dns, "bed_dns_answers", lambda _server, _name: answers)
    with pytest.raises(ValueError, match="has not confirmed"):
        bed_dns.write_wrapper(wrapper, "lp-tb300.shiny", "192.0.2.2", "192.0.2.53", tmp_path)
    assert not wrapper.exists()
