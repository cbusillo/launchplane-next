import secrets
from datetime import timedelta
from typing import Any

from odoo import api, fields

from launchplane.judge import Work


def prepare(env: api.Environment, prefix: str) -> dict[str, Any]:
    now = fields.Datetime.now()  # pyright: ignore[reportUnknownMemberType]
    users = env["res.users"].with_context({"no_reset_password": True, "mail_create_nosubscribe": True})  # pyright: ignore[reportUnknownMemberType]
    people: dict[str, Any] = {}
    for role, group in (
        ("staff", "launchplane.group_staff"),
        ("first", "launchplane.group_client"),
        ("second", "launchplane.group_client"),
        ("agent", "launchplane.group_agent"),
        ("visitor", "base.group_user"),
    ):
        login = f"{prefix}-{role}"
        password = secrets.token_urlsafe() if role != "agent" else None
        values: dict[str, Any] = {"name": login, "login": login, "group_ids": [fields.Command.set(env.ref(group).ids)]}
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
    env.cr.commit()
    return people


def remove(env: api.Environment, prefix: str) -> None:
    names = [f"{prefix}-{role}" for role in ("first", "second", "staff", "agent", "visitor")]
    keys = env["res.users.apikeys"].search(fields.Domain("name", "=", prefix))
    # noinspection PyProtectedMember,PyUnresolvedReferences
    keys._remove()  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    env["launchplane.request"].search([("product", "in", names)]).unlink()
    products = env["launchplane.product"].search([("name", "in", names)])
    env["project.task"].search([("launchplane_product_id", "in", products.ids)]).unlink()
    products.unlink()
    users = env["res.users"].search([("login", "in", names)])
    partners = users["partner_id"]
    users.unlink()
    partners.unlink()
    env.cr.commit()
