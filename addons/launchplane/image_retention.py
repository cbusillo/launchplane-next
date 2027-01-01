import logging
from contextlib import closing
from functools import partial
from os import environ
from threading import Event

from docker.errors import DockerException
from odoo import api, fields
from odoo.orm.registry import Registry
from odoo.orm.utils import SUPERUSER_ID
from psycopg2 import OperationalError

from launchplane.docker_answers import ContainerHostError, ContainerHostRefused
from launchplane.instance import Verdict
from launchplane.judge import Work
from launchplane.product import ProductError
from launchplane.record import ENDED, Refused, Stands

from .boundary import process_secrets
from .hosts import Host, discover_hosts
from .reports import Product
from .requests import PREVIEW, MoveRequest, records
from .reviews import ReleaseReview
from .store import NoEarlierAcceptance, RequestStore, is_host_control_request

_logger = logging.getLogger(__name__)
# A server with hundreds of images takes several seconds to list them.
LIST_SECONDS = 15


# An archived site keeps running, so its images are looked after too.
def products(env: api.Environment) -> Product:
    return records(env(context={"active_test": False}), Product).search([])


def image_repository(product: Product) -> str | None:
    try:
        source = RequestStore.description(product).publishing_source
    except ProductError:
        return None
    return source.image if source else None


def way_back(release: MoveRequest, released: MoveRequest) -> MoveRequest:
    if is_host_control_request(release):
        move = [("product_id", "=", release["product_id"].id), ("lane", "=", "production"), ("work", "=", Work.MOVE)]
        worked = fields.Domain([*move, ("stands", "=", Stands.DONE), ("id", "<", release.ids[0]), ("build", "!=", release.build)])
        return records(release.env, MoveRequest).search(worked, order="id desc", limit=1)
    try:
        origin = RequestStore.build_origin(release)
        if origin["rollback_to_id"] or not origin["release_review_id"]:
            return release.browse()
        return RequestStore.rollback_target(release)
    except NoEarlierAcceptance:
        return release.browse()
    except (Refused, ProductError, ValueError) as error:
        _logger.warning("The build %s would go back to is in doubt, so all it ran stay. %s", release.product, error)
        return released


# A release that switched can have gone back by itself, so each one down to the last that worked may be what serves.
def builds_that_can_serve(released: MoveRequest) -> MoveRequest:
    kept = released.browse()
    for release in released:
        kept |= release | way_back(release, released)
        if release.stands == Stands.DONE:
            break
    return kept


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
    needed |= builds_that_can_serve(requests.search(switched, order="id desc"))
    offered = records(env, ReleaseReview).search(fields.Domain([own]), order="id desc", limit=1)
    return {str(build) for row in needed for build in (row.build, row.accepted_build) if build} | {str(row.build) for row in offered}


# A copy of data is first read by the build that wrote it, and only the copy's own work knows which that is.
def is_being_copied(env: api.Environment, repository: str) -> bool:
    working = records(env, MoveRequest).search(fields.Domain("stands", "=", Stands.WORKING))
    copies = working.filtered(lambda row: row.work in (Work.REFRESH, Work.CHECK) or PREVIEW.fullmatch(str(row.lane)) is not None)
    return any(image_repository(row["product_id"]) == repository for row in copies)


def is_needed(registry: Registry, build: str) -> bool:
    with registry.cursor() as cursor:
        env = api.Environment(cursor, SUPERUSER_ID, {})
        return is_being_copied(env, build.partition("@")[0]) or any(
            build in needed_builds(env, product.ids[0]) for product in products(env)
        )


def remove_from(target: Host, registry: Registry, repositories: set[str], stopped: Event) -> int:
    removed = 0
    with closing(target.connect(process_secrets)) as host:
        connection = host.client.api
        usual, connection.timeout = connection.timeout, LIST_SECONDS
        unused = host.images.unused(repositories)
        connection.timeout = usual
        for build in unused:
            if stopped.is_set():
                break
            try:
                removed += host.images.remove(build, partial(is_needed, registry, build))
            except ContainerHostRefused as error:
                _logger.warning("An old image stays for now. %s", error)
    return removed


def remove_old_images(registry: Registry, stopped: Event) -> None:
    # A release of Launchplane checks its new version on a copy of the records, which can miss what was asked since.
    if environ.get("LAUNCHPLANE_PRIVATE_WORKER_CHECK") == "1":
        return
    with registry.cursor() as cursor:
        managed = products(api.Environment(cursor, SUPERUSER_ID, {}))
        repositories = {name for product in managed if (name := image_repository(product)) is not None}
    for target in discover_hosts(registry, set(), set()):
        if stopped.is_set():
            return
        try:
            if removed := remove_from(target, registry, repositories, stopped):
                _logger.info("Removed %s images nothing needs from %s.", removed, target.name)
        except (ContainerHostError, DockerException, OperationalError, OSError) as error:
            _logger.warning(
                "Old images on %s stay, because it could not be looked at. The worker will retry. %s", target.name, error
            )
