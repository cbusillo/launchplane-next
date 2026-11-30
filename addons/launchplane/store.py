import os
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import psycopg2  # pyright: ignore[reportMissingModuleSource]
from odoo import api, models
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from odoo.sql_db import connection_info_for  # pyright: ignore[reportUnknownVariableType]
from psycopg2.extensions import make_dsn  # pyright: ignore[reportMissingModuleSource]
from pydantic import ValidationError

from launchplane.control_release import DIGEST, is_control
from launchplane.instance import Verdict
from launchplane.judge import Work
from launchplane.product import Product, ProductError
from launchplane.record import (
    ENDED,
    MINUTES_AN_ENDED_REQUEST_IS_SHOWN,
    Asked,
    Gate,
    Held,
    Interrupted,
    Kept,
    RecordError,
    Reply,
    Request,
    Stands,
    Taken,
    key_digest,
    key_reused,
    lane_turn,
    said,
)
from launchplane.steps import Command, PutBack, Sent, Stop

from .requests import AttemptRecord, EventRecord, MoveRequest, ProductRecord, RequestKey, as_request, records, with_history


def lock_requests(rows: models.BaseModel) -> None:
    rows.env.cr.execute("SELECT id FROM launchplane_request WHERE id = ANY(%s) ORDER BY id FOR UPDATE", [rows.ids])  # pyright: ignore[reportUnknownMemberType]
    rows.invalidate_recordset()


def product_description(row: ProductRecord) -> Product:
    try:
        return Product.model_validate(row["description"] or {})
    except ValidationError as error:
        raise ProductError(f"Correct the invalid description of {row.name} in its Launchplane product record.") from error


class RequestStore:
    def __init__(self, registry: Registry, gate: Gate) -> None:
        self.registry = registry
        self.gate = gate

    @contextmanager
    def transaction(self) -> Generator[api.Environment]:
        try:
            with self.registry.cursor() as cr:
                cr.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")  # pyright: ignore[reportUnknownMemberType]
                yield api.Environment(cr, SUPERUSER_ID, {})
        except psycopg2.OperationalError as error:
            raise RecordError("Launchplane's record could not be reached while processing a request.") from error

    def product(self, name: str) -> Product:
        with self.transaction() as env:
            row = records(env, ProductRecord).search([("name", "=", name)], limit=1)
            if not row:
                raise ProductError("The product has no description in Launchplane.")
            return product_description(row)

    def admit(self, asked: Asked, by: str, key: str) -> Request:
        self.gate.refuse(*said(asked), by)
        digest = key_digest(key)
        with self.transaction() as env:
            env.cr.execute("SELECT pg_advisory_xact_lock(1, hashtext(%s))", [digest])  # pyright: ignore[reportUnknownMemberType]
            keys = records(env, RequestKey)
            previous: MoveRequest = keys.search([("digest", "=", digest)], limit=1)["request_id"]
            if previous:
                answer = as_request(previous)
                if answer.asked().named() != asked.named():
                    raise key_reused(answer)
                return answer
            product = records(env, ProductRecord).search([("name", "=", asked.product)], limit=1)
            if not product:
                raise ProductError("The product has no description in Launchplane.")
            description = product_description(product)
            if is_control(asked.product, asked.lane) and asked.work is not Work.COPY:
                if not os.getenv("LAUNCHPLANE_CONTROL_BUILD") or not DIGEST.fullmatch(asked.build or ""):
                    raise ProductError("Control self-release needs its enrolled deployment and an immutable image ID.")
            elif asked.work == Work.MOVE and (
                description.odoo or isinstance(description.named_build(asked.product, asked.build), Stop)
            ):
                raise ProductError("This website move requires a website that takes a literal build.")
            env.cr.execute("SELECT pg_advisory_xact_lock(2, hashtext(%s))", [f"{asked.product}/{asked.lane}"])  # pyright: ignore[reportUnknownMemberType]
            model = records(env, MoveRequest)
            lane = [("product", "=", asked.product), ("lane", "=", asked.lane)]
            active = model.search([*lane, ("stands", "in", ["working", "waiting"])], order="id")
            lock_requests(active)
            matching = active.filtered(
                lambda r: r.stands in ("working", "waiting") and not r.cancel_asked_at and as_request(r).asked() == asked
            )[:1]
            if not matching:
                waiting = active.filtered(lambda r: r.stands == "waiting")
                waiting.write({"stands": "replaced", "ended_at": datetime.now(UTC).replace(tzinfo=None)})
                waiting.flush_recordset(["stands"])
                matching = model.create(asked.model_dump(mode="json", exclude={"run"}) | {"asked_by": by})
                waiting.replaced_by_id = matching
            keys.create({"digest": digest, "request_id": matching.id})
            return as_request(matching)

    def read(self, request: int) -> Kept | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request).exists()
            return with_history(row) if row else None

    def unfinished(self) -> list[Kept]:
        with self.transaction() as env:
            rows = records(env, MoveRequest).search([("stands", "in", ["waiting", "working"])])
            return [with_history(r) for r in rows]

    def recently_ended(self) -> list[Request]:
        with self.transaction() as env:
            rows = records(env, MoveRequest).search([("stands", "in", ENDED)], order="ended_at desc, id desc", limit=20)
            return [as_request(r) for r in rows]

    def ended_lately(self) -> list[Kept]:
        since = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=MINUTES_AN_ENDED_REQUEST_IS_SHOWN)
        with self.transaction() as env:
            rows = records(env, MoveRequest).search([("ended_at", ">", since)], order="ended_at desc, id desc")
            seen: set[tuple[str, str]] = set()
            kept: list[Kept] = []
            for row in rows:
                lane = (str(row.product), str(row.lane))
                if row.stands == "replaced":
                    kept.append(with_history(row))
                    continue
                if lane not in seen or row.cancel_asked_at:
                    kept.append(with_history(row))
                seen.add(lane)
            return sorted(kept, key=lambda entry: entry.id)

    def next_up(self) -> list[Request]:
        with self.transaction() as env:
            rows = records(env, MoveRequest).search([("stands", "in", ["working", "waiting"])], order="id")
            return [as_request(lane[0]) for lane in rows.grouped(lambda r: (r.product, r.lane)).values()]

    def turn(self, product: str, lane: str) -> AbstractContextManager[Held | None]:
        # noinspection PyUnnecessaryCast
        parameters = cast(dict[str, str], connection_info_for(self.registry.db_name)[1])
        return lane_turn(make_dsn(**parameters), self.gate, product, lane)

    def take_up(self, request: int) -> Taken | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request)
            lock_requests(row)
            if row.stands not in ("working", "waiting"):
                return None
            again = row.stands == "working"
            history: AttemptRecord = row["attempt_ids"]
            history.filtered(lambda a: not a.ended).write(
                {"ended": "interrupted", "ended_at": datetime.now(UTC).replace(tzinfo=None)}
            )
            row.stands = "working"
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

    def leave_open(self, attempt: int, why: str) -> None:
        with self.open_attempt(attempt) as row:
            row.write({"ended": "unfinished", "ended_at": datetime.now(UTC).replace(tzinfo=None)})
            row["request_id"].write({"error": self.gate.clean(why)})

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
            event.write(
                {
                    "outcome": (event["outcome"] or {}) | outcome.model_dump(mode="json", exclude_unset=True),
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

    def cancel(self, request: int, by: str) -> Request | None:
        with self.transaction() as env:
            row = records(env, MoveRequest).browse(request).exists()
            if not row:
                return None
            lock_requests(row)
            if row.stands not in ENDED and not row.cancel_asked_at:
                now = datetime.now(UTC).replace(tzinfo=None)
                values: dict[str, Any] = {"cancel_asked_at": now, "cancel_asked_by": by}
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
