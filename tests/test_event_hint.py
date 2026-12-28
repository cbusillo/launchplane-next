import hashlib
import hmac
import json
import secrets

from launchplane.event_hint import BODY_LIMIT, WakeHint, signed_body, wake_hint


def test_only_the_signed_original_body_is_accepted() -> None:
    body = b'{"action":"closed"}'
    secret = secrets.token_bytes(32)
    signature = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    assert signed_body(body, signature, secret)
    assert not signed_body(body + b" ", signature, secret)
    assert not signed_body(body, signature, b"")
    large = b"x" * (BODY_LIMIT + 1)
    assert not signed_body(large, "sha256=" + hmac.new(secret, large, hashlib.sha256).hexdigest(), secret)


def test_notification_only_names_a_repository_and_publishing_workflow() -> None:
    body = {
        "action": "completed",
        "repository": {"id": 1, "full_name": "owner/site"},
        "workflow_run": {"event": "push", "path": ".github/workflows/build.yml"},
        "lane": "production",
    }
    assert wake_hint(json.dumps(body).encode(), "workflow_run") == WakeHint("owner/site", 1, ".github/workflows/build.yml")
    assert wake_hint(json.dumps(body).encode(), "push") is None
    assert wake_hint(json.dumps(body | {"action": "requested"}).encode(), "workflow_run") is None


def test_a_draft_marked_ready_wakes_its_repository() -> None:
    def hint(action: str) -> WakeHint | None:
        body = {"action": action, "repository": {"id": 1, "full_name": "owner/site"}}
        return wake_hint(json.dumps(body).encode(), "pull_request")

    assert hint("ready_for_review") == WakeHint("owner/site", 1, None)
    assert hint("labeled") is None
