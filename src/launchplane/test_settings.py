import json
import re
from ipaddress import IPv4Address
from typing import Annotated, Final
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, model_validator

SettingName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,199}$")]
ModelName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*$")]
FieldName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
XmlId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+$")]
SecretName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")]
HOST_NAME: Final = r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,251}[a-zA-Z0-9]$"
SCHEDULED_JOBS: Final = "scheduled_jobs"
SIGN_IN_PROVIDER: Final = "sign_in_provider"
CREDENTIAL: Final = (
    r"(^|[._-])(?:key|tokens?|secrets?|pass(?:word|wd|phrase)?|pwd|auth(?:token|key|secret)?|session[._-]?id|"
    r"(?:access|refresh)tokens?|clientsecret|secretkey|privkey|"
    r"cert(?:ificate)?|credentials?|(?:web)?hook[._-]?url|(?:api|private|client|access|consumer|signing|hmac)key)([._-]|$)"
)


class TestEndpoint(BaseModel, extra="forbid", frozen=True):
    hostname: str = Field(pattern=HOST_NAME)
    address: IPv4Address
    port: int = Field(default=443, gt=0, le=65535)


class TestSignIn(BaseModel, extra="forbid", frozen=True):
    client_id: str = Field(min_length=1)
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

    def backend_addresses(self) -> set[tuple[str, int]]:
        return {
            (str(url.hostname), url.port or 443)
            for value in (self.validation_endpoint, self.data_endpoint)
            if value
            for url in (urlsplit(value),)
        }


class TestingPolicy(BaseModel, extra="forbid", frozen=True):
    parameters: dict[SettingName, list[str]] = {}
    credentials: dict[SettingName, list[SecretName]] = {}
    jobs: tuple[XmlId, ...] = ()
    sign_in_providers: dict[XmlId, TestSignIn] = {}
    endpoints: tuple[TestEndpoint, ...] = ()
    anonymize: dict[ModelName, dict[FieldName, str]] = {}
    safe_fields: dict[ModelName, tuple[FieldName, ...]] = {}
    retired_columns: dict[FieldName, tuple[FieldName, ...]] = {}

    @model_validator(mode="after")
    def parameters_use_references(self) -> TestingPolicy:
        if (
            any(re.search(CREDENTIAL, name, re.IGNORECASE) for name in self.parameters)
            or self.parameters.keys() & self.credentials.keys()
        ):
            raise ValueError("Declare testing credentials by private reference.")
        destinations = {(endpoint.hostname.lower(), endpoint.port) for endpoint in self.endpoints}
        if any(not provider.backend_addresses() <= destinations for provider in self.sign_in_providers.values()):
            raise ValueError("Every testing sign-in backend needs an approved network destination.")
        return self

    def check(self, decisions: dict[str, object]) -> None:
        for name, value in decisions.items():
            if name == SCHEDULED_JOBS:
                if type(value) is not bool or (value and not self.jobs):
                    raise ValueError("Scheduled jobs needs a product declaration and a yes or no setting.")
            elif name == SIGN_IN_PROVIDER:
                if not isinstance(value, str) or value not in self.sign_in_providers:
                    raise ValueError("Choose a testing sign-in provider approved by the product.")
            elif not isinstance(value, str) or value not in (self.parameters | self.credentials).get(name, []):
                raise ValueError(f"The product does not approve that testing setting for {name}.")

    def credential_variables(self, decisions: dict[str, object]) -> dict[str, str]:
        return {
            name: f"LAUNCHPLANE_TEST_SECRET_{number}"
            for number, name in enumerate(sorted(self.credentials.keys() & decisions.keys()))
        }

    def private_references(self, decisions: dict[str, object]) -> dict[str, str]:
        references: dict[str, str] = {}
        for name, variable in self.credential_variables(decisions).items():
            reference = decisions[name]
            if not isinstance(reference, str):
                raise ValueError("Choose the named credential approved by the product.")
            references[variable] = reference
        return references

    def commands_for(self, decisions: dict[str, object]) -> dict[str, object]:
        self.check(decisions)
        sign_in = decisions.get(SIGN_IN_PROVIDER)
        return {
            "remove": sorted(self.parameters.keys() | self.credentials.keys()),
            "parameters": {name: value for name, value in decisions.items() if name in self.parameters},
            "credentials": self.credential_variables(decisions),
            "credential_pattern": CREDENTIAL,
            "jobs": self.jobs if decisions.get(SCHEDULED_JOBS) else (),
            "sign_in": self.sign_in_providers[sign_in].model_dump() | {"xml_id": sign_in} if isinstance(sign_in, str) else None,
            "anonymize": self.anonymize,
            "safe_fields": self.safe_fields,
        }

    def sign_in_endpoints(self, decisions: dict[str, object]) -> tuple[TestEndpoint, ...]:
        provider = decisions.get(SIGN_IN_PROVIDER)
        if not isinstance(provider, str):
            return ()
        addresses = self.sign_in_providers[provider].backend_addresses()
        return tuple(endpoint for endpoint in self.endpoints if (endpoint.hostname.lower(), endpoint.port) in addresses)


def setting_rules(policy: TestingPolicy, decisions: dict[str, object]) -> str:
    return f"settings = json.loads({json.dumps(policy.commands_for(decisions))!r})"
