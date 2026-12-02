import json
import re
from ipaddress import IPv4Address
from typing import Annotated

from pydantic import BaseModel, Field, model_validator

SettingName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,199}$")]
ModelName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*$")]
FieldName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
XmlId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+$")]
SecretName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")]
HOST_NAME = r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,251}[a-zA-Z0-9]$"
SCHEDULED_JOBS = "scheduled_jobs"
CREDENTIAL = (
    r"(^|[._-])(?:key|tokens?|secrets?|pass(?:word|wd|phrase)?|pwd|auth(?:token|key|secret)?|session[._-]?id|"
    r"(?:access|refresh)tokens?|clientsecret|secretkey|privkey|"
    r"cert(?:ificate)?|credentials?|(?:web)?hook[._-]?url|(?:api|private|client|access|consumer|signing|hmac)key)([._-]|$)"
)


class TestEndpoint(BaseModel, extra="forbid", frozen=True):
    hostname: str = Field(pattern=HOST_NAME)
    address: IPv4Address
    port: int = Field(default=443, gt=0, le=65535)


class TestingPolicy(BaseModel, extra="forbid", frozen=True):
    parameters: dict[SettingName, list[str]] = {}
    credentials: dict[SettingName, list[SecretName]] = {}
    jobs: tuple[XmlId, ...] = ()
    endpoints: tuple[TestEndpoint, ...] = ()
    anonymize: dict[ModelName, dict[FieldName, str]] = {}
    safe_fields: dict[ModelName, tuple[FieldName, ...]] = {}

    @model_validator(mode="after")
    def parameters_use_references(self) -> TestingPolicy:
        if (
            any(re.search(CREDENTIAL, name, re.IGNORECASE) for name in self.parameters)
            or self.parameters.keys() & self.credentials.keys()
        ):
            raise ValueError("Declare testing credentials by private reference.")
        return self

    def check(self, decisions: dict[str, object]) -> None:
        for name, value in decisions.items():
            if name == SCHEDULED_JOBS:
                if type(value) is not bool or (value and not self.jobs):
                    raise ValueError("Scheduled jobs needs a product declaration and a yes or no setting.")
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
        return {
            "remove": sorted(self.parameters.keys() | self.credentials.keys()),
            "parameters": {name: value for name, value in decisions.items() if name in self.parameters},
            "credentials": self.credential_variables(decisions),
            "credential_pattern": CREDENTIAL,
            "jobs": self.jobs if decisions.get(SCHEDULED_JOBS) else (),
            "anonymize": self.anonymize,
            "safe_fields": self.safe_fields,
        }


def setting_rules(policy: TestingPolicy, decisions: dict[str, object]) -> str:
    return f"settings = json.loads({json.dumps(policy.commands_for(decisions))!r})"
