from collections.abc import Callable
from contextlib import closing
from http import HTTPStatus
from typing import Any, cast

from docker.errors import DockerException
from odoo import api, fields, models
from odoo.exceptions import UserError
from pydantic import BaseModel, ValidationError

from launchplane.container_host import ContainerHost
from launchplane.docker_answers import ContainerHostError
from launchplane.instance import InstanceState
from launchplane.power import WebPower, plain_memory, plain_pages
from launchplane.proxy import ProxyError
from launchplane.secret_boundary import JsonValue
from launchplane.sizing import Limit

from .backup_work import ProductionStorage
from .boundary import process_secrets
from .home import HomeProduct
from .operations import OperationsUnavailable, Reply, call_operation
from .people import is_director
from .recovery import SiteActions, open_form
from .reports import Product
from .requests import MoveRequest, records
from .sizing_status import serving_lane

UNREAD = "Launchplane couldn't reach the site's server. Close this and try again in a minute."
FULL = "This server has no more room for this site. Move the site to a bigger server, or free some room on this one."

AT_LIMIT = "This site can already use everything its server has. A faster server is the way to give it more."


def read_serving_web(env: api.Environment, number: JsonValue, read: Callable[[ContainerHost, str], BaseModel]) -> Reply:
    if not is_director(env) or type(number) is not int:
        return Reply(status=HTTPStatus.FORBIDDEN, body=None)
    product = records(env, Product).browse(number)
    product.check_access("read")
    source = ProductionStorage.for_registration(product)
    if not source:
        return Reply(status=HTTPStatus.SERVICE_UNAVAILABLE, body=None)
    try:
        with closing(source.attached.connect(process_secrets, reading=True)) as host:
            web = serving_lane(host, source.proxy(host), product, "production").active
            if not web or web.state != InstanceState.RUNNING or web.is_update:
                return Reply(status=HTTPStatus.SERVICE_UNAVAILABLE, body=None)
            return Reply(status=HTTPStatus.OK, body=read(host, web.container).model_dump(mode="json"))
    except ContainerHostError, DockerException, OSError, ProxyError, ValueError:
        return Reply(status=HTTPStatus.SERVICE_UNAVAILABLE, body=None)


def describe_offer(power: WebPower) -> dict[str, object]:
    memory = f"{plain_memory(power.memory_mib)} of memory" if power.memory_mib else "No memory limit"
    limit = Limit(power.cpu_millis, power.memory_mib * 1024**2)
    details = f"Website now: {limit.label} · {power.workers} HTTP workers\nServer room for this website: {power.room_mib} MiB"
    room = f"Up to {plain_memory(power.room_mib)} for this site."
    shown: dict[str, object] = {
        "now": f"{memory}. It loads {plain_pages(power.workers)}. Everyone else waits their turn.",
        "room": room,
        "details": details,
    }
    size = power.suggested
    if not size:
        shown["blocked"] = FULL if power.is_full else AT_LIMIT
        return shown
    if size.workers > power.workers:
        gain = f"It loads {plain_pages(size.workers)}, so fewer people wait."
    else:
        gain = "Big reports and imports get more space. It won't load more pages at the same time."
    shown.update(
        room=f"{room} No new server is needed.",
        suggestion=f"{plain_memory(size.memory_mib)} of memory. {gain}",
        details=f"{details}\nSuggested: {size.memory_mib} MiB · {size.workers} HTTP workers",
        workers=size.workers,
        memory_mib=size.memory_mib,
    )
    return shown


def read_offer(product: Product) -> dict[str, object]:
    try:
        reply = call_operation(product.env, "site_power", {"product": product.ids[0]}, seconds=15)
        return describe_offer(WebPower.model_validate(reply.body)) if reply.status == HTTPStatus.OK else {"blocked": UNREAD}
    except OperationsUnavailable, ValidationError:
        return {"blocked": UNREAD}


def newest_change(site: models.BaseModel) -> int:
    domain = fields.Domain([("product_id", "=", site.ids[0]), ("lane", "=", "production")])
    return sum(records(site.env, MoveRequest).search(domain, order="id desc", limit=1).ids)


class PoweredSite(models.Model):
    _inherit = "launchplane.product"

    def action_power(self) -> dict[str, Any]:
        cast(SiteActions, self)._check_director()  # pyright: ignore[reportPrivateUsage]
        values: dict[str, object] = {"product_id": self.id, "newest_change": newest_change(self)}
        values.update(read_offer(records(self.env, Product).browse(self.ids)))
        dialog = self.env["launchplane.site.power"].create([values])
        return open_form("launchplane.site.power", dialog.ids[0], f"More power · {self.display_name}") | {"target": "new"}


class SitePower(models.TransientModel):
    _name = "launchplane.site.power"
    _description = "More power for a site"

    product_id = fields.Many2one("launchplane.product", required=True, readonly=True, ondelete="cascade")
    now = fields.Char(string="Now", readonly=True)
    room = fields.Char(string="Room on its server", readonly=True)
    suggestion = fields.Char(string="Suggested", readonly=True)
    details = fields.Text(readonly=True)
    blocked = fields.Char(readonly=True)
    workers = fields.Integer(readonly=True)
    memory_mib = fields.Integer(readonly=True)
    newest_change = fields.Integer(readonly=True)

    def action_apply(self) -> dict[str, Any]:
        self.ensure_one()
        cast(SiteActions, self["product_id"])._check_director()  # pyright: ignore[reportPrivateUsage]
        if not self.memory_mib:
            raise UserError(self.blocked or self.env._("Open More power again."))  # pyright: ignore[reportUnknownMemberType]
        if newest_change(self["product_id"]) != self.newest_change:
            raise UserError(self.env._("The site changed after this window opened. Open More power again."))  # pyright: ignore[reportUnknownMemberType]
        cast(HomeProduct, self["product_id"]).restart_web(workers=self.workers, memory_mib=self.memory_mib)
        return {"type": "ir.actions.act_window_close"}
