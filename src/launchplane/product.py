import json
from dataclasses import replace
from hashlib import sha256
from typing import Self

from pydantic import BaseModel, Field, model_validator

from launchplane.instance import DEFAULT_HTTP_PORT, Run
from launchplane.odoo import Odoo
from launchplane.steps import Check, Stop
from launchplane.test_settings import SCHEDULED_JOBS
from launchplane.workflow import Publisher


class ProductError(Exception):
    pass


class Database(BaseModel, extra="forbid", frozen=True):
    image: str
    address: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,62}$", exclude_if=lambda value: value is None)


class BackgroundService(BaseModel, extra="forbid", frozen=True):
    command: list[str] = Field(min_length=1)


class Product(BaseModel, extra="forbid", frozen=True):
    publisher: Publisher | None = None
    health_path: str = Field(default="/", pattern=r"^/[^\s]*$")
    port: int = Field(default=DEFAULT_HTTP_PORT, strict=True, ge=1, le=65535)
    database: Database | None = None
    background_service: BackgroundService | None = None
    odoo: Odoo | None = None
    testing_settings: dict[str, object] = Field(default_factory=dict, exclude=True)

    def with_testing_settings(self, settings: dict[str, object]) -> Product:
        if not settings:
            return self
        if self.odoo is None:
            raise ProductError("The product declares no testing settings.")
        self.odoo.testing.check(settings)
        background = self.background_service
        if settings.get(SCHEDULED_JOBS):
            if background is not None:
                raise ProductError("The product already has a background service.")
            background = BackgroundService(command=["/odoo/odoo-bin", "--no-http", "--max-cron-threads=1"])
        return self.model_copy(update={"testing_settings": settings, "background_service": background})

    @property
    def settings_revision(self) -> str:
        facts = self.model_dump(mode="json", exclude={"publisher"})
        return sha256(json.dumps([facts, self.testing_settings], sort_keys=True).encode()).hexdigest()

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
        cron = bool(self.testing_settings.get(SCHEDULED_JOBS))
        return replace(
            run,
            environment={**run.environment, "ODOO_HTTP_PORT": str(self.port)},
            testing_jobs=cron,
            testing_endpoints=self.odoo.testing.endpoints if cron else (),
            sign_in_endpoints=self.odoo.testing.sign_in_endpoints(self.testing_settings),
        )

    def check(self, container: str) -> Check:
        return Check(container, self.health_path, () if self.odoo is None else self.odoo.check, port=self.port)

    # A product whose releases change its data says how. With no command, a release is made on the data its lane has.
    @property
    def update(self) -> tuple[str, ...]:
        return self.odoo.update_command if self.odoo is not None and self.odoo.update else ()
