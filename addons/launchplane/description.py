from typing import Any

from odoo import fields, models
from odoo.exceptions import ValidationError
from odoo.tools.translate import LazyTranslate
from pydantic import ValidationError as InvalidDescription

from launchplane.product import Product, ProductError

_lt = LazyTranslate(__name__)


def product_description(value: object) -> Product:
    if isinstance(value, dict) and "testing_settings" in value:
        raise ProductError("Set testing settings on the lane.")
    try:
        return Product.model_validate({} if value is False or value is None else value)
    except InvalidDescription as error:
        problems = [
            f"{'.'.join(map(str, entry['loc'])) or 'description'}: {entry['msg']}" for entry in error.errors(include_input=False)
        ]
        raise ProductError(". ".join(problems)) from None


# A plain website with no database switches while it stays up.
def goes_offline(product: models.BaseModel) -> bool:
    description = product_description(product.sudo()["description"])
    return bool(description.single_instance or description.database)


def site_or_bot(product: models.BaseModel) -> str:
    return "bot" if product_description(product.sudo()["description"]).single_instance else "site"


class Description(fields.Json):
    def convert_to_cache(self, value: object, records: models.BaseModel, validate: bool = True) -> Any:  # noqa: ANN401
        if validate:
            try:
                product_description(value)
            except ProductError as error:
                raise ValidationError(_lt("Invalid product description. %(error)s", error=str(error))) from None  # pyright: ignore[reportUnknownMemberType]
        return super().convert_to_cache(value, records, validate)  # pyright: ignore[reportUnknownMemberType]
