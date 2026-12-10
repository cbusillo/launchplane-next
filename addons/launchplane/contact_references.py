import json
from typing import Any, cast

from odoo import api, models
from odoo.tools import SQL
from psycopg2 import errorcodes, errors


def has_foreign_key(contact: models.BaseModel, prior_user: int | None = None) -> bool:
    merge: Any = contact.env["base.partner.merge.automatic.wizard"]
    # noinspection PyProtectedMember
    keys = merge._get_fk_on("res_partner")
    queries = []
    for table, column in keys:
        exclude = SQL()
        if table == "res_partner":
            exclude = SQL("AND id != %s", contact.id)
        elif table == "res_users" and column in ("partner_id", "launchplane_fallback_partner_id") and prior_user:
            exclude = SQL("AND id != %s", prior_user)
        queries.append(SQL("SELECT 1 FROM %s WHERE %s = %s %s", SQL.identifier(table), SQL.identifier(column), contact.id, exclude))  # pyright: ignore[reportUnknownMemberType]
    # noinspection PyUnresolvedReferences
    query = SQL(" UNION ALL ").join(queries)  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownVariableType]
    contact.env.cr.execute(SQL("SELECT 1 FROM (%s) AS refs LIMIT 1", query))  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    return bool(contact.env.cr.fetchone())


def has_property_reference(contact: models.BaseModel, model: models.BaseModel, name: str) -> bool:
    definition = model.fields_get([name], ["definition_record", "definition_record_field"])[name]
    parent = definition["definition_record"]
    owners = contact.env[model.fields_get([parent], ["relation"])[parent]["relation"]]
    definition_field: str = definition["definition_record_field"]
    for owner in owners.search([(definition_field, "!=", False)]):
        for prop in owner[definition_field]:
            if prop.get("comodel") != "res.partner" or prop["type"] not in ("many2one", "many2many"):
                continue
            default = prop.get("default")
            if default == contact.id or (isinstance(default, list) and contact.id in default):
                return True
            if model.search_count([(parent, "=", owner.id), (f"{name}.{prop['name']}", "in", contact.ids)], limit=1):
                return True
    return False


def reference_fields(env: api.Environment) -> models.BaseModel:
    return env["ir.model.fields"].search(
        [
            ("store", "=", True),
            "|",
            "|",
            ("ttype", "in", ["reference", "many2one_reference", "properties", "properties_definition"]),
            "&",
            ("ttype", "=", "integer"),
            ("name", "=", "res_id"),
            "&",
            ("company_dependent", "=", True),
            ("relation", "=", "res.partner"),
        ]
    )


def contains_default(value: object, contact_id: int) -> bool:
    if isinstance(value, list):
        # noinspection PyUnnecessaryCast
        return any(contains_default(item, contact_id) for item in cast(list[object], value))
    return value == contact_id or value == f"res.partner,{contact_id}"


def has_model_id_reference(contact: models.BaseModel, model: models.BaseModel, name: str, model_field: str) -> bool:
    candidates = model.search([(name, "=", contact.id)])
    if not candidates:
        return False
    if model_field:
        return "res.partner" in candidates.mapped(model_field)
    for key, info in model.fields_get(["res_model", "model", "res_model_id", "model_id"], ["type", "relation"]).items():
        if info.get("relation") == "ir.model" and "res.partner" in candidates.mapped(f"{key}.model"):
            return True
        if info["type"] in ("char", "selection") and "res.partner" in candidates.mapped(key):
            return True
    return False


def has_indirect_reference(contact: models.BaseModel, metadata: models.BaseModel) -> bool:
    for item in metadata:
        model = contact.env[item["model"]]
        # noinspection PyProtectedMember
        if not model._auto or model._abstract:  # pyright: ignore[reportPrivateUsage]
            continue
        name: str = item["name"]
        kind = item["ttype"]
        if kind == "reference" and model.search_count([(name, "=", f"res.partner,{contact.id}")], limit=1):
            return True
        if kind == "properties" and has_property_reference(contact, model, name):
            return True
        if kind in ("integer", "many2one_reference") and has_model_id_reference(contact, model, name, item["relation_model_field"]):
            return True
        if item["company_dependent"] and any(
            model.with_company(company).search_count([(name, "=", contact.id)], limit=1)
            for company in contact.env["res.company"].search([])
        ):
            return True
    defaults = contact.env["ir.default"].search(
        ["|", ("field_id.relation", "=", "res.partner"), ("field_id.ttype", "in", ["reference", "many2one_reference"])]
    )
    return any(contains_default(json.loads(item["json_value"]), contact.ids[0]) for item in defaults)


def reference_tables(metadata: models.BaseModel) -> SQL:
    env = metadata.env
    models_used = {str(item["model"]) for item in metadata} | {"ir.default", "ir.model.fields"}
    # noinspection PyProtectedMember
    tables = sorted({env[name]._table for name in models_used if env[name]._auto and not env[name]._abstract})  # pyright: ignore[reportPrivateUsage]
    # noinspection PyUnresolvedReferences
    return SQL(", ").join(SQL.identifier(table) for table in tables)  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue, reportUnknownVariableType]


def remove_unused_contact(contact: models.BaseModel, user_id: int) -> bool:
    context = {"active_test": False, "skip_res_field_check": True}
    contact = contact.sudo().with_context(context).try_lock_for_update()  # pyright: ignore[reportUnknownMemberType]
    if not contact:
        return False
    env = contact.env
    env.flush_all()
    if has_foreign_key(contact, user_id):
        return True
    metadata = reference_fields(env)
    if has_indirect_reference(contact, metadata):
        return True
    # Polymorphic references have no foreign key to lock the contact when they are written.
    try:
        with env.cr.savepoint() as attempt:
            env.cr.execute(SQL("LOCK TABLE %s IN SHARE MODE NOWAIT", reference_tables(metadata)))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            # Check commits newer than the login's repeatable-read snapshot while the locks are held.
            with env.registry.cursor() as cr:
                latest = api.Environment(cr, api.SUPERUSER_ID, context)
                old = latest["res.partner"].browse(contact.ids)
                if has_foreign_key(old, user_id) or has_indirect_reference(old, metadata.with_env(latest)):
                    attempt.rollback()
                    return True
            contact.unlink()
            return True
    except errors.lookup(errorcodes.LOCK_NOT_AVAILABLE):
        return False
