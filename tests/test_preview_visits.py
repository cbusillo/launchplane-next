import json
from datetime import UTC, datetime

from launchplane.instance import web_address_of
from launchplane.proxy import PROBE_HEADER, lane_visits, route_body, written_route_from_file


def test_preview_idle_time_comes_from_visitors_and_ignores_internal_checks() -> None:
    preview = web_address_of("fixture", "preview-3")
    opened = datetime(2026, 12, 8, 15, tzinfo=UTC)
    lines = [
        {"RequestHost": preview, "StartUTC": opened.isoformat()},
        {"RequestHost": preview, "StartUTC": "2026-12-10T15:00:00Z", f"request_{PROBE_HEADER}": "1"},
        {"RequestHost": web_address_of("fixture", "production"), "StartUTC": "2026-12-10T15:00:00Z"},
        {"RequestHost": preview, "StartUTC": "invalid"},
    ]
    log = "\n".join(json.dumps(line) for line in lines)
    assert lane_visits(log) == {("fixture", "preview-3"): opened, ("fixture", "production"): datetime(2026, 12, 10, 15, tzinfo=UTC)}


def test_existing_preview_routes_remain_readable_after_visit_logging_is_added() -> None:
    preview = web_address_of("fixture", "preview-3")
    written_at = datetime(2026, 12, 8, tzinfo=UTC)
    old = route_body(preview, "fixture-preview", preview, 80, True, visit_log=False)
    current = route_body(preview, "fixture-preview", preview, 80, True)
    assert written_route_from_file(old, preview, written_at) == written_route_from_file(current, preview, written_at)
