from unittest.mock import Mock, patch
from uuid import UUID

import pytest
import requests

from tests import bed_website


def test_the_website_proof_fails_if_a_form_submission_gets_no_answer() -> None:
    unanswered, delivered = UUID(int=1), UUID(int=2)
    forms = bed_website.Forms("https://shop.example.invalid", "shop.example.invalid")
    relay = Mock()
    relay.logs.return_value = f"{delivered.hex} saved\n".encode()
    site = bed_website.Website(Mock(), Mock(), "form-fixture", relay, forms, {})
    sent = Mock(status_code=200, text="sent", headers={})
    with (
        patch.object(bed_website, "uuid4", side_effect=[unanswered, delivered]),
        patch.object(requests, "post", side_effect=[requests.Timeout(), sent]),
        patch.object(requests, "get", return_value=Mock(text="one")),
    ):
        forms.send()
        assert forms.unanswered == [unanswered.hex]
        with pytest.raises(AssertionError):
            site.check_forms("one", "saved")
