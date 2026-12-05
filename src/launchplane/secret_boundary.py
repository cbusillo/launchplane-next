import json
import logging
import sys
from collections.abc import Collection
from copy import copy
from typing import Final, Protocol, TextIO, cast, override

SECRET_REMOVED: Final = "[a secret Launchplane gave this lane, removed]"  # noqa: S105 what replaces a secret, not one
JSON: Final = "application/json"

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None


class Secrets(Protocol):
    def read_secrets(self) -> frozenset[str]: ...
    def secrets_seen(self) -> frozenset[str]: ...


def cleaned(text: str, secrets: Collection[str]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        if secret:
            text = text.replace(secret, SECRET_REMOVED)
    return text


def cleaned_value(value: JsonValue, secrets: Collection[str]) -> JsonValue:
    if isinstance(value, str):
        return cleaned(value, secrets)
    if isinstance(value, list):
        return [cleaned_value(each, secrets) for each in value]
    if isinstance(value, dict):
        return {cleaned(key, secrets): cleaned_value(each, secrets) for key, each in value.items()}
    return value


# One rule for what is answered and for what is stored: a value carries a secret when cleaning would change it.
def carries_a_secret(value: JsonValue, secrets: Collection[str]) -> bool:
    return cleaned_value(value, secrets) != value


def cleaned_body(body: bytes, media_type: str, secrets: Collection[str]) -> bytes:
    text = body.decode(errors="replace")
    if media_type.startswith(JSON):
        return json.dumps(cleaned_value(json.loads(text), secrets)).encode()
    return cleaned(text, secrets).encode()


class KnownSecrets(Protocol):
    def secrets_seen(self) -> frozenset[str]: ...


class CleanedRecord(logging.Filter):
    def __init__(self, secrets: KnownSecrets) -> None:
        super().__init__()
        self.secrets = secrets

    @override
    def filter(self, record: logging.LogRecord) -> logging.LogRecord:
        safe = copy(record)
        secrets = self.secrets.secrets_seen()
        safe.msg, safe.args = record.getMessage(), ()
        if record.exc_info:
            safe.exc_text = logging.Formatter().formatException(record.exc_info)
            safe.exc_info = None
        for name, value in vars(safe).items():
            if isinstance(value, str):
                setattr(safe, name, cleaned(value, secrets))
        return safe


class CleanedStream(logging.StreamHandler[TextIO]):
    def __init__(self, secrets: KnownSecrets, stream: TextIO) -> None:
        super().__init__(stream)
        self.secrets = secrets

    @override
    def format(self, record: logging.LogRecord) -> str:
        return cleaned(super().format(record), self.secrets.secrets_seen())

    @override
    def handleError(self, record: logging.LogRecord) -> None:
        name = cleaned(record.name, self.secrets.secrets_seen())
        sys.stderr.write(f"A log line from {name} could not be written, and is not repeated here uncleaned.\n")


def clean_logs(secrets: KnownSecrets) -> None:
    loggers = [
        logging.getLogger(),
        *(logger for logger in logging.Logger.manager.loggerDict.values() if isinstance(logger, logging.Logger)),
    ]
    for logger in loggers:
        for handler in tuple(logger.handlers):
            if isinstance(handler, CleanedStream) or any(isinstance(rule, CleanedRecord) for rule in handler.filters):
                continue
            if type(handler) is logging.StreamHandler:
                # noinspection PyUnnecessaryCast
                stream = cast(logging.StreamHandler[TextIO], handler)
                safe = CleanedStream(secrets, stream.stream)
                safe.setLevel(stream.level)
                safe.setFormatter(stream.formatter)
                for rule in stream.filters:
                    safe.addFilter(rule)
                logger.removeHandler(stream)
                logger.addHandler(safe)
            else:
                handler.addFilter(CleanedRecord(secrets))
