import hashlib
import json
import os
import subprocess
import time
from functools import partial
from pathlib import Path
from threading import Event
from typing import cast, override
from uuid import uuid4

import requests
from odoo.modules import db
from odoo.tools import config

from launchplane.act import Cancelled, Lanes, NeedsOperator, Scope, Stopped, Waiting, settle
from launchplane.container_host import ContainerHost
from launchplane.control_gate import gate
from launchplane.control_release import (
    ADDRESS,
    HEALTH_PATH,
    ROOT,
    backup_name,
    is_control,
    private_web_url,
    read_route,
    route_file,
    route_text,
    web_name,
)
from launchplane.gate import Answer
from launchplane.instance import BACK_SOON, LaneBuild, LaneRoute, Verdict, WrittenRoute, web_address_of
from launchplane.judge import Judgement, Work
from launchplane.plan import Step, own_part_step, too_late_to_cancel
from launchplane.product import Product, ProductError
from launchplane.proxy import TraefikProxy
from launchplane.record import Interrupted
from launchplane.steps import Cancel, CannotPutBack, Done, MoveResult, Outcome, PutBack, Sent
from launchplane.steps import Event as HostEvent
from launchplane.telling import NOBODY, Said, Witness

from .requests import PREVIEW
from .store import RequestStore


def publish_backup(unsealed: Path, archive: Path) -> None:
    try:
        os.link(unsealed, archive)
    except FileExistsError:
        return
    descriptor = os.open(archive.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def snapshot(archive: Path, witness: Witness) -> None:
    if archive.is_file():
        return
    unsealed = archive.parent / f".{archive.stem}.{uuid4()}.partial"
    try:
        with unsealed.open("xb") as stream:
            # noinspection PyUnnecessaryCast
            [database] = cast(list[str], config["db_name"])
            db.dump(database, stream)  # pyright: ignore[reportUnknownMemberType]
            stream.flush()
            os.fsync(stream.fileno())
        witness.hold()
        publish_backup(unsealed, archive)
    except (OSError, subprocess.SubprocessError) as error:
        raise Stopped("Could not finish the Odoo control database and filestore backup.") from error
    finally:
        unsealed.unlink(missing_ok=True)


def identity(host: str) -> str | None:
    try:
        reply = requests.get(private_web_url(host) + HEALTH_PATH, timeout=3, allow_redirects=False)
        return reply.json()["build"] if reply.status_code == 200 else None
    except requests.RequestException, ValueError, KeyError:
        return None


def check_cancel(generation: str, witness: Witness) -> None:
    witness.hold()
    if witness.cancel_asked() and gate().abandon(ADDRESS, generation).verdict == Verdict.ABANDONED:
        raise Cancelled(PutBack())


def switch(build: str, web: str, generation: str, attempt: int, witness: Witness) -> None:
    check_cancel(generation, witness)
    if identity(web) != build:
        raise Waiting("The private control candidate must answer again before switching.")
    key = backup_name(generation, build)
    receipt = json.loads((ROOT / "results" / f"{key}.json").read_text())
    try:
        with (ROOT / "sealed" / f"{key}.zip").open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError as error:
        raise Stopped("The verified control backup is no longer readable.") from error
    if checksum != receipt["archive_sha256"]:
        raise Stopped("The control backup changed after verification.")
    sent = witness.write("switch the control address", Sent(web_address=ADDRESS, to=web))
    check_cancel(generation, witness)
    verdict = gate().switch(ADDRESS, generation, attempt, web, route_text(web, generation, attempt), route_file())
    if verdict.verdict == Verdict.ABANDONED:
        raise Cancelled(PutBack())
    if verdict != Answer(Verdict.COMMITTED, web):
        raise Waiting(f"The control gate did not commit {build}.")
    sent(Said.CHANGED, None)


def prepare(build: str, web: str, generation: str, witness: Witness) -> None:
    key = backup_name(generation, build)
    archive = ROOT / "backups" / f"{key}.zip"
    snapshot(archive, witness)
    receipt = ROOT / "results" / f"{key}.json"
    until = time.monotonic() + 180
    while time.monotonic() < until:
        check_cancel(generation, witness)
        if receipt.exists():
            result = json.loads(receipt.read_text())
            if reason := result.get("refused"):
                raise Stopped(str(reason))
            if result["build"] != build:
                raise Stopped("The checked image does not match the requested control build.")
            if identity(web) == build:
                return
        time.sleep(0.25)
    raise Waiting("Awaiting a verified restore and a healthy private control candidate.")


class ControlResult(MoveResult):
    backup: str | None


def finish_handoff(build: str, web: str, generation: str, witness: Witness, stopping: Event | None) -> None:
    if gate().verdict(ADDRESS, generation) != Answer(Verdict.COMMITTED, web):
        raise Stopped("The control gate names a different candidate.")
    until = time.monotonic() + 60
    while os.environ.get("LAUNCHPLANE_CONTROL_SLOT") != generation or identity("lp-control-proxy") != build:
        witness.hold()
        if time.monotonic() >= until:
            raise Waiting("The gate committed. Waiting for the selected control web and executor.")
        if stopping is None:
            time.sleep(0.2)
        elif stopping.wait(0.2):
            raise Interrupted("The control gate committed. Its selected executor will finish the request.")
    route = read_route(Path(route_file()))
    if route.web != web or route.generation != generation:
        raise Waiting("The selected web and the control route stamp must agree.")
    written = WrittenRoute(web, route.written_at, route.text, f"{route.generation} {route.attempt}")
    witness.look(LaneRoute(None, written), [])


def move_control(target: LaneBuild, generation: str, attempt: int, witness: Witness, stopping: Event | None = None) -> MoveResult:
    build = target.build
    web = web_name(generation)
    verdict = gate().verdict(ADDRESS, generation)
    if verdict.verdict == Verdict.ABANDONED:
        raise Cancelled(PutBack())
    if verdict.verdict == Verdict.NONE and identity("lp-control-proxy") == build:
        selected = read_route(Path(route_file()))
        if os.environ.get("LAUNCHPLANE_CONTROL_SLOT") != selected.generation:
            raise Waiting("The serving control web is waiting for its matching executor.")
        web = selected.web
        outcome = Outcome.UNCHANGED
    else:
        if verdict.verdict == Verdict.NONE:
            check_cancel(generation, witness)
            prepare(build, web, generation, witness)
            switch(build, web, generation, attempt, witness)
        finish_handoff(build, web, generation, witness, stopping)
        outcome = Outcome.SWITCHED
    return ControlResult(
        backup=backup_name(generation, build) if outcome == Outcome.SWITCHED else None,
        product=target.product,
        lane=target.lane,
        build=build,
        web_address=ADDRESS,
        outcome=outcome,
        container_receiving_visitors=web,
    )


class BedLanes(Lanes):
    stopping: Event | None = None

    def __init__(self, host: ContainerHost, proxy: TraefikProxy, store: RequestStore) -> None:
        super().__init__(host, proxy, store.product, read_move_product=store.product_for_move)
        self.store = store

    @override
    def move(
        self, target: LaneBuild, generation: str, attempt: int, witness: Witness = NOBODY, *, recover_first: bool = False
    ) -> MoveResult:
        if is_control(target.product, target.lane):
            return move_control(target, generation, attempt, witness, self.stopping)
        preview = bool(PREVIEW.fullmatch(target.lane))
        if preview and witness.cancel_asked():
            address = web_address_of(target.product, target.lane)
            if self.gate(witness).abandon(address, generation).verdict is Verdict.ABANDONED:
                try:
                    self.operation_product(target.product, generation)
                except ProductError:
                    return self.put_back_preview(target, generation, attempt, witness)
        elif preview:
            self.read(
                Scope(lane=(target.product, target.lane)),
                select=partial(self.store.prove_preview, generation, target=target),
            )
        return super().move(target, generation, attempt, witness, recover_first=preview and target.published)

    def put_back_preview(self, target: LaneBuild, generation: str, attempt: int, witness: Witness) -> MoveResult:
        product = Product()

        def next_step(judged: Judgement, done: tuple[HostEvent, ...], _cancel: Cancel | None) -> Step[PutBack] | CannotPutBack:
            lane = judged.lane
            if BACK_SOON in lane.route.names and lane.route.installed_by.partition(" ")[0] == generation:
                raise NeedsOperator("Restore the preview registration before bringing its original data back from maintenance.")
            move = self.release(judged, done, target, product, generation, attempt, witness)
            return own_part_step(move, repairs=True) or Done(PutBack())

        return settle(*self.judging(target.product, target.lane, product, Work.MOVE), next_step, self.take, witness)

    @override
    def abandon(self, product: str, lane: str, generation: str) -> str | None:
        if is_control(product, lane):
            return too_late_to_cancel(ADDRESS) if gate().abandon(ADDRESS, generation).verdict == Verdict.COMMITTED else None
        return super().abandon(product, lane, generation)

    @override
    def fence(self, product: str, lane: str, generation: str, attempt: int, by: Witness = NOBODY) -> Answer:
        if is_control(product, lane):
            return gate().fence(ADDRESS, generation, attempt)
        return super().fence(product, lane, generation, attempt, by)

    @override
    def clean_up(self, product: str, lane: str, generation: str, attempt: int, by: Witness = NOBODY, *, logins: bool) -> list[str]:
        if is_control(product, lane):
            return []
        return super().clean_up(product, lane, generation, attempt, by, logins=logins)
