import json
import re
from ipaddress import IPv4Address, IPv4Network
from typing import Annotated, Final, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, Field, model_validator

SettingName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,199}$")]
ModelName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*$")]
FieldName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
XmlId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+$")]
SecretName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")]
PrivateVariable = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,127}$")]


def refuse_process_variables(settings: dict[str, str]) -> dict[str, str]:
    if any(key.startswith(("PG", "ODOO_", "LD_", "PYTHON")) or key == "PATH" for key in settings):
        reason = "Private settings cannot replace database, Odoo or process configuration."
        raise ValueError(reason)
    return settings


# Each environment variable, and the private file that fills it.
PrivateVariables = Annotated[dict[PrivateVariable, SecretName], AfterValidator(refuse_process_variables)]
HOST_NAME: Final = r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,251}[a-zA-Z0-9]$"
SCHEDULED_JOBS: Final = "scheduled_jobs"
SIGN_IN_PROVIDER: Final = "sign_in_provider"
# The Odoo parameters that make a chosen sign-in provider the one Odoo uses. A preview takes these with the sign-in.
SIGN_IN_PARAMETERS: Final = frozenset({"authentik_sso.provider_name"})
PUBLIC_CONNECTION_SETTINGS: Final = frozenset({"shopify.shop_url_key"})
CREDENTIAL: Final = (
    r"(^|[._-])(?:key|tokens?|secrets?|pass(?:word|wd|phrase)?|pwd|auth(?:token|key|secret)?|session[._-]?id|"
    r"(?:access|refresh)tokens?|clientsecret|secretkey|privkey|"
    r"cert(?:ificate)?|credentials?|(?:web)?hook[._-]?url|(?:api|private|client|access|consumer|signing|hmac)key)([._-]|$)"
)


TestingPart = Literal["website", "jobs"]
PRIVATE_SOURCE_NETWORKS: Final = tuple(
    IPv4Network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")
)


class TestEndpoint(BaseModel, extra="forbid", frozen=True):
    hostname: str = Field(pattern=HOST_NAME)
    address: IPv4Address | None = Field(default=None, exclude_if=lambda value: value is None)
    port: int = Field(default=443, gt=0, le=65535)
    private: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def check_private_address(self) -> TestEndpoint:
        if self.private and (self.address is None or not any(self.address in network for network in PRIVATE_SOURCE_NETWORKS)):
            raise ValueError("A private testing source needs its private address. Use a hostname for an outside HTTPS service.")
        return self


def check_endpoint_conflicts(endpoints: tuple[TestEndpoint, ...], existing: tuple[TestEndpoint, ...] = ()) -> None:
    for number, endpoint in enumerate(endpoints):
        conflicts = [other for other in (*existing, *endpoints[number + 1 :]) if other.port == endpoint.port]
        if any(other.hostname.lower() == endpoint.hostname.lower() or endpoint.private or other.private for other in conflicts):
            raise ValueError(
                f"Destination {endpoint.hostname} conflicts on port {endpoint.port}. Use separate ports for these services."
            )


class TestService(BaseModel, extra="forbid", frozen=True):
    destination: TestEndpoint
    parts: tuple[TestingPart, ...] = Field(min_length=1)
    check_model: ModelName
    check_method: str = Field(pattern=r"^action_(?:verify|check|test)_[a-z][a-z0-9_]*$")
    account: dict[FieldName, str | bool | int] = Field(min_length=1)
    required_records: tuple[XmlId, ...] = ()
    parameters: dict[SettingName, str] = {}
    credentials: dict[SettingName, SecretName] = {}
    jobs: tuple[XmlId, ...] = ()

    @model_validator(mode="after")
    def check_settings(self) -> TestService:
        if self.jobs and "jobs" not in self.parts:
            raise ValueError("Scheduled actions need the jobs part in the testing service declaration.")
        address = self.destination.address
        if address is not None and not self.destination.private:
            raise ValueError("An outside testing service needs just its hostname. Use a fixed address only for a private source.")
        if any(re.search(CREDENTIAL, name, re.IGNORECASE) for name in self.parameters.keys() - PUBLIC_CONNECTION_SETTINGS):
            raise ValueError("Name the testing key file under credentials instead of putting a credential in parameters.")
        return self


class TestSignIn(BaseModel, extra="forbid", frozen=True):
    client_id: str = Field(min_length=1)
    # The sign-in application that accepts the product's preview addresses. Without it, previews have no sign-in.
    preview_client_id: str = Field(default="", exclude_if=lambda client: not client)
    auth_endpoint: str
    validation_endpoint: str
    data_endpoint: str = ""
    scope: str = "openid profile email"

    @model_validator(mode="after")
    def clean_urls(self) -> TestSignIn:
        for value in (self.auth_endpoint, self.validation_endpoint, self.data_endpoint):
            if value:
                url = urlsplit(value)
                if (
                    url.scheme != "https"
                    or not url.hostname
                    or url.username is not None
                    or url.query
                    or url.fragment
                    or any(character.isspace() for character in value)
                ):
                    raise ValueError("Testing sign-in endpoints must be plain HTTPS URLs.")
                _ = url.port
        if not self.auth_endpoint or not self.validation_endpoint:
            raise ValueError("Testing sign-in needs authorization and validation endpoints.")
        return self

    def for_lane(self, lane: str) -> dict[str, str] | None:
        client = {"testing": self.client_id, "production": ""}.get(lane, self.preview_client_id)
        return self.model_dump(exclude={"preview_client_id"}) | {"client_id": client} if client else None

    def backend_addresses(self) -> set[tuple[str, int]]:
        return {
            (str(url.hostname), url.port or 443)
            for value in (self.validation_endpoint, self.data_endpoint)
            if value
            for url in (urlsplit(value),)
        }


class PublicPhoto(BaseModel, extra="forbid", frozen=True):
    field: FieldName
    parent: FieldName


class TestingPolicy(BaseModel, extra="forbid", frozen=True):
    parameters: dict[SettingName, list[str]] = {}
    credentials: dict[SettingName, list[SecretName]] = {}
    jobs: tuple[XmlId, ...] = ()
    sign_in_providers: dict[XmlId, TestSignIn] = {}
    endpoints: tuple[TestEndpoint, ...] = ()
    anonymize: dict[ModelName, dict[FieldName, str]] = {}
    safe_fields: dict[ModelName, tuple[FieldName, ...]] = {}
    retired_columns: dict[FieldName, tuple[FieldName, ...]] = {}
    public_photos: dict[ModelName, PublicPhoto] = {}
    image_detail: str | None = Field(default=None, pattern=r"^/[A-Za-z0-9][A-Za-z0-9._~/-]{0,199}$")
    services: dict[SettingName, TestService] = Field(default_factory=dict, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def parameters_use_references(self) -> TestingPolicy:
        if (
            any(re.search(CREDENTIAL, name, re.IGNORECASE) for name in self.parameters)
            or self.parameters.keys() & self.credentials.keys()
        ):
            raise ValueError("Declare testing credentials by private reference.")
        destinations = {(endpoint.hostname.lower(), endpoint.port) for endpoint in self.endpoints}
        if any(endpoint.address is None or endpoint.private for endpoint in self.endpoints):
            raise ValueError("A legacy testing endpoint still needs its pinned address. Declare new endpoints under services.")
        if any(not provider.backend_addresses() <= destinations for provider in self.sign_in_providers.values()):
            raise ValueError("Every testing sign-in backend needs an approved network destination.")
        occupied = set(self.parameters) | set(self.credentials) | {SCHEDULED_JOBS, SIGN_IN_PROVIDER}
        for name, service in self.services.items():
            targets = {name, *service.parameters, *service.credentials}
            if occupied & targets or len(targets) != 1 + len(service.parameters) + len(service.credentials):
                raise ValueError(f"Testing service {name} repeats a setting. Give each setting one owner.")
            occupied.update(targets)
        return self

    def check(self, decisions: dict[str, object]) -> None:
        for name, value in decisions.items():
            if name == SCHEDULED_JOBS:
                if type(value) is not bool or (value and not self.jobs):
                    raise ValueError("Scheduled jobs needs a product declaration and a yes or no setting.")
            elif name == SIGN_IN_PROVIDER:
                if not isinstance(value, str) or value not in self.sign_in_providers:
                    raise ValueError("Choose a testing sign-in provider approved by the product.")
            elif type(value) is bool or name in self.services:
                self.check_service_choice(name, value)
            elif not isinstance(value, str) or value not in (self.parameters | self.credentials).get(name, []):
                raise ValueError(f"The product does not approve that testing setting for {name}.")
        self.check_service_routes(decisions)

    def check_service_routes(self, decisions: dict[str, object]) -> None:
        self.service_endpoints(decisions, "website")
        if self.service_endpoints(decisions, "jobs") and not self.approved_jobs(decisions):
            raise ValueError("No scheduled action is enabled. Declare the jobs that need the connection and enable their service.")

    def check_service_choice(self, name: str, value: object) -> None:
        if name not in self.services:
            raise ValueError(f"Testing service {name} is undeclared. Add its testing service declaration, then enable it.")
        if type(value) is not bool:
            raise ValueError(f"Enable or disable testing service {name} with a yes or no setting.")

    def enabled_services(self, decisions: dict[str, object]) -> dict[str, TestService]:
        return {name: service for name, service in self.services.items() if decisions.get(name) is True}

    def service_endpoints(self, decisions: dict[str, object], part: TestingPart) -> tuple[TestEndpoint, ...]:
        ends = tuple(service.destination for service in self.enabled_services(decisions).values() if part in service.parts)
        legacy = self.sign_in_endpoints(decisions) if part == "website" else self.endpoints if decisions.get(SCHEDULED_JOBS) else ()
        check_endpoint_conflicts(ends, legacy)
        return ends

    def approved_jobs(self, decisions: dict[str, object]) -> tuple[str, ...]:
        jobs = self.jobs if decisions.get(SCHEDULED_JOBS) else ()
        return tuple(dict.fromkeys((*jobs, *(job for service in self.enabled_services(decisions).values() for job in service.jobs))))

    def credential_references(self, decisions: dict[str, object]) -> dict[str, str]:
        values = {name: reference for name in self.credentials if isinstance(reference := decisions.get(name), str)}
        for service in self.enabled_services(decisions).values():
            values.update(service.credentials)
        return values

    def credential_variables(self, decisions: dict[str, object]) -> dict[str, str]:
        names = sorted(self.credential_references(decisions))
        return {name: f"LAUNCHPLANE_TEST_SECRET_{number}" for number, name in enumerate(names)}

    def private_references(self, decisions: dict[str, object]) -> dict[str, str]:
        self.check(decisions)
        references = self.credential_references(decisions)
        return {variable: references[name] for name, variable in self.credential_variables(decisions).items()}

    # What a preview takes from Testing's settings: the sign-in, and nothing that holds a key, runs a job or opens a service.
    def preview_sign_in(self, testing: dict[str, object]) -> dict[str, object]:
        name = testing.get(SIGN_IN_PROVIDER)
        provider = self.sign_in_providers.get(name) if isinstance(name, str) else None
        if provider is None or not provider.preview_client_id:
            return {}
        named = {key: testing[key] for key in SIGN_IN_PARAMETERS & testing.keys() if testing[key] in self.parameters.get(key, ())}
        return {SIGN_IN_PROVIDER: name} | named

    def commands_for(self, decisions: dict[str, object], lane: str = "testing") -> dict[str, object]:
        self.check(decisions)
        name = decisions.get(SIGN_IN_PROVIDER)
        sign_in = self.sign_in_providers[name].for_lane(lane) if isinstance(name, str) else None
        parameters = {name: value for name, value in decisions.items() if name in self.parameters}
        for service in self.enabled_services(decisions).values():
            parameters.update(service.parameters)
        remove = set(self.parameters) | set(self.credentials)
        for service in self.services.values():
            remove.update(service.parameters, service.credentials)
        return {
            "remove": sorted(remove),
            "parameters": parameters,
            "credentials": self.credential_variables(decisions),
            "credential_pattern": CREDENTIAL,
            "jobs": self.approved_jobs(decisions),
            "sign_in": sign_in | {"xml_id": name} if sign_in else None,
            "anonymize": self.anonymize,
            "safe_fields": self.safe_fields,
        }

    def sign_in_endpoints(self, decisions: dict[str, object]) -> tuple[TestEndpoint, ...]:
        provider = decisions.get(SIGN_IN_PROVIDER)
        if not isinstance(provider, str):
            return ()
        addresses = self.sign_in_providers[provider].backend_addresses()
        return tuple(endpoint for endpoint in self.endpoints if (endpoint.hostname.lower(), endpoint.port) in addresses)


def setting_rules(policy: TestingPolicy, decisions: dict[str, object], lane: str) -> str:
    return f"settings = json.loads({json.dumps(policy.commands_for(decisions, lane))!r})"
