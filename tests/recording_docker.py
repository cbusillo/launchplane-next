import builtins
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, cast

import docker
from docker.errors import APIError, NotFound

from launchplane.docker_answers import files_in, tar_of

STARTED = "2026-11-15T20:00:00Z"
NOT_READY = 2


def as_docker_client(fake: object) -> docker.DockerClient:
    return cast("docker.DockerClient", fake)


@dataclass
class ExecResult:
    exit_code: int
    output: bytes = b""


@dataclass
class RecordingContainer:
    name: str
    labels: dict[str, str]
    environment: list[str]
    files: dict[str, bytes]
    removed: bool = False
    status: str = "created"
    calls: list[str] = field(default_factory=list[str])
    # What each command run in it answers, in the order they are run; a command past the end is refused.
    answers: list[ExecResult] = field(default_factory=list[ExecResult])
    # Which of start, stop and remove Docker refuses for it.
    refuses: set[str] = field(default_factory=set[str])
    restart_count: int = 0
    mounts: list[dict[str, str | bool]] = field(default_factory=list[dict[str, str | bool]])
    entrypoint: list[str] | None = None

    def sent(self, command: str, call: str) -> None:
        self.calls.append(call)
        if command in self.refuses:
            raise APIError(f"409 Conflict: cannot {command} {self.name}")

    # Its fields already hold what Docker would answer now.
    def reload(self) -> None:
        pass

    def get_archive(self, path: str) -> tuple[list[bytes], dict[str, Any]]:
        if path not in self.files:
            raise NotFound(f"Could not find the file {path} in container {self.name}")
        return [tar_of(path.rsplit("/", 1)[1], self.files[path])], {}

    def put_archive(self, folder: str, archive: bytes) -> bool:
        for name, (content, _changed_at) in files_in(archive).items():
            self.calls.append(f"write {folder}/{name}")
            self.files[f"{folder}/{name}"] = content
        return True

    @property
    def attrs(self) -> dict[str, Any]:
        state = {"Running": True, "Restarting": False, "Paused": False, "StartedAt": STARTED, "ExitCode": 0}
        return {
            "Mounts": self.mounts,
            "Name": f"/{self.name}",
            "Config": {"Env": self.environment, "Entrypoint": self.entrypoint},
            "NetworkSettings": self.listed["NetworkSettings"],
            "State": state,
            "RestartCount": self.restart_count,
        }

    @property
    def listed(self) -> dict[str, Any]:
        return {
            "Names": [f"/{self.name}"],
            "Image": "image",
            "State": self.status,
            "Labels": self.labels,
            "NetworkSettings": {"Networks": {}},
            "Mounts": self.mounts,
        }

    def logs(self, tail: int | None = None) -> bytes:
        self.calls.append(f"logs {tail}")
        return b""

    def start(self) -> None:
        self.sent("start", "start")
        self.status = "running"

    def wait(self, timeout: int) -> dict[str, int]:
        self.calls.append(f"wait {timeout} s")
        self.status = "exited"
        return {"StatusCode": 0}

    def stop(self, timeout: int) -> None:
        self.sent("stop", f"stop within {timeout} s")
        self.status = "exited"

    def remove(self, force: bool = False) -> None:
        self.sent("remove", "remove by force" if force else "remove")
        self.removed = True

    def exec_run(self, command: list[str]) -> ExecResult:
        self.calls.append(" ".join(command))
        return self.answers.pop(0) if self.answers else ExecResult(NOT_READY)


def has_labels(found: RecordingContainer, wanted: object) -> bool:
    labels = [wanted] if isinstance(wanted, str) else cast("list[str]", wanted or [])
    named = [label.partition("=") for label in labels]
    return all(found.labels.get(name) == value if separator else name in found.labels for name, separator, value in named)


@dataclass
class RecordingContainers:
    by_name: dict[str, RecordingContainer] = field(default_factory=dict[str, RecordingContainer])

    def create(self, _image: str, _command: builtins.list[str] | None = None, **options: object) -> RecordingContainer:
        name = cast("str", options["name"])
        given = cast("dict[str, str]", options["environment"])
        made = RecordingContainer(
            name,
            dict(cast("dict[str, str]", options["labels"])),
            [f"{key}={value}" for key, value in given.items()],
            {},
            entrypoint=cast("list[str] | None", options.get("entrypoint")),
        )
        self.by_name[name] = made
        return made

    def get(self, name: str) -> RecordingContainer:
        if name not in self.by_name or self.by_name[name].removed:
            raise NotFound(f"No such container: {name}")
        return self.by_name[name]

    def list(self, **options: object) -> builtins.list[RecordingContainer]:
        filters = cast("dict[str, object]", options.get("filters") or {})
        status = filters.get("status")
        return [
            found
            for found in self.by_name.values()
            if not found.removed and has_labels(found, filters.get("label")) and status in (None, found.status)
        ]


@dataclass
class RecordingNetwork:
    made: dict[str, dict[str, Any]]
    attrs: dict[str, Any]

    def remove(self) -> None:
        del self.made[self.attrs["Name"]]


@dataclass
class RecordingNetworks:
    made: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])

    def get(self, name: str) -> RecordingNetwork:
        if name not in self.made:
            raise NotFound(f"network {name} not found")
        return RecordingNetwork(self.made, self.made[name])

    def list(self, *, filters: dict[str, str]) -> list[RecordingNetwork]:
        return [RecordingNetwork(self.made, found) for found in [*self.made.values()] if filters["label"] in found["Labels"]]

    def create(self, name: str, **options: object) -> None:
        labels = cast(dict[str, str], options.get("labels") or {})
        internal = options.get("internal", False)
        self.made[name] = {"Name": name, "Internal": internal, "Options": options.get("options"), "Labels": labels}


@dataclass(frozen=True)
class RecordingImage:
    id: str
    attrs: dict[str, Any] = field(default_factory=lambda: {"Config": {"Entrypoint": ["/entry"], "Cmd": ["serve"]}})


class RecordingImages:
    @staticmethod
    def get(image: str) -> RecordingImage:
        return RecordingImage(image)


@dataclass
class RecordingApi:
    made: RecordingContainers
    system_times: Iterator[str] = field(default_factory=lambda: iter(()))

    def containers(self, **options: object) -> list[dict[str, Any]]:
        return [found.listed for found in self.made.list(filters=options.get("filters"))]

    @staticmethod
    def networks() -> list[object]:
        return []

    @staticmethod
    def volumes(**_options: object) -> dict[str, object]:
        return {"Volumes": []}

    def inspect_container(self, container: str) -> dict[str, Any]:
        if container in self.made.by_name:
            return self.made.by_name[container].attrs
        state = {"Running": True, "Restarting": False, "Paused": False, "StartedAt": STARTED, "ExitCode": 0}
        return {"Name": f"/{container}", "Config": {"Env": []}, "State": state}

    def info(self) -> dict[str, Any]:
        return {"SystemTime": next(self.system_times)}


class RecordingDocker:
    def __init__(self) -> None:
        self.containers = RecordingContainers()
        self.networks = RecordingNetworks()
        self.images = RecordingImages()
        self.api = RecordingApi(self.containers)

    def as_client(self) -> docker.DockerClient:
        return as_docker_client(self)
