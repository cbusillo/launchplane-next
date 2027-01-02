from unittest.mock import Mock

import pytest

from launchplane.odoo import MARK_OWN_WORDS, TESTING_CHECK, own_words


def test_a_sentence_that_names_a_setting_is_not_told_as_our_own() -> None:
    about_settings = TESTING_CHECK[TESTING_CHECK.index('for key in settings["remove"]') :]
    parameters = Mock()
    parameters.get_str.return_value = "left over"
    scope = {"settings": {"remove": ["shop.private_address"]}, "values": {}, "parameters": parameters}
    with pytest.raises(SystemExit, match=r"shop\.private_address") as stopped:
        exec(MARK_OWN_WORDS + about_settings, scope)  # noqa: S102 a part of the script that runs on the copy
    assert own_words(str(stopped.value)) == ""
