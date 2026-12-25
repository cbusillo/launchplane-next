import json
import sys
from contextlib import closing
from shlex import quote
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from docker.models.containers import Container

from launchplane import steps
from launchplane.act import Lanes, ReleaseWriteCheck, Scope
from launchplane.container_host import ContainerHost
from launchplane.instance import InstanceState, LaneBuild, live_network, new_generation, web_address_of
from launchplane.odoo import SERVER
from launchplane.product import Product
from launchplane.proxy import TraefikProxy
from launchplane.telling import Witness

MAIL_PORT = 2525
MAIL_HOST = "relay.fixture"
VISITS = ("release", "restart", "rollback")

SMTP = """
from email import policy
from email.parser import BytesParser
from socketserver import StreamRequestHandler, TCPServer

class Relay(StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 fixture ESMTP\\r\\n")
        for line in self.rfile:
            command = line.split(maxsplit=1)[0].upper()
            if command == b"DATA":
                self.wfile.write(b"354 body\\r\\n")
                lines = []
                for body_line in self.rfile:
                    if body_line == b".\\r\\n":
                        break
                    lines.append(body_line)
                else:
                    return
                message = b"".join(lines)
                print(BytesParser(policy=policy.default).parsebytes(message)["Subject"], flush=True)
            elif command == b"QUIT":
                self.wfile.write(b"221 bye\\r\\n")
                return
            self.wfile.write(b"250 ok\\r\\n")

with TCPServer(("0.0.0.0", PORT), Relay) as relay:
    relay.serve_forever()
"""
QUEUE = """
import json
parameters = env["ir.config_parameter"]
code = "model.set_str({key!r}, str(int(model.get_str({key!r}, '0')) + 1))"
job = env["ir.cron"].create({{
    "name": {marker!r}, "model_id": env["ir.model"]._get_id("ir.config_parameter"),
    "state": "code", "code": code, "interval_number": 1, "interval_type": "days",
    "nextcall": "2000-01-01 00:00:00",
}})
relay = env["ir.mail_server"].search([("name", "=", "Fixture relay")], limit=1)
if not relay:
    relay = env["ir.mail_server"].create({{
        "name": "Fixture relay", "smtp_host": {mail_host!r}, "smtp_port": {mail_port},
        "smtp_encryption": "none", "smtp_authentication": "login",
    }})
env["mail.mail"].create({{
    "subject": {marker!r}, "body_html": "<p>Fixture only</p>", "email_from": "fixture@example.invalid",
    "email_to": "recipient@example.invalid", "mail_server_id": relay.id, "auto_delete": False,
}})
env.ref("mail.ir_cron_mail_scheduler_action")._trigger()
env.cr.commit()
"""
READ = """
import json
parameters = env["ir.config_parameter"]
result = {{}}
for marker in {markers!r}:
    executions = parameters.get_str("lp.witness." + marker, "0")
    mail = env["mail.mail"].search([("subject", "=", marker)]).mapped("state")
    result[marker] = [int(executions), mail]
print("jobs-proof:" + json.dumps(result))
"""


def token() -> Witness:
    return Witness(generation=new_generation(), attempt=1)


def shell(host: ContainerHost, container: str, code: str) -> str:
    command = f"printf %s {quote(code)} | {SERVER} shell --no-http --log-level=error"
    result = host.run_in(container, ["sh", "-ec", command])
    assert result.succeeded, result.output
    return result.output


def read_execution(host: ContainerHost, web: str, marks: tuple[str, ...]) -> dict[str, list[Any]]:
    output = shell(host, web, READ.format(markers=marks))
    [result] = [line.removeprefix("jobs-proof:") for line in output.splitlines() if line.startswith("jobs-proof:")]
    return json.loads(result)


class ObservedLanes(Lanes):
    def __init__(self, host: ContainerHost, proxy: TraefikProxy, product: str, description: Product, relay: Container) -> None:
        super().__init__(host, proxy, lambda _name: description)
        self.relay = relay
        self.engine = host
        self.lane = (product, "production")
        self.address = web_address_of(*self.lane)
        self.mark = ""
        self.queued = False
        self.source: str | None = None

    def reading(self, *, public: bool = False) -> Scope:
        return Scope(lane=self.lane, web_addresses=public)

    def count_jobs(self) -> int:
        return sum(job.state != InstanceState.STOPPED for job in self.engine.read_for_move(self.lane).background_services)

    def take(self, action: steps.Action, witness: Witness, *, behind_back_soon: bool = False) -> steps.Event:
        lane = self.read(self.reading()).lane(*self.lane)
        starts_jobs = isinstance(action, steps.StartBackgroundService) or (
            isinstance(action, steps.StartStopped) and action.container in {job.container for job in lane.background_services}
        )
        if self.mark and starts_jobs:
            serving = self.read(self.reading(public=True)).lane(*self.lane)
            assert self.count_jobs() == 0
            assert self.queued and serving.active and serving.web_address_failure is None
        if isinstance(action, steps.StartBackgroundService):
            network = self.engine.client.networks.get(live_network(action.instance))
            network.connect(self.relay, aliases=[MAIL_HOST])  # pyright: ignore[reportUnknownMemberType]
        event = super().take(action, witness, behind_back_soon=behind_back_soon)
        lane = self.read(self.reading()).lane(*self.lane)
        assert self.count_jobs() <= 1
        if not self.mark:
            return event
        if (
            isinstance(event, steps.Check)
            and not self.queued
            and lane.route.in_maintenance
            and (web := next((web for web in lane.instances if web.container == event.container), None))
            and (self.source is None or web.data_set == self.source)
        ):
            assert self.count_jobs() == 0
            shell(
                self.engine,
                web.container,
                QUEUE.format(marker=self.mark, key="lp.witness." + self.mark, mail_host=MAIL_HOST, mail_port=MAIL_PORT),
            )
            assert read_execution(self.engine, web.container, (self.mark,)) == {self.mark: [0, ["outgoing"]]}
            self.queued = True
        return event


def verify(host: ContainerHost, lanes: ObservedLanes, relay: Container, expected: tuple[str, ...]) -> None:
    active = lanes.read(lanes.reading()).lane(*lanes.lane).active
    assert active is not None
    deadline = monotonic() + 100
    subjects = list(expected)
    sent = {key: [1, ["sent"]] for key in expected}
    received: list[str] = []
    result: dict[str, list[Any]] = {}
    while monotonic() < deadline:
        result = read_execution(host, active.container, expected)
        received = relay.logs(stderr=False).decode().splitlines()
        if received != subjects[: len(received)] or any(value[0] > 1 for value in result.values()):
            break
        if received == subjects and result == sent:
            break
        sleep(2)
    diagnostics = relay.logs(stdout=False).decode(errors="replace").splitlines()
    assert received == subjects and result == sent, (
        f"{expected[-1]} did not run once. Expected {subjects!r}. Executions and mail states: {result!r}. "
        f"SMTP receipt lines: {received!r}. Relay diagnostics: {diagnostics!r}."
    )
    print(  # noqa: T201
        json.dumps({"phase": expected[-1], "executions": result, "receipts": received, "relay_diagnostics": diagnostics}), flush=True
    )


def release(lanes: ObservedLanes, description: Product, build: str, *, first: bool = False, rollback: bool = False) -> str:
    previous = lanes.read(lanes.reading()).lane(*lanes.lane).active
    if previous:
        lanes.engine.client.networks.get(live_network(previous.container)).disconnect(lanes.relay)  # pyright: ignore[reportUnknownMemberType]
    by = token()
    target = LaneBuild(
        product=lanes.lane[0], lane=lanes.lane[1], build=build, published=True, settings_revision=description.settings_revision
    )
    with patch.object(lanes.engine, "require_merge_snapshot"):
        result = lanes.move_with_backup(
            target,
            by.generation,
            by.attempt,
            by,
            first_production=first,
            backup=(1, lambda _step: None),
            original=None if first else description,
            original_instance=previous,
            requested_rollback=rollback,
            writes=ReleaseWriteCheck(lambda _position: None, lambda _position: None),
        )
    assert result.outcome is steps.Outcome.SWITCHED and result.data_set is not None, result
    return result.data_set


def restart_jobs(host: ContainerHost, lanes: ObservedLanes, mark: str) -> None:
    lane = lanes.read(lanes.reading(public=True)).lane(*lanes.lane)
    active = lane.active
    assert active is not None and lane.web_address_failure is None
    [jobs] = lane.background_services
    host.stop_part(jobs.container)
    assert lanes.count_jobs() == 0
    shell(host, active.container, QUEUE.format(marker=mark, key="lp.witness." + mark, mail_host=MAIL_HOST, mail_port=MAIL_PORT))
    assert read_execution(host, active.container, (mark,)) == {mark: [0, ["outgoing"]]}
    host.client.containers.get(jobs.container).restart()


def exercise(host: ContainerHost, product: str, description: Product, builds: tuple[str, str], relay: Container) -> None:
    lanes = ObservedLanes(host, TraefikProxy(host, attached_address=host.address), product, description, relay)
    try:
        lanes.source = release(lanes, description, builds[0], first=True)
        for index, mark in enumerate(VISITS):
            lanes.mark = mark
            lanes.queued = False
            if mark == "restart":
                restart_jobs(host, lanes, mark)
            else:
                assert (
                    release(lanes, description, builds[0 if mark == "rollback" else 1], rollback=mark == "rollback") == lanes.source
                )
            verify(host, lanes, relay, VISITS[: index + 1])
        assert lanes.count_jobs() == 1
    finally:
        relay.remove(force=True)
        lanes.retire(*lanes.lane, witness=token())
        data = host.read_for_move(lanes.lane).data_sets
        for pair in sorted(data, key=lambda item: item.copy_of is None):
            lanes.retire(*lanes.lane, delete_data_set=pair.data_set, witness=token())
        final = lanes.read(lanes.reading()).lane(*lanes.lane)
        assert not (final.background_services or final.instances or final.data_sets or final.route.names)


def main() -> None:
    facts, old, new = json.loads(sys.argv[1])
    product = f"jobs-proof-{uuid4().hex[:10]}"
    host = ContainerHost.from_environment()
    with closing(host.client):
        relay_name = product + "-relay"
        relay = host.client.containers.run(
            old,
            ["-u", "-c", SMTP.replace("PORT", str(MAIL_PORT))],
            entrypoint=["python3"],
            name=relay_name,
            detach=True,
        )
        try:
            facts["odoo"]["production_jobs"] = {}
            for _attempt in range(50):
                result = relay.exec_run(
                    ["python3", "-c", f"from smtplib import SMTP; SMTP('127.0.0.1', {MAIL_PORT}, timeout=1).quit()"]
                )
                if result.exit_code == 0:
                    break
                sleep(0.2)
            else:
                raise AssertionError("The disposable SMTP relay did not start.")
            exercise(host, product, Product.model_validate(facts), (old, new), relay)
        finally:
            if leftover := host.find_container(relay_name):
                leftover.remove(force=True)


if __name__ == "__main__":
    main()
