import json
from collections.abc import Mapping
from dataclasses import replace
from hashlib import sha256
from ipaddress import IPv4Address
from typing import Any, Self

from pydantic import BaseModel, Field, model_validator

from launchplane.instance import (
    BOT_SETTINGS_NAME,
    BOT_STATE,
    DEFAULT_HTTP_PORT,
    PREVIEW,
    RELEASE_COMMIT_VARIABLE,
    SITE_LANE_VARIABLE,
    OdooJobs,
    Run,
    WebAlias,
    events_port_for,
)
from launchplane.odoo import JOBS_COMMAND, DestinationCheck, Odoo
from launchplane.sizing import MIB, ODOO_BASE_MIB, ODOO_WORKER_MIB, SIZE_SETTING, Limit, OdooSize, Size, WebSize
from launchplane.steps import Check, Stop
from launchplane.test_settings import SCHEDULED_JOBS, PrivateVariables, SecretName, TestEndpoint
from launchplane.workflow import Publisher


class ProductError(Exception):
    pass


class MissingProductRegistration(ProductError):
    pass


# Commands in the website's own build. Both run on a private copy of live data that Testing is about to serve.
class CleanCopy(BaseModel, extra="forbid", frozen=True):
    clean: list[str] = Field(min_length=1)
    check: list[str] = Field(min_length=1)


class Database(BaseModel, extra="forbid", frozen=True):
    image: str
    testing: CleanCopy | None = Field(default=None, exclude_if=lambda value: value is None)
    address: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,62}$", exclude_if=lambda value: value is None)


class BackgroundService(BaseModel, extra="forbid", frozen=True):
    command: list[str] = Field(min_length=1)
    production_settings: PrivateVariables = Field(default_factory=dict[str, str], exclude_if=lambda settings: not settings)


# A command in the website's own build that ends with 0 only when the key leads where the site means it to.
class WebsiteDestinationCheck(BaseModel, extra="forbid", frozen=True):
    command: list[str] = Field(min_length=1)
    endpoint: TestEndpoint | None = Field(default=None, exclude_if=lambda value: value is None)


type DestinationChecks = dict[str, DestinationCheck | WebsiteDestinationCheck]


class Product(BaseModel, extra="forbid", frozen=True):
    publisher: Publisher | None = None
    production_alias: WebAlias | None = Field(default=None, exclude_if=lambda name: name is None)
    health_path: str = Field(default="/", pattern=r"^/[^\s]*$")
    port: int = Field(default=DEFAULT_HTTP_PORT, strict=True, ge=1, le=65535)
    single_instance: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    database: Database | None = None
    background_service: BackgroundService | None = None
    odoo: Odoo | None = None
    sizing: Size | WebSize | None = Field(default=None, exclude_if=lambda size: size is None)
    testing_settings: dict[str, object] = Field(default_factory=dict, exclude=True)
    bot_settings: str | None = Field(default=None, pattern=f"^{BOT_SETTINGS_NAME}$", exclude_if=lambda value: value is None)
    # The environment variables of a website's web part on production, each filled from the private file it names.
    production_settings: PrivateVariables = Field(default_factory=dict[str, str], exclude_if=lambda settings: not settings)
    production_destinations: dict[SecretName, WebsiteDestinationCheck | None] = Field(
        default_factory=dict, exclude_if=lambda destinations: not destinations
    )
    # The saved version of the production private files, for a plain website too. Released descriptions carry this name.
    odoo_bundle: str | None = Field(default=None, pattern=f"^{BOT_SETTINGS_NAME}$", exclude_if=lambda value: value is None)
    # The callers that may reach a bot's production lane on the proxy's bridge port, by exact IPv4 address: Docker hands
    # IPv6 and host-local callers to the proxy from its own network's gateway, which a range could take in.
    bridge: tuple[IPv4Address, ...] = Field(default=(), exclude_if=lambda value: not value)

    def with_lane_size(self, settings: dict[str, object]) -> Product:
        data = settings.get(SIZE_SETTING)
        try:
            sized = self.model_copy(update={"sizing": Size.model_validate(data) if data is not None else None})
            return sized.check_size()
        except ValueError as error:
            raise ProductError(f"Invalid lane sizing. {error}") from error

    def with_testing_settings(self, settings: dict[str, object]) -> Product:
        settings = {key: value for key, value in settings.items() if key != SIZE_SETTING}
        if not settings:
            return self
        if self.odoo is None:
            raise ProductError("The product declares no testing settings.")
        self.odoo.testing.check(settings)
        if self.background_service is not None and self.odoo.testing.approved_jobs(settings):
            raise ProductError("The product already has a background service.")
        return self.model_copy(update={"testing_settings": settings})

    # A preview keeps only the sign-in the product still declares, so a changed description never strands one.
    def with_lane_settings(self, lane: str, settings: dict[str, object]) -> Product:
        if PREVIEW.fullmatch(lane):
            settings = self.odoo.testing.preview_sign_in(settings) if self.odoo else {}
        return self.with_testing_settings(settings)

    @property
    def cleans_copies(self) -> bool:
        return self.database is not None and (self.odoo is not None or self.database.testing is not None)

    def has_production_jobs(self, lane: str) -> bool:
        jobs = self.odoo.production_jobs if self.odoo else self.background_service
        return lane == "production" and jobs is not None

    def jobs_for(self, lane: str) -> OdooJobs | None:
        if self.odoo is None:
            return None
        if lane == "production" and (jobs := self.odoo.production_jobs) is not None:
            return OdooJobs("production", settings=jobs.settings)
        policy, settings = self.odoo.testing, self.testing_settings
        if lane == "testing" and policy.approved_jobs(settings):
            endpoints = policy.endpoints if settings.get(SCHEDULED_JOBS) else ()
            return OdooJobs("testing", (*endpoints, *policy.service_endpoints(settings, "jobs")))
        return None

    def background_command(self, lane: str) -> tuple[str, ...]:
        if self.jobs_for(lane) is not None:
            return JOBS_COMMAND
        return () if self.background_service is None else tuple(self.background_service.command)

    def run_for(self, lane: str) -> Run:
        run = replace(self.run, jobs=self.jobs_for(lane))
        if not self.has_private_values(lane):
            return run
        return replace(run, private_variables=self.production_settings, background_variables=self.background_settings)

    # Testing fills the same variables from its own files, never from a live one.
    def has_private_values(self, lane: str) -> bool:
        return lane == "production" or (lane == "testing" and self.database is not None)

    @property
    def background_settings(self) -> dict[str, str]:
        return self.background_service.production_settings if self.background_service else {}

    @property
    def private_names(self) -> frozenset[str]:
        if self.odoo:
            return self.odoo.production_key_names
        return frozenset((*self.production_settings.values(), *self.background_settings.values()))

    # The files production reads from the host operator until the first saved change.
    @property
    def operator_names(self) -> frozenset[str]:
        if self.odoo:
            return frozenset(self.odoo.production_jobs.settings.values() if self.odoo.production_jobs else ())
        return self.private_names

    @property
    def destinations(self) -> Mapping[str, DestinationCheck | WebsiteDestinationCheck | None]:
        return self.odoo.production_destinations if self.odoo else self.production_destinations

    # The part and variable of a website that each private file fills.
    def uses_of(self, name: str) -> frozenset[tuple[str, str]]:
        parts = {"web": self.production_settings, "background": self.background_settings}
        return frozenset((part, variable) for part, held in parts.items() for variable, file in held.items() if file == name)

    # How the build checks the key in the private file `name`, and the private values that run gets.
    def destination_check(
        self, run: Run, name: str, check: DestinationCheck | WebsiteDestinationCheck
    ) -> tuple[Run, tuple[str, ...]]:
        if isinstance(check, WebsiteDestinationCheck):
            part = self.production_settings if name in self.production_settings.values() else self.background_settings
            return replace(run, private_variables=part), tuple(check.command)
        if self.odoo is None:
            reason = f"The private check for {name} needs an Odoo build."
            raise ProductError(reason)
        return replace(run, odoo_secret_names=tuple(sorted(self.private_names))), self.odoo.verify_production_destination(check)

    def lane_settings(self) -> dict[str, object]:
        return self.testing_settings | ({SIZE_SETTING: self.sizing.model_dump()} if self.sizing else {})

    @property
    def settings_revision(self) -> str:
        return self.revision(exclude_unset=False)

    def settings_revision_for(self, lane: str) -> str:
        return self.revision(exclude_unset=False, lane=lane)

    def matches_revision(self, revision: str | None, lane: str, *, allow_earlier: bool = True) -> bool:
        return revision == self.settings_revision_for(lane) or (
            allow_earlier and revision == self.revision(exclude_unset=True, lane=lane)
        )

    def revision(self, *, exclude_unset: bool, lane: str = "production") -> str:
        exclude: dict[str, Any] = dict.fromkeys(("publisher", "bridge", "production_alias", SIZE_SETTING), True)
        # Only a preview uses its own sign-in application, so adding one leaves what Testing and production already passed.
        if not PREVIEW.fullmatch(lane):
            exclude["odoo"] = {"testing": {"sign_in_providers": {"__all__": {"preview_client_id"}}}}
        facts = self.model_dump(mode="json", exclude=exclude, exclude_unset=exclude_unset)
        if self.jobs_for("testing") is not None:
            facts["background_service"] = {"command": list(JOBS_COMMAND)}
        if self.odoo is not None and (not exclude_unset or "earlier_update" in self.odoo.model_fields_set):
            facts["odoo"]["update"] = self.odoo.earlier_update
        if not self.has_private_values(lane):
            for part in (facts, facts.get("background_service") or {}):
                part.pop("production_settings", None)
        if lane != "production":
            facts.pop("production_destinations", None)
        if lane != "production" and "odoo" in facts and facts["odoo"] is not None:
            facts["odoo"].pop("production_jobs", None)
        return sha256(json.dumps([facts, self.testing_settings], sort_keys=True).encode()).hexdigest()

    @model_validator(mode="after")
    def check_private_settings(self) -> Self:
        declared = self.production_settings or self.background_settings or self.production_destinations
        if declared and (self.single_instance or self.odoo):
            reason = "Declare production_settings and production_destinations only for a website that isn't Odoo."
            raise ValueError(reason)
        if self.production_destinations.keys() - self.private_names:
            reason = "Every production destination must name a declared private field."
            raise ValueError(reason)
        for variable in (SITE_LANE_VARIABLE, RELEASE_COMMIT_VARIABLE):
            if variable in self.production_settings.keys() | self.background_settings.keys():
                reason = f"Launchplane sets {variable} itself. Leave it out of production_settings."
                raise ValueError(reason)
        if self.odoo_bundle and self.single_instance:
            reason = "A bot keeps its private files in bot_settings."
            raise ValueError(reason)
        return self

    @model_validator(mode="after")
    def check_odoo_description(self) -> Self:
        if self.single_instance and (self.database or self.background_service or self.health_path == "/"):
            raise ValueError("A single instance needs a private heartbeat path and no database or background service.")
        if self.production_alias and self.single_instance:
            reason = "Only a website can have a production alias."
            raise ValueError(reason)
        if self.bridge and not self.single_instance:
            raise ValueError("Only a single-instance product has a bridge port; remove bridge or declare single_instance.")
        if self.publisher is not None and self.odoo is not None:
            raise ValueError("Declare the Odoo publisher once, in odoo.")
        if self.odoo is not None:
            if self.database is None:
                raise ValueError("Declare the database image for the Odoo product.")
            if self.database.testing is not None:
                reason = "Odoo cleans its own copies. Leave testing out of database."
                raise ValueError(reason)
            if self.odoo.production_jobs is not None and self.background_service is not None:
                raise ValueError("Declare one production background service. Use production_jobs for Odoo.")
        return self.check_size()

    def check_size(self) -> Self:
        if self.odoo and isinstance(self.sizing, Size):
            app, _ = self.sizing.parts(database=True)
            if app.memory < (ODOO_BASE_MIB + 2 * ODOO_WORKER_MIB) * MIB:
                raise ValueError("Increase the memory budget to leave room for Odoo's master, workers and database.")
        return self

    @property
    def database_limit(self) -> Limit | None:
        return self.sizing.parts(database=True)[1] if self.sizing and self.database else None

    @property
    def guest_backup_only(self) -> bool:
        return self.database is None and (self.run.files is None or self.single_instance)

    @property
    def publishing_source(self) -> Publisher | None:
        if odoo := self.odoo:
            return Publisher(odoo.repository, odoo.workflow, odoo.image)
        return self.publisher

    def named_build(self, name: str, image: str | None, run: int | None = None) -> str | tuple[Publisher, int] | Stop:
        source = self.publishing_source
        if source is not None and run is not None and image is None:
            return source, run
        if source is None and image is not None and run is None:
            return image
        named = '"build": "<image>"' if source is None else f'"run": <number>, of a run of {source.workflow} in {source.repository}'
        return Stop(f"A move of {name} names its build as {{{named}}}, and in no other way. Nothing was changed.")

    @property
    def run(self) -> Run:
        app: Limit | None = self.sizing.parts(database=self.database is not None)[0] if self.sizing else None
        mark = self.sizing.mark if self.sizing else None
        if self.single_instance:
            return Run(
                files=BOT_STATE,
                limit=app,
                size_mark=mark,
                bot_settings=self.bot_settings,
            )
        if self.odoo is None:
            return Run(limit=app, size_mark=mark, odoo_bundle=self.odoo_bundle)
        run = self.odoo.run
        policy, settings = self.odoo.testing, self.testing_settings
        database = self.database_limit
        workers = self.sizing.workers if isinstance(self.sizing, WebSize) else None
        arguments = OdooSize.within(app, database, workers).arguments() if app is not None else ("--workers=1",)
        arguments += (f"--gevent-port={events_port_for(self.port)}",)
        return replace(
            run,
            command=run.command + arguments,
            events=True,
            environment={**run.environment, "ODOO_HTTP_PORT": str(self.port)},
            testing_web_endpoints=(*policy.sign_in_endpoints(settings), *policy.service_endpoints(settings, "website")),
            limit=app,
            size_mark=mark,
            odoo_bundle=self.odoo_bundle,
            odoo_secret_names=self.odoo.production_secrets,
        )

    @property
    def bridge_sources(self) -> tuple[str, ...]:
        return tuple(str(source) for source in self.bridge)

    def check(self, container: str, *, events: bool = False) -> Check:
        return Check(
            container,
            self.health_path,
            () if self.odoo is None else self.odoo.check,
            port=self.port,
            events=self.odoo is not None and events,
            heartbeat=self.single_instance,
        )
