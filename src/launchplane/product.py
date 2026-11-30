from dataclasses import dataclass, replace
from pathlib import Path
from typing import Self

from pydantic import BaseModel, Field, ValidationError, model_validator

from launchplane.instance import DEFAULT_HTTP_PORT, Run
from launchplane.odoo import Odoo
from launchplane.steps import Check, Stop
from launchplane.workflow import Publisher


class ProductError(Exception):
    pass


class Database(BaseModel, extra="forbid", frozen=True):
    image: str


class BackgroundService(BaseModel, extra="forbid", frozen=True):
    command: list[str] = Field(min_length=1)


class Product(BaseModel, extra="forbid", frozen=True):
    publisher: Publisher | None = None
    health_path: str = Field(default="/", pattern=r"^/[^\s]*$")
    port: int = Field(default=DEFAULT_HTTP_PORT, strict=True, ge=1, le=65535)
    database: Database | None = None
    background_service: BackgroundService | None = None
    odoo: Odoo | None = None

    @model_validator(mode="after")
    def check_odoo_description(self) -> Self:
        if self.publisher is not None and self.odoo is not None:
            raise ValueError("Declare the Odoo publisher once, in odoo.")
        if self.odoo is not None and self.database is None:
            raise ValueError("Declare the database image for the Odoo product.")
        return self

    def named_build(self, name: str, image: str | None, run: int | None = None) -> str | tuple[Publisher, int] | Stop:
        source = self.publisher
        if odoo := self.odoo:
            source = Publisher(odoo.repository, odoo.workflow, odoo.image)
        if source is not None and run is not None and image is None:
            return source, run
        if source is None and image is not None and run is None:
            return image
        named = '"build": "<image>"' if source is None else f'"run": <number>, of a run of {source.workflow} in {source.repository}'
        return Stop(f"A move of {name} names its build as {{{named}}}, and in no other way. Nothing was changed.")

    @property
    def run(self) -> Run:
        if self.odoo is None:
            return Run()
        run = self.odoo.run
        return replace(run, environment={**run.environment, "ODOO_HTTP_PORT": str(self.port)})

    def check(self, container: str) -> Check:
        return Check(container, self.health_path, () if self.odoo is None else self.odoo.check, port=self.port)

    # A product whose releases change its data says how. With no command, a release is made on the data its lane has.
    @property
    def update(self) -> tuple[str, ...]:
        return self.odoo.update_command if self.odoo is not None and self.odoo.update else ()


@dataclass(frozen=True)
class ProductFolder:
    folder: Path

    def read(self, product: str) -> Product:
        path = self.folder / f"{product}.json"
        try:
            text = path.read_text()
        except FileNotFoundError:
            return Product()
        except OSError as error:
            raise ProductError(f"Reading the description of {product} from {path} failed: {error}") from error
        try:
            return Product.model_validate_json(text)
        except ValidationError as error:
            raise ProductError(f"The description of {product} in {path} is not one Launchplane reads: {error}") from error
