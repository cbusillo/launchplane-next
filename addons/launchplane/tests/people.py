import secrets
from datetime import timedelta
from typing import Any

from odoo import api, fields

from launchplane.judge import Work


def prepare(env: api.Environment, prefix: str, held: tuple[str, ...] = ()) -> dict[str, Any]:
    now = fields.Datetime.now()  # pyright: ignore[reportUnknownMemberType]
    users = env["res.users"].with_context({"no_reset_password": True, "mail_create_nosubscribe": True})  # pyright: ignore[reportUnknownMemberType]
    people: dict[str, Any] = {}
    for role, groups in (
        ("staff", ("launchplane.group_staff",)),
        ("staff_client", ("launchplane.group_staff", "launchplane.group_client")),
        ("first", ("launchplane.group_client",)),
        ("second", ("launchplane.group_client",)),
        ("agent", ("launchplane.group_agent",)),
        ("visitor", ("base.group_user",)),
    ):
        login = f"{prefix}-{role}"
        password = secrets.token_urlsafe() if role != "agent" else None
        values: dict[str, Any] = {
            "name": login,
            "login": login,
            "group_ids": [fields.Command.set([group_id for group in groups for group_id in env.ref(group).ids])],
        }
        if password:
            values["password"] = password
        user = users.create(values)
        people[role] = {"login": login, "password": password, "user": user.id, "partner": user["partner_id"].id}
        if role == "agent":
            keys = env["res.users.apikeys"].with_user(user)
            expires = now + timedelta(hours=1)
            for label, scope in (("key", "launchplane"), ("other_scope", "another-service")):
                # noinspection PyProtectedMember,PyUnresolvedReferences
                people[role][label] = keys._generate(scope, prefix, expires)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]

    for role in ("first", "second"):
        person = people[role]
        product = env["launchplane.product"].create(
            {"name": person["login"], "client_id": person["partner"], "responsible_id": people["staff"]["user"]}
        )
        row = env["launchplane.request"].create(
            {
                "product": product["name"],
                "product_id": product.id,
                "lane": "testing",
                "work": Work.MOVE.value,
                "build": product["name"],
                "asked_by": person["login"],
                "stands": "done",
                "ended_at": now,
            }
        )
        attempt = env["launchplane.attempt"].create({"request_id": row.id, "ended": "done", "ended_at": now})
        event = env["launchplane.event"].create({"attempt_id": attempt.id, "did": product["name"]})
        person.update(product=product.id, request=row.id, attempt=attempt.id, event=event.id)
    products = env["launchplane.product"].search([("name", "in", [*held, people["first"]["login"], people["second"]["login"]])])
    users.browse(people["agent"]["user"]).write({"launchplane_seat_product_ids": [fields.Command.set(products.ids)]})
    env.cr.commit()
    return people


def remove(env: api.Environment, prefix: str) -> None:
    names = [f"{prefix}-{role}" for role in ("first", "second", "staff", "staff_client", "agent", "visitor")]
    keys = env["res.users.apikeys"].search(fields.Domain("name", "=", prefix))
    # noinspection PyProtectedMember,PyUnresolvedReferences
    keys._remove()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    requests = env["launchplane.request"]
    requests.search([("product", "in", names)]).unlink()
    products = env["launchplane.product"].search([("name", "in", names)])
    env["helpdesk.ticket"].search([("launchplane_product_id", "in", products.ids)]).unlink()
    for model in ("launchplane.lane.registration", "launchplane.public.check"):
        env[model].search([("product_id", "in", products.ids)]).unlink()
    products.unlink()
    users = env["res.users"].search([("login", "in", names)])
    partners = users["partner_id"]
    users.unlink()
    partners.unlink()
    env.cr.commit()


def move_with_unstamped_volume(env: api.Environment, name: str, lane: str, build: str) -> None:
    from contextlib import closing, nullcontext
    from unittest.mock import patch

    from launchplane.act import Lanes
    from launchplane.product import Product
    from launchplane.proxy import TraefikProxy
    from launchplane.record import Asked, Gate
    from launchplane.worker import Worker

    from ..boundary import process_secrets
    from ..hosts import lane_host
    from ..store import RequestStore

    target = lane_host(env, name, lane)
    if target is None:
        raise RuntimeError("The bed fixture has no attached Docker host.")
    host = target.connect(process_secrets)
    store = RequestStore(env.registry, Gate(host), host_id=target.id, default=target.is_default)
    description = Product.model_validate(env["launchplane.product"].search([("name", "=", name)])["description"])
    worker = Worker(store, Lanes(host, TraefikProxy(host), lambda _: description), host)
    create = host.create_data_set_volume

    def legacy_volume(
        product: str, lane_name: str, data_set: str, files: bool, copy_of: str | None, _generation: str | None, release_copy: bool
    ) -> None:
        create(product, lane_name, data_set, files, copy_of, release_copy=release_copy)

    with closing(host.client), store.turn(name, lane) as held:
        if held is None:
            raise RuntimeError("The legacy fixture lane is already in use.")
        row = store.admit(Asked(product=name, lane=lane, build=build, work=Work.MOVE), env.user["id"], secrets.token_hex(16))
        with (
            patch.object(host, "create_data_set_volume", legacy_volume),
            patch.object(store, "turn", return_value=nullcontext(held)),
        ):
            if not worker.worked(row):
                raise RuntimeError("The legacy worker did not take its request.")
        result = store.read(row.id)
        if not result or result.stands != "done":
            raise RuntimeError(f"The legacy move did not finish: {result}")
