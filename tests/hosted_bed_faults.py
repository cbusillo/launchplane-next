import json
import sys
from pathlib import Path

from tests.hosted_bed_plan import GROUPS

PROBE = Path("tests/odoo_probe/__init__.py")
STEPS = Path("src/launchplane/steps.py")
MOVES = Path("addons/launchplane/moves.py")
CANCEL = "return error_response(reason, HTTPStatus.CONFLICT)"
REPLAY = "        if kept.asked().named() != asked.named():\n            raise key_reused(kept)\n        return kept"


def fake_response(path: str, body: bytes) -> str:
    return f"""
    root = type(import_module("odoo.http.router").root)
    serve = root.__call__

    def with_fault(self, environ, start_response):
        if environ.get("PATH_INFO") == {path!r}:
            with (HOLDS / "hosted-fault-observed").open("a") as witness:
                witness.write(str(import_module("time").time()) + " " + {path!r} + "\\n")
            start_response("200 OK", [("Content-Type", "application/json")])
            return [{body!r}]
        return serve(self, environ, start_response)

    root.__call__ = with_fault
"""


FAULTS = {
    "ordinary-1": (
        "test_a_whole_copy_holds_the_lead_and_its_bytes_in_volumes_of_its_own_and_the_same_instance_serves_and_takes_a_write",
        STEPS,
        '    COPIED = "copied"',
        '    COPIED = "unconfirmed copy"',
    ),
    "ordinary-2": (
        "test_cancel_before_switch_or_after_its_reply_agrees_with_the_host_rename[after-switch-reply]",
        MOVES,
        CANCEL,
        CANCEL.replace("CONFLICT", "OK"),
    ),
    "ordinary-3": (
        "test_a_move_keeps_the_unique_write_on_a_standalone_copy",
        Path("src/launchplane/copying.py"),
        "copied_to=None if copy is None else copy.data_set",
        "copied_to=None",
    ),
    "ordinary-4": (
        "test_cancel_at_the_switch_agrees_with_the_gate[after-switch-reply]",
        MOVES,
        CANCEL,
        CANCEL.replace("CONFLICT", "UNPROCESSABLE_CONTENT"),
    ),
    "ordinary-5": (
        "test_the_same_key_asked_twice_moves_the_lane_once_and_answers_with_the_one_request",
        Path("addons/launchplane/store.py"),
        REPLAY,
        REPLAY.replace("return kept", "return None if kept.stands is Stands.DONE else kept"),
    ),
    "ordinary-6": (
        "test_a_plain_site_lane_goes_into_maintenance_and_out_and_asking_again_changes_nothing",
        STEPS,
        '    IN_MAINTENANCE = "in maintenance"',
        '    IN_MAINTENANCE = "maintenance unknown"',
    ),
    "ordinary-7": (
        "test_retiring_a_retired_lane_changes_nothing_and_says_so",
        STEPS,
        '    DELETED = "deleted"\n    UNCHANGED = "unchanged"',
        '    DELETED = "deleted"\n    UNCHANGED = "already gone"',
    ),
    "isolated-1": (
        "test_host_card_names_a_worker_which_is_still_stopped_after_restart",
        Path("addons/launchplane/inventory.py"),
        "The lane worker is stopped. Control administrator acts next.",
        "The lane worker status is unknown.",
    ),
    "isolated-2": (
        "test_database_aware_outside_monitor_recovers_after_database_stops",
        PROBE,
        "def install() -> None:\n",
        "def install() -> None:\n" + fake_response("/web/health", b'{"status":"pass"}'),
    ),
    "isolated-3": (
        "test_database_outage_refuses_a_move_and_preserves_the_serving_build",
        MOVES,
        'while admitting the request.", HTTPStatus.SERVICE_UNAVAILABLE',
        'while admitting the request.", HTTPStatus.INTERNAL_SERVER_ERROR',
    ),
    "isolated-4": (
        "test_a_frozen_control_database_never_returns_a_successful_inventory_or_queue",
        PROBE,
        "def install() -> None:\n",
        "def install() -> None:\n" + fake_response("/requests", b'{"unfinished":[]}'),
    ),
    "isolated-5": (
        "test_a_crash_loop_leaves_the_executor_stopped_and_the_request_explains_who_can_restart_it",
        Path("addons/launchplane/requests.py"),
        '                    actor = "Control administrator"',
        '                    actor = "Lane worker"',
    ),
}


if __name__ == "__main__":
    group = sys.argv[1]
    target, path, original, broken = FAULTS[group]
    [case] = [node for node in json.loads(GROUPS.read_text())[group] if node.partition("::")[2] == target]
    source = path.read_text()
    if source.count(original) != 1:
        raise ValueError(f"The fault for {group} must change exactly one statement in {path}.")
    path.write_text(source.replace(original, broken))
    sys.stdout.write(case + "\n")
