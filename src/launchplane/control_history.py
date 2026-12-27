import json
import shlex
import textwrap
from typing import Any, Final

from launchplane.act import NeedsOperator
from launchplane.container_host import ContainerHost
from launchplane.instance import RunningInstance

RECEIPT_PREFIX: Final = "LAUNCHPLANE-CONTROL "
history_script = """
from datetime import datetime
from launchplane.worker import NOT_A_SUCCESS

product = env["launchplane.product"].browse(input_args["registration"]).exists()
outcome = input_args["result"]
move = outcome["move"]
archive = outcome["archive"]
if not product or product.name != "launchplane" or (move["product"], move["lane"]) != ("launchplane", "production"):
    raise RuntimeError("The control release belongs to another product or lane.")

answer = dict(move, revision=input_args["revision"], publishing_attempt=input_args["publishing_attempt"],
              control_backup=archive["name"] if archive else None)
if archive and move["outcome"] in ("switched", "public check failed"):
    facts = archive["facts"]
    answer["control_snapshot"] = "lp-" + (facts.get("capture") or facts["generation"])
requests = env["launchplane.request"]
row = requests.search([("generation", "=", input_args["generation"])], limit=1)
if row:
    if (row.product_id, row.lane, row.build, row.release_verdict, row.saved_answer) != (
        product, "production", move["build"], input_args["verdict"], answer
    ):
        raise RuntimeError("This generation already identifies a different release outcome.")
else:
    row = requests.create({
        "generation": input_args["generation"], "product": product.name, "product_id": product.id,
        "lane": "production", "build": move["build"], "accepted_build": move["build"],
        "accepted_description": input_args["original_product"], "run": str(input_args["publishing_run"]),
        "work": "moving", "stands": "failed" if move["outcome"] in NOT_A_SUCCESS else "done",
        "ended_at": datetime.fromisoformat(input_args["completed_at"]).replace(tzinfo=None),
        "asked_by": "Launchplane control host",
        "release_original": input_args["original"]["container"], "release_verdict": input_args["verdict"],
        "release_rollback_verified": move["outcome"] == "public check failed",
        "saved_answer": answer, "saved_error": move.get("error") or False,
    })
    env.cr.commit()
return {"request": row.id}
"""


def read_control_script(original: RunningInstance) -> str:
    settings = original.model_dump(mode="json") | {"settings_revision": original.settings_revision}
    encoded = json.dumps(settings)
    return f"""
from launchplane.instance import RunningInstance
from odoo.addons.launchplane.store import RequestStore

original = RunningInstance.model_validate_json({encoded!r})
product = RequestStore.registration(env, original.product)
description = RequestStore.released_description(env, original)
return {{"registration": product.id, "description": description.model_dump(mode="json")}}
"""


def shell_output(
    host: ContainerHost, container: str, command: list[str], body: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    encoded = json.dumps(payload or {})
    code = (
        f"import json\ninput_args = json.loads({encoded!r})\ndef control_host_call():\n"
        + textwrap.indent(body.strip(), "    ")
        + f"\nprint({RECEIPT_PREFIX!r} + json.dumps(control_host_call()))\n"
    )
    shell = f"printf %s {shlex.quote(code)} | {shlex.join(command)}"
    result = host.run_in(container, ["sh", "-ec", shell])
    lines = [line.removeprefix(RECEIPT_PREFIX) for line in result.output.splitlines() if line.startswith(RECEIPT_PREFIX)]
    if not result.succeeded or len(lines) != 1:
        reason = "The serving Odoo instance could not confirm the control release record."
        raise NeedsOperator(reason)
    output: dict[str, Any] = json.loads(lines[0])
    return output
