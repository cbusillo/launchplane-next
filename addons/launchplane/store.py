import os
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from odoo import api, fields, models
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from odoo.sql_db import connection_info_for  # pyright: ignore[reportUnknownVariableType]

# noinspection PyUnresolvedReferences
from psycopg2 import OperationalError  # pyright: ignore[reportMissingModuleSource]
from psycopg2.extensions import make_dsn  # pyright: ignore[reportMissingModuleSource]

import launchplane.git_host as git_host
from launchplane.act import NeedsOperator
from launchplane.control_release import DIGEST, is_control
from launchplane.docker_answers import inventory_time_left
from launchplane.git_host import GitHostError, NotABuild
from launchplane.instance import BACK_SOON, LaneBuild, Reading, Verdict
from launchplane.judge import Work
from launchplane.product import Product, ProductError
from launchplane.record import (
    ENDED,
    GIVEN_UP,
    MINUTES_AN_ENDED_REQUEST_IS_SHOWN,
    Asked,
    Gate,
    Held,
    Interrupted,
    Kept,
    RecordError,
    Refused,
    Reply,
    Request,
    Stands,
    Taken,
    key_digest,
    key_reused,
    lane_turn,
    said,
)
from launchplane.secret_boundary import JsonValue
from launchplane.steps import Command, PutBack, Sent, Stop
from launchplane.worker import SECONDS_BEFORE_TAKING_UP_AGAIN
from launchplane.workflow import Publisher

from .description import product_description
from .provenance import resolve
from .reports import Product as ProductRecord
from .requests import AttemptRecord, EventRecord, MoveRequest, RequestKey, as_request, readable_links, records, with_history
from .status import lane_owners


def lock_requests(rows: models.BaseModel) -> None:
    rows.env.cr.execute("SELECT id FROM launchplane_request WHERE id = ANY(%s) ORDER BY id FOR UPDATE", [rows.ids])  # pyright: ignore[reportUnknownMemberType]
    rows.invalidate_recordset()


def requested_build(asked: Asked, description: Product) -> str | tuple[Publisher, int] | Stop:
    if is_control(asked.product, asked.lane):
        if (
            not os.getenv("LAUNCHPLANE_CONTROL_BUILD")
            or not asked.build
            or not DIGEST.fullmatch(asked.build)
            or asked.run is not None
        ):
            raise ProductError("Control self-release needs its enrolled deployment and an immutable image ID.")
        return asked.build
    return description.named_build(asked.product, asked.build, asked.run)


class RequestStore:
    def __init__(
        self,
        registry: Registry,
        gate: Gate,
        reader: api.Environment | None = None,
        *,
        inventory_deadline: float | None = None,
        host_id: int | None = None,
        default: bool = False,
    ) -> None:
        self.registry = registry
        self.gate = gate
        self.reader = reader
        self.inventory_deadline = inventory_deadline
        self.host_id = host_id
        self.default = default

    def on_host(self) -> fields.Domain:
        unassigned = fields.Domain("host_id", "=", False)
        lane_host = fields.Domain("lane_id.host_id", "=", self.host_id or False)
        if self.host_id is None:
            return unassigned & (fields.Domain("lane_id", "=", False) | lane_host)
        if self.default:
            lane_host |= fields.Domain("lane_id", "=", False) | fields.Domain("lane_id.host_id", "=", False)
        return fields.Domain("host_id", "=", self.host_id) | (unassigned & lane_host)

    @contextmanager
    def transaction(self) -> Generator[api.Environment]:
        try:
            with self.registry.cursor() as cr:
                cr.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")  # pyright: ignore[reportUnknownMemberType]
                if self.inventory_deadline is not None:
                    remaining = inventory_time_left(self.inventory_deadline, "reading requests")
                    cr.execute("SELECT set_config('statement_timeout', %s, true)", (f"{max(1, int(remaining * 1000))}ms",))  # pyright: ignore[reportUnknownMemberType]
                yield self.reader(cr=cr) if self.reader is not None else api.Environment(cr, SUPERUSER_ID, {})
        except OperationalError as error:
            raise RecordError("Launchplane's record could not be reached while processing a request.") from error

    @staticmethod
    def registration(env: api.Environment, name: str, verified_id: int | None = None) -> ProductRecord:
        row = records(env, ProductRecord).search([("name", "=", name)], limit=1)
        if not row:
            raise ProductError("The product has no description in Launchplane.")
        if verified_id is not None and row.id != verified_id:
            raise Refused("The product registration changed during verification. Retry the move.")
        return row

    @staticmethod
    def description(row: ProductRecord) -> Product:
        try:
            return product_description(row["description"])
        except ProductError as error:
            raise ProductError(
                f"Correct the invalid description of {row.name} in its Launchplane product record. {error}"
            ) from error

    def product(self, name: str) -> Product:
        with self.transaction() as env:
            return self.description(self.registration(env, name))

    @staticmethod
    def replay(env: api.Environment, digest: str | None, asked: Asked, product: ProductRecord) -> Request | None:
        keys = records(env, RequestKey)
        row: MoveRequest = keys.search([("digest", "=", digest)], limit=1)["request_id"]
        if not row:
            return None
        if row["product_id"] != product:
            raise Refused("This key belongs to a different product registration. Use a new key.")
        kept = as_request(row)
        if kept.asked().named() != asked.named():
            raise key_reused(kept)
        return kept

    def product_for_move(self, generation: str) -> Product:
        with self.transaction() as env:
            row = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)["product_id"]
            if not row:
                raise ProductError("The registration that requested this move no longer exists.")
            return self.description(row)

    def prove_preview(self, generation: str, reading: Reading, target: LaneBuild) -> Reading:
        with self.transaction() as env:
            request = records(env, MoveRequest).search([("generation", "=", generation)], limit=1)
            if not request or not request["lane_id"] or not request["product_id"]:
                raise NeedsOperator("The preview has no request bound to its original product and lane registration.")
            resolved = resolve(env, reading, None)
            owners = lane_owners(resolved.reading, resolved.owners)
            product, lane = target.product, target.lane
            key = (product, lane)
            owner = owners.get(key)
            if owner is not None and owner != request["product_id"].id:
                raise NeedsOperator(f"The preview at {lane}.{product}.test belongs to a different product registration.")
            if key in owners and owner is None:
                raise NeedsOperator(
                    f"Scratch cannot prove that the existing resources at {lane}.{product}.test belong to this registration."
                )
            found = resolved.reading.lane(product, lane)
            if found.route.names - {BACK_SOON, *(part.container for part in found.instances)}:
                raise NeedsOperator(f"Scratch cannot identify the preview instance routed at {found.web_address}.")
            if any(
                part.generation == generation and (part.other_image is not None or part.build != target.build)
                for part in found.instances
            ):
                raise NeedsOperator(f"The preview at {found.web_address} has a candidate whose image cannot be confirmed.")
            return resolved.reading

    def admit(self, asked: Asked, by: int, key: str) -> Request:
        self.gate.refuse(*said(asked))
        digest = key_digest(key)
        source: Publisher | None = None
        build = asked.build
        verified_product_id: int | None = None
        if asked.run is not None:
            with self.transaction() as env:
                product = self.registration(env, asked.product)
                verified_product_id = product["id"]
                if previous := self.replay(env, digest, asked, product):
                    return previous
                named = requested_build(asked, self.description(product))
            if not isinstance(named, tuple):
                raise NotABuild(named.reason if isinstance(named, Stop) else "This product takes a literal build.")
            publisher, number = named
            source = publisher
            try:
                build = git_host.published_build(publisher, number)
            except GitHostError:
                with self.transaction() as env:
                    if previous := self.replay(env, digest, asked, self.registration(env, asked.product, verified_product_id)):
                        return previous
                raise
            self.gate.refuse(build)

        return self.keep(asked, by, digest, build, source, verified_product_id)

    def keep(
        self, asked: Asked, by: int, digest: str | None, build: str | None, source: Publisher | None, verified_product_id: int | None
    ) -> Request:
        with self.transaction() as env:
            env.cr.execute("SELECT pg_advisory_xact_lock(1, hashtext(%s))", [digest])  # pyright: ignore[reportUnknownMemberType]
            product = self.registration(env, asked.product, verified_product_id)
            if previous := self.replay(env, digest, asked, product):
                return previous
            description = self.description(product)
            if asked.work is Work.MOVE or (is_control(asked.product, asked.lane) and asked.work is not Work.COPY):
                named = requested_build(asked, description)
                if isinstance(named, Stop):
                    raise NotABuild(named.reason)
                if isinstance(named, tuple) and named[0] != source:
                    raise Refused("The publisher changed during verification. Retry the move.")
            env.cr.execute("SELECT pg_advisory_xact_lock(2, hashtext(%s))", [f"{asked.product}/{asked.lane}"])  # pyright: ignore[reportUnknownMemberType]
            model = records(env, MoveRequest)
            lane = [("product", "=", asked.product), ("lane", "=", asked.lane)]
            active = model.search([*lane, ("stands", "in", ["working", "waiting"])], order="id")
            lock_requests(active)
            run = str(asked.run) if asked.run is not None else False
            verified = asked.model_copy(update={"build": build})
            matching = active.filtered(
                lambda r: (
                    r["product_id"] == product
                    and r.stands in ("working", "waiting")
                    and not r.cancel_asked_at
                    and as_request(r).asked() == verified
                )
            )[:1]
            if not matching:
                waiting = active.filtered(lambda r: r.stands == "waiting")
                waiting.write({"stands": "replaced", "ended_at": datetime.now(UTC).replace(tzinfo=None)})
                waiting.flush_recordset(["stands"])
                lanes = env["launchplane.lane.registration"]
                registration = lanes.search([("product_id", "=", product.id), ("name", "=", asked.lane)], limit=1)
                if not registration:
                    if not self.matches_host(product["host_id"].id):
                        raise Refused("The product's host changed during admission. Retry the request.")
                    registration = lanes.create({"product_id": product.id, "name": asked.lane, "host_id": self.host_id or False})
                elif not self.matches_host(registration["host_id"].id):
                    raise Refused("The lane's host changed during admission. Retry the request.")
                elif not registration["host_id"] and self.host_id:
                    registration.write({"host_id": self.host_id})
                matching = model.create(
                    asked.model_dump(mode="json")
                    | {
                        "build": build,
                        "run": run,
                        "asked_by_id": by,
                        "asked_by": self.gate.clean(env["res.users"].browse(by)["login"] or None),
                        "lane_id": registration.id,
                        "host_id": registration["host_id"].id or False,
                        "product_id": product.id,
                    }
                )
                waiting.filtered(lambda r: r["product_id"] == product).replaced_by_id = matching
            records(env, RequestKey).create({"digest": digest, "request_id": matching.id})
            return as_request(matching)

    def matches_host(self, assigned: int | bool) -> bool:
        return assigned == (self.host_id or False) or (self.default and assigned is False)

    def read(self, request: int) -> Kept | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request).exists()
            return with_history(row) if row else None

    def unfinished(self) -> list[Kept]:
        with self.transaction() as env:
            rows = records(env, MoveRequest).search([*self.on_host(), ("stands", "in", ["waiting", "working"])])
            links = readable_links(rows)
            return [with_history(row, links=links) for row in rows]

    def working(self) -> dict[tuple[str, str], Work]:
        with self.transaction() as env:
            rows = records(env, MoveRequest).search([*self.on_host(), ("stands", "=", "working")])
            return {(str(row.product), str(row.lane)): Work(row.work) for row in rows}

    def recent_cancels(self) -> list[Request]:
        since = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=MINUTES_AN_ENDED_REQUEST_IS_SHOWN)
        with self.transaction() as env:
            rows = records(env, MoveRequest).search(
                [*self.on_host(), ("ended_at", ">", since), "|", ("cancel_asked_at", "!=", False), ("stands", "=", "replaced")],
                order="id",
            )
            links = readable_links(rows)
            return [as_request(row, links=links) for row in rows]

    def next_up(self) -> list[Request]:
        with self.transaction() as env:
            rows = records(env, MoveRequest).search([*self.on_host(), ("stands", "in", ["working", "waiting"])], order="id")
            now = datetime.now(UTC).replace(tzinfo=None)
            heads = [lane[0] for lane in rows.grouped(lambda r: (r.product, r.lane)).values()]
            ready = [row for row in heads if not row.retry_at or row.retry_at <= now]
            ready.sort(key=lambda row: (row.retry_at or row["create_date"], row.id))
            return [as_request(row) for row in ready]

    def turn(self, product: str, lane: str) -> AbstractContextManager[Held | None]:
        # noinspection PyUnnecessaryCast
        parameters = cast(dict[str, str], connection_info_for(self.registry.db_name)[1])
        return lane_turn(make_dsn(**parameters), product, lane)

    def take_up(self, request: int) -> Taken | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request)
            lock_requests(row)
            now = datetime.now(UTC).replace(tzinfo=None)
            if row.stands not in ("working", "waiting") or (row.retry_at and row.retry_at > now):
                return None
            again = row.stands == "working"
            history: AttemptRecord = row["attempt_ids"]
            history.filtered(lambda a: not a.ended).write(
                {"ended": "interrupted", "ended_at": datetime.now(UTC).replace(tzinfo=None)}
            )
            row.write({"stands": "working", "retry_at": False})
            attempt = records(env, AttemptRecord).create({"request_id": request})
            return Taken(attempt["id"], again)

    @contextmanager
    def open_attempt(self, attempt: int) -> Generator[AttemptRecord]:
        with self.transaction() as env:
            row = records(env, AttemptRecord).browse(attempt)
            lock_requests(row["request_id"])
            row.invalidate_recordset()
            if row.ended:
                raise Interrupted(f"Attempt {attempt} has ended. Its worker must stop.")
            yield row

    def leave_open(self, attempt: int, why: str, *, needs_operator: bool = False) -> None:
        with self.open_attempt(attempt) as row:
            row.write({"ended": "unfinished", "ended_at": datetime.now(UTC).replace(tzinfo=None)})
            request = row["request_id"]
            error = self.gate.clean(why)
            now = datetime.now(UTC).replace(tzinfo=None)
            since = request.waiting_since if request.error == error and request.waiting_since else now
            request.write(
                {
                    "error": error,
                    "waiting_since": since,
                    "needs_operator": needs_operator,
                    "retry_at": now + timedelta(seconds=SECONDS_BEFORE_TAKING_UP_AGAIN),
                }
            )

    def note(self, attempt: int, did: str, error: str | None) -> None:
        with self.open_attempt(attempt) as row:
            records(row.env, EventRecord).create(
                {"attempt_id": row.id, "did": self.gate.clean(did), "error": self.gate.clean(error)}
            )

    def about_to(self, attempt: int, did: str, action: Sent | Command) -> int:
        with self.open_attempt(attempt) as row:
            event = records(row.env, EventRecord).create(
                {
                    "attempt_id": row.id,
                    "did": self.gate.clean(did),
                    "action": self.gate.clean(action.model_dump(mode="json")),
                }
            )
            return event["id"]

    def complete(self, attempt: int, line: int, outcome: Reply, error: str | None = None) -> None:
        with self.open_attempt(attempt) as row:
            event = records(row.env, EventRecord).browse(line)
            if event["attempt_id"]["request_id"] != row["request_id"]:
                raise Interrupted("The host command belongs to another request.")
            # noinspection PyUnnecessaryCast
            previous = cast(dict[str, JsonValue], event["outcome"] or {})
            event.write(
                {
                    "outcome": self.gate.clean(previous | outcome.model_dump(mode="json", exclude_unset=True)),
                    "error": self.gate.clean(error) or event.error,
                }
            )

    def end(
        self, attempt: int, stands: Stands, answer: dict[str, Any] | None, error: str | None, *, decided: Verdict | None = None
    ) -> bool:
        with self.open_attempt(attempt) as row:
            request: MoveRequest = row["request_id"]
            if request.work == Work.MOVE and request.cancel_asked_at and decided not in (Verdict.COMMITTED, Verdict.ABANDONED):
                return False
            now = datetime.now(UTC).replace(tzinfo=None)
            row.write({"ended": stands.value, "ended_at": now})
            request.write(
                {
                    "stands": stands.value,
                    "answer": self.gate.clean(answer),
                    "error": self.gate.clean(error),
                    "ended_at": now,
                    "release_verdict": decided.value if request.work == Work.MOVE and decided else None,
                }
            )
            return True

    def cancel(self, request: int, by: int) -> Request | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request).exists()
            if not row:
                return None
            lock_requests(row)
            if row.stands not in ENDED and not row.cancel_asked_at:
                now = datetime.now(UTC).replace(tzinfo=None)
                values: dict[str, Any] = {
                    "cancel_asked_at": now,
                    "cancel_asked_by_id": by,
                    "cancel_asked_by": self.gate.clean(env["res.users"].browse(by)["login"] or None),
                    "retry_at": False,
                }
                if row.stands == "waiting":
                    values.update(stands="cancelled", ended_at=now, answer=PutBack().model_dump())
                row.write(values)
            return as_request(row)

    def cancel_asked(self, request: int) -> bool:
        with self.transaction() as env:
            return bool(records(env, MoveRequest).browse(request).cancel_asked_at)

    def refuse_cancel(self, request: int, why: str) -> None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request)
            lock_requests(row)
            if not row.cancel_refused:
                row.write({"cancel_refused": self.gate.clean(why)})

    def give_up(self, request: int, last: int, *, interrupted: bool = False) -> Request | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request)
            lock_requests(row)
            attempts: AttemptRecord = row["attempt_ids"]
            if row.stands != "working" or row.cancel_asked_at or attempts[-1:].id != last:
                return None
            unfinished = attempts.filtered(lambda attempt: not attempt.ended)
            if unfinished and (not interrupted or unfinished != attempts[-1:]):
                return None
            now = datetime.now(UTC).replace(tzinfo=None)
            unfinished.write({"ended": "interrupted", "ended_at": now})
            row.write({"stands": "failed", "error": GIVEN_UP, "ended_at": now})
            return as_request(row)
