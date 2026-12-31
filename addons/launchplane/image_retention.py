import logging
from collections.abc import Mapping
from contextlib import closing
from functools import partial
from os import environ
from threading import Event

from docker.errors import DockerException
from odoo import api, fields
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import OperationalError

from launchplane.docker_answers import ContainerHostError
from launchplane.instance import Verdict
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.record import ENDED, Refused, Stands

from .boundary import process_secrets
from .hosts import Host, discover_hosts
from .reports import Product
from .requests import MoveRequest, records
from .reviews import ReleaseReview
from .store import NoEarlierAcceptance, RequestStore

_logger = logging.getLogger(__name__)
type Owners = Mapping[str, set[int]]


def image_owners(env: api.Environment) -> Owners:
    owners: dict[str, set[int]] = {}
    for product in records(env, Product).search([]):
        try:
            source = RequestStore.description(product).publishing_source
        except ProductError:
            continue
        if source is not None:
            owners.setdefault(source.image, set()).add(product.ids[0])
    return owners


def ways_back(released: MoveRequest) -> MoveRequest:
    if not released:
        return released
    try:
        return RequestStore.rollback_target(released[:1])
    except NoEarlierAcceptance:
        return released.browse()
    except Refused:
        return released


# What containers use is read from each server. These are the builds only the records can name.
def needed_builds(env: api.Environment, product: int) -> set[str]:
    requests = records(env, MoveRequest)
    own = ("product_id", "=", product)
    move = ("work", "=", Work.MOVE)
    unfinished = requests.search(fields.Domain([own, ("stands", "not in", ENDED)]))
    needed = unfinished
    for lane in {"testing", "production", *(str(row.lane) for row in unfinished)}:
        arrived = fields.Domain([own, move, ("lane", "=", lane), ("stands", "=", Stands.DONE)])
        needed |= requests.search(arrived, order="id desc", limit=1)
    switched = fields.Domain([own, move, ("lane", "=", "production"), ("release_verdict", "=", Verdict.COMMITTED)])
    released = requests.search(switched, order="id desc")
    needed |= released[:1] | ways_back(released)
    offered = records(env, ReleaseReview).search(fields.Domain([own]), order="id desc", limit=1)
    return {str(build) for row in needed for build in (row.build, row.accepted_build) if build} | {str(row.build) for row in offered}


def is_needed(registry: Registry, products: set[int], build: str) -> bool:
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        return any(build in needed_builds(env, product) for product in products)


def remove_from(target: Host, registry: Registry, owners: Owners, stopped: Event) -> int:
    removed = 0
    with closing(target.connect(process_secrets)) as host:
        for build in host.images.unused(owners.keys()):
            if stopped.is_set():
                break
            try:
                removed += host.images.remove(build, partial(is_needed, registry, owners[build.partition("@")[0]], build))
            except ContainerHostError as error:
                _logger.warning("An old image stays for now. %s", error)
    return removed


def remove_old_images(registry: Registry, stopped: Event) -> None:
    # A release of Launchplane checks its new version on a copy of the records, which can miss what was asked since.
    if environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1":
        return
    with registry.cursor() as cursor:
        owners = image_owners(api.Environment(cursor, SUPERUSER_ID, {}))
    for target in discover_hosts(registry, set(), set()):
        if stopped.is_set():
            return
        try:
            if removed := remove_from(target, registry, owners, stopped):
                _logger.info("Removed %s images nothing needs from %s.", removed, target.name)
        except ContainerHostError, DockerException, OperationalError, OSError:
            _logger.warning("Could not look for old images on %s. The worker will retry.", target.name)
