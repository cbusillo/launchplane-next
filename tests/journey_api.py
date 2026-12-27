import json
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from typing import Any, cast
from uuid import uuid4

import requests
from lxml import html

from tests.bed import LAUNCHPLANE_URL, ask_for_admission, on_scratch
from tests.test_bed_people import rpc, signed_in


@dataclass
class Receipt:
    path: Path

    def record(self, step: str, answer: object, *, started: float | None = None) -> None:
        event = {"step": step, "at": datetime.now(UTC).isoformat(), "answer": answer}
        if started is not None:
            event["seconds"] = round(monotonic() - started, 3)
        with self.path.open("a") as output:
            output.write(json.dumps(event) + "\n")


def oid(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("Launchplane did not return a record number.")
    return value


def ticket(reply: dict[str, Any], field: str) -> dict[str, Any]:
    value = reply.get(field)
    if not isinstance(value, dict):
        raise RuntimeError(f"Launchplane did not return {field}.")
    # noinspection PyUnnecessaryCast
    return cast(dict[str, Any], value)


def form(session: requests.Session, path: str, action: str) -> dict[str, str]:
    reply = session.get(f"{LAUNCHPLANE_URL}{path}", timeout=30)
    reply.raise_for_status()
    page = html.document_fromstring(reply.content)
    matches = [node for node in page.forms if node.get("action") == action]
    if not matches:
        raise RuntimeError(f"Launchplane did not show the form for {action}.")
    values = {str(name): str(value) for name, value in matches[0].form_values()}
    if not values.get("csrf_token"):
        raise RuntimeError("The review form did not identify this browser session.")
    return values


class JourneyAPI:
    def __init__(self, receipt: Receipt, accounts: dict[str, Any], guard: Callable[[], None]) -> None:
        self.receipt = receipt
        self.guard = guard
        self.images: set[str] = set()
        self.operator = signed_in(accounts["director"])
        self.client = signed_in(accounts["client"])
        self.reader = requests.Session()
        self.reader.headers["Authorization"] = f"Bearer {accounts['bearer']}"

    def close(self) -> None:
        for session in (self.operator, self.client, self.reader):
            session.close()

    def post(
        self, path: str, values: dict[str, str], *, client: bool = False, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, Any]]:
        self.guard()
        started = monotonic()
        session = self.client if client else self.operator
        reply = session.post(
            f"{LAUNCHPLANE_URL}{path}",
            data={name: value for name, value in values.items() if name != "screen"},
            headers={"Accept": "application/json"} | (headers or {}),
            timeout=60,
        )
        body = reply.json()
        self.receipt.record(path, {"status": reply.status_code, "body": body}, started=started)
        return reply.status_code, body

    def admit(self, step: str, product: str, lane: str, action: str, body: dict[str, Any]) -> int:
        self.guard()
        started = monotonic()
        status, answer = ask_for_admission(
            f"/lanes/{product}/{lane}/{action}", body, timeout=60, headers={"Authorization": self.reader.headers["Authorization"]}
        )
        self.receipt.record(step, {"status": status, "body": answer}, started=started)
        if status != 202:
            raise RuntimeError(f"Launchplane refused {step}. See the receipt.")
        if isinstance(build := answer.get("build"), str) and re.fullmatch(r"ghcr.io/[a-z0-9/._-]+@sha256:[0-9a-f]{64}", build):
            self.images.add(build)
        return oid(answer.get("id"))

    def wait(self, step: str, number: int, *, timeout: float = 600) -> dict[str, Any]:
        started = monotonic()
        prior = None
        while monotonic() < started + timeout:
            self.guard()
            reply = self.reader.get(f"{LAUNCHPLANE_URL}/requests/{number}", timeout=30)
            reply.raise_for_status()
            body = reply.json()
            phase = (body["stands"], body.get("next_actor"), body.get("wait_reason"), body.get("error"))
            if phase != prior:
                self.receipt.record(step, {"request": number, "state": phase}, started=started)
                prior = phase
            if phase[0] == "done":
                self.receipt.record(step, body, started=started)
                return ticket(body, "answer")
            if phase[0] in {"failed", "cancelled", "replaced"}:
                self.receipt.record(step, body, started=started)
                raise RuntimeError(f"{step} ended as {phase[0]}. See the receipt.")
            sleep(2)
        raise TimeoutError(f"Launchplane did not finish {step} in {timeout:g} seconds.")

    def await_testing(self, product: str, run: int) -> dict[str, Any]:
        deadline = monotonic() + 300
        while monotonic() < deadline:
            self.guard()
            reply = self.reader.get(f"{LAUNCHPLANE_URL}/requests", timeout=30)
            reply.raise_for_status()
            rows = [row for group in reply.json().values() for row in group]
            found = [
                oid(row["id"]) for row in rows if (row["product"], row["lane"], str(row["run"])) == (product, "testing", str(run))
            ]
            if found:
                return self.wait("Testing follows main", max(found))
            sleep(5)
        reason = "Testing did not take the merged build by itself."
        raise TimeoutError(reason)

    def request_release(self, product: str, run: int, description: str, source: str) -> int:
        return self.admit(
            "request release", product, "testing", "move", {"run": run, "release_changes": description, "release_source": source}
        )

    # The request on Testing can finish while the version is still being checked on fresh data.
    def await_review(self, number: int) -> int:
        deadline = monotonic() + 900
        while monotonic() < deadline:
            opened = ticket(self.wait("tested release review", number), "release_review")
            if review := opened.get("review"):
                return oid(review)
            if check := opened.get("check"):
                self.wait("check on fresh data", oid(check), timeout=900)
            sleep(5)
        raise TimeoutError("The version did not pass on fresh data in time for its review.")

    def prepare_change(self, product: str, number: int) -> int:
        page = f"/products/{product}/changes/{number}"
        action = f"{page}/review"
        values = form(self.operator, page, action)
        deadline = monotonic() + 300
        while monotonic() < deadline:
            status, reply = self.post(action, values)
            if review := reply.get("review"):
                return oid(review)
            if status not in {409, 503} or reply.get("next_actor") not in {
                "Preview worker",
                "Git host",
                "CI",
                "CI or change author",
                "Launchplane",
            }:
                raise RuntimeError("Launchplane did not open the change review. See the receipt.")
            sleep(3)
        raise TimeoutError("Launchplane did not finish preparing the change review.")

    def approve_change(self, review: int, build: str, head: str) -> None:
        page = f"/change-reviews/{review}"
        action = f"{page}/approve"
        values = form(self.client, page, action)
        if values.get("build") != build or values.get("head") != head:
            raise RuntimeError("The Client's preview form did not bind the verified build and head.")
        status, reply = self.post(action, values, client=True)
        if status != 200 or reply.get("outcome") != "approved" or reply.get("landed"):
            raise RuntimeError("The Client decision did not record a separate preview approval.")

    def merge_change(self, product: str, number: int, head: str) -> str:
        action = f"/products/{product}/changes/{number}/merge"
        values = {"csrf_token": self.csrf(), "head": head}
        deadline = monotonic() + 130
        while monotonic() < deadline:
            try:
                status, reply = self.post(action, values)
            except requests.Timeout:
                sleep(3)
                continue
            if status == 200 and reply.get("outcome") in ("merged", "already_merged") and reply.get("landed"):
                return str(reply["landed"])
            retry = status == 503 or (status == 409 and reply.get("next_actor") in {"Git host", "Launchplane"})
            if not retry:
                raise RuntimeError("The approved preview did not merge. See the receipt.")
            sleep(3)
        raise TimeoutError("The outcome of the approved merge is still unknown.")

    def accept(self, review: int, build: str) -> int:
        action = f"/release-reviews/{review}/decision"
        shown = self.client.get(f"{LAUNCHPLANE_URL}/release-reviews/{review}", timeout=30)
        shown.raise_for_status()
        if build not in shown.text:
            raise RuntimeError("The release review did not show the expected build.")
        values = form(self.client, f"/release-reviews/{review}/accept", action)
        status, reply = self.post(action, {"csrf_token": values["csrf_token"], "decision": "accept"}, client=True)
        if status != 202 or reply.get("decision") != "accept":
            raise RuntimeError("The Client decision did not queue the release. See the receipt.")
        return oid(reply.get("request"))

    def rollback(self, product: str, current: int, *, earlier: int) -> int:
        status, reply = self.post(
            f"/lanes/{product}/production/rollback",
            {"csrf_token": self.csrf(), "number": str(current)},
            headers={"Idempotency-Key": str(uuid4())},
        )
        if status != 202:
            raise RuntimeError("Launchplane did not queue the rollback. See the receipt.")
        if oid(reply.get("rollback_to")) != earlier:
            raise RuntimeError("Launchplane did not select the Client-accepted baseline for rollback.")
        return oid(reply.get("request"))

    def csrf(self) -> str:
        home = self.operator.get(f"{LAUNCHPLANE_URL}/odoo", timeout=30)
        home.raise_for_status()
        csrf = re.search(r"""csrf_token\s*:\s*['"]([^'"]+)['"]""", home.text)
        if csrf is None:
            raise RuntimeError("The Director's session did not supply its request token.")
        return csrf[1]

    def first_live(self, product: str) -> None:
        self.guard()
        found = rpc(self.operator, "launchplane.product", "search", [[["name", "=", product]]])
        [number] = found["result"]
        changed = rpc(self.operator, "launchplane.product", "write", [[number], {"production_use": "first_live_release"}])
        if not changed.get("result"):
            raise RuntimeError("Launchplane did not record the Director's First live release selection.")
        self.receipt.record("first live release selected", {"product": product})

    def remove_fixture_images(self, repo: str) -> None:
        self.guard()
        on_scratch("docker info --format '{{.ID}}' >/dev/null")
        repository = f"ghcr.io/{repo.lower()}"
        listing = shlex.join(["docker", "image", "ls", "--digests", "--format", "{{.Repository}}@{{.Digest}}", repository])
        discovered = on_scratch(listing).splitlines()
        for image in sorted(self.images | set(discovered)):
            if not re.fullmatch(rf"{re.escape(repository)}@sha256:[0-9a-f]{{64}}", image):
                raise RuntimeError("The recorded build belongs to a different image repository.")
            quoted = shlex.quote(image)
            on_scratch(
                f"if docker image inspect {quoted} >/dev/null 2>&1; then docker image rm {quoted} >/dev/null; fi && "
                f"! docker image inspect {quoted} >/dev/null 2>&1"
            )
        if on_scratch(listing).splitlines():
            raise RuntimeError("Scratch still lists images for this fixture repository.")
        self.receipt.record("scratch fixture image readback", {"repository": repo, "left": []})
