from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from odoo import api, fields
from pydantic import ValidationError

from launchplane.act import LaneDescription
from launchplane.instance import DataSet, Reading, WrittenRoute, data_network_name, data_volume_name
from launchplane.product import Product, ProductError
from launchplane.steps import Check, CreateDataSetNetwork, CreateDataSetVolume
from launchplane.telling import named

from .requests import EventRecord, MoveRequest, applied_to_lane, records
from .status import Owners, host_generations, lane_owners, select_products

type Stamp = tuple[str, str, str]
type Window = tuple[datetime, datetime]


@dataclass(frozen=True)
class ResolvedInventory:
    reading: Reading
    owners: Owners
    settings: dict[tuple[str, str], LaneDescription]


def creation_notes(data: DataSet) -> dict[str, str]:
    if not data.lane or len(data.networks) != 1 or data.networks[0].name != data_network_name(data.data_set):
        return {}
    return {
        volume: named(CreateDataSetVolume(data.product, data.lane, data.data_set, files=files))
        for files, volumes in ((False, data.volumes), (True, data.files))
        for volume in volumes
        if volume == data_volume_name(data.data_set, files)
    }


def recorded_volume(created: datetime | None, windows: list[Window]) -> bool:
    if created is None or created.tzinfo is None:
        return False
    # Docker reports local-volume creation to the second. Odoo records UTC.
    second = created.astimezone(UTC).replace(tzinfo=None, microsecond=0)
    return any(start.replace(microsecond=0) <= second <= end for start, end in windows)


def prove_volumes(env: api.Environment, reading: Reading, rows: dict[Stamp, MoveRequest], owners: Owners) -> Reading:
    notes = {
        (data.product, data.lane, data.data_set): creation_notes(data) for data in reading.parts.data_sets if data.unstamped_volumes
    }
    if not notes:
        return reading
    events = records(env, EventRecord).search(
        [
            ("attempt_id.request_id.product_id", "in", list(set(owners.values()))),
            ("saved_did", "in", [note for volumes in notes.values() for note in volumes.values()]),
            ("saved_error", "=", False),
        ]
    )
    windows: dict[tuple[int, str, str, str], list[Window]] = defaultdict(list)
    for event in events:
        attempt = event["attempt_id"]
        request = attempt["request_id"]
        key = (request["product_id"].id, request["product"], request["lane"], str(event.did))
        windows[key].append((attempt["create_date"], event["create_date"]))

    def proven(data: DataSet) -> DataSet:
        if not data.unstamped_volumes or not data.lane or not isinstance(data.generation, str):
            return data
        stamp = (data.product, data.lane, data.generation)
        row = rows.get(stamp)
        product_id = owners.get(stamp)
        if (
            not row
            or product_id is None
            or named(CreateDataSetNetwork(data.product, data.lane, data.data_set)) not in successful_notes(row)
        ):
            return data
        expected = notes[data.product, data.lane, data.data_set]
        for volume, created in data.unstamped_volumes.items():
            if volume not in expected or not recorded_volume(
                created, windows[product_id, data.product, data.lane, expected[volume]]
            ):
                return data
        return data.model_copy(update={"other_generations": tuple(g for g in data.other_generations if g is not None)})

    return replace(reading, on_host=replace(reading.parts, data_sets=[proven(data) for data in reading.parts.data_sets]))


def successful_notes(row: MoveRequest) -> set[str]:
    return {str(event["did"]) for event in row["attempt_ids"]["event_ids"] if not event["error"]}


def checked_path(row: MoveRequest, container: str) -> str | None:
    prefix = named(Check(container, ""))
    paths = {note.removeprefix(prefix) for note in successful_notes(row) if note.startswith(prefix)}
    if len(paths) == 1:
        try:
            return Product(health_path=paths.pop()).health_path
        except ValidationError:
            return None
    return None


def testing_description(description: Product | ProductError | None, row: MoveRequest | None) -> Product | ProductError | None:
    if not row or not isinstance(description, Product):
        return description
    try:
        return description.with_lane_settings(str(row.lane), applied_to_lane(row))
    except ValueError as error:
        return ProductError(str(error))


def resolve(env: api.Environment, reading: Reading, products: set[int] | None) -> ResolvedInventory:
    domain = fields.Domain("generation", "in", sorted(host_generations(reading)))
    if products is not None:
        domain &= fields.Domain("product_id", "in", sorted(products))
    found = records(env(su=True), MoveRequest).search(domain)
    rows = {(str(r.product), str(r.lane), str(r.generation)): r for r in found}
    owners: Owners = {stamp: r["product_id"].id for stamp, r in rows.items() if r["product_id"]}
    reading = prove_volumes(found.env, reading, rows, owners)
    if products is not None:
        reading = select_products(reading, owners)
    descriptions: dict[int, Product | ProductError] = {}
    for product in found["product_id"]:
        try:
            descriptions[product.id] = Product.model_validate(product["description"] or {})
        except ValidationError:
            descriptions[product.id] = ProductError("The product registration has an invalid description.")
    lanes = lane_owners(reading, owners)
    settings: dict[tuple[str, str], LaneDescription] = {}
    for key in reading.lanes():
        lane = reading.lane(*key)
        active = lane.active
        target = lane.route.sends_visitors_to
        row = None
        product_id = lanes.get(key)
        if active is not None:
            row = rows.get((*key, active.generation)) if isinstance(active.generation, str) else None
            product_id = row["product_id"].id if row else None
        elif isinstance(route := lane.route.file, WrittenRoute) and route.by and route.container == target:
            row = rows.get((*key, route.by.partition(" ")[0]))
        description = descriptions.get(product_id) if product_id else None
        if key[1] != "production":
            description = testing_description(description, row)
        if active and isinstance(description, Product):
            path = description.health_path
        else:
            path = checked_path(row, target) if row and target else None
        settings[key] = LaneDescription(description or ProductError("No current registration describes these host resources."), path)
    return ResolvedInventory(reading, owners, settings)
