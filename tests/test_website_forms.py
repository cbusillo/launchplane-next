from unittest.mock import Mock, patch
from uuid import UUID

import pytest
import requests

from tests import bed_website


def test_the_website_proof_fails_if_a_form_submission_gets_no_answer() -> None:
    first, unanswered, delivered = UUID(int=1), UUID(int=2), UUID(int=3)
    forms = bed_website.Forms("https://shop.example.invalid", "shop.example.invalid")
    relay = Mock()
    first_receipt = f"{first.hex} saved\n"
    relay.logs.side_effect = [first_receipt.encode(), f"{first_receipt}{delivered.hex} saved\n".encode()]
    site = bed_website.Website(Mock(), Mock(), "form-fixture", relay, forms, {})
    sent = Mock(status_code=200, text="sent", headers={})
    with (
        patch.object(bed_website, "uuid4", side_effect=[first, unanswered, delivered]),
        patch.object(requests, "post", side_effect=[sent, requests.Timeout(), sent]),
        patch.object(requests, "get", return_value=Mock(text="one")),
    ):
        site.check_forms("one", "saved")
        forms.send()
        assert forms.unanswered == [unanswered.hex]
        with pytest.raises(AssertionError):
            site.check_forms("one", "saved")
