import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Collection
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Final

from docker import DockerClient
from docker.auth import resolve_repository_name
from docker.errors import ImageNotFound

from launchplane.docker_answers import (
    DOCKER_IMAGE_FETCH,
    DOCKER_IMAGE_LIST,
    ContainerHostError,
    ContainerHostRefused,
    attempting,
    checked,
    container_summaries,
)
from launchplane.host_secrets import HostSecrets
from launchplane.pull import NOT_OFFERED
from launchplane.secret_boundary import cleaned

PULL_SECONDS: Final = 180.0
# A step can fetch an image before anything on record names it.
JUST_FETCHED: Final = timedelta(hours=1)
# The images being removed, by server. A request is on record before its image is looked for, and an image is named here
# before the records are read. So a removal sees the request, or the look for that image waits for it. No other look waits.
LEAVING: Final[dict[tuple[str, str], Event]] = {}


class ImageUnreachable(ContainerHostRefused):
    pass


class HostImages:
    def __init__(self, client: DockerClient, address: str, secrets: HostSecrets) -> None:
        self.client = client
        self.address = address
        self.secrets = secrets
        self.registry = os.environ.get("LAUNCHPLANE_REGISTRY")
        self.login = {
            "username": os.environ.get("LAUNCHPLANE_REGISTRY_USER", ""),
            "password": os.environ.get("LAUNCHPLANE_REGISTRY_PASSWORD", ""),
        }
        if self.login["password"]:
            secrets.note([self.login["password"]])

    def has_image(self, image: str) -> bool:
        if leaving := LEAVING.get((self.address, image)):
            leaving.wait()
        with attempting(f"Looking up image {image}", self.address):
            try:
                self.client.images.get(image)
            except ImageNotFound:
                return False
        return True

    def unused(self, repositories: Collection[str]) -> list[str]:
        with attempting("Looking for images no container uses", self.address):
            images = checked(DOCKER_IMAGE_LIST, self.client.api.images(), "image list")  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            used = {each.image_id for each in container_summaries(self.client.api.containers(all=True))}  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        names = [name for image in images if image.id not in used for name in image.digests or ()]
        return [name for name in names if name.partition("@")[0] in repositories]

    def remove(self, image: str, is_needed: Callable[[], bool]) -> bool:
        removed = False
        with attempting(f"Removing image {image}", self.address), suppress(ImageNotFound):
            found = checked(DOCKER_IMAGE_FETCH, self.client.images.get(image).attrs, f"description of {image}")
            if datetime.now(UTC) - found.metadata.fetched_at < JUST_FETCHED:
                return False
            gone = LEAVING[self.address, image] = Event()
            try:
                if not is_needed():
                    self.client.images.remove(image)
                    removed = True
            finally:
                LEAVING.pop((self.address, image), None)
                gone.set()
        return removed

    def ensure(self, image: str, *, published: bool = False) -> None:
        if self.has_image(image):
            return
        action = f"Fetching image {image} on {self.address}"
        started = time.monotonic()
        try:
            self.pull(image, published=published)
            with attempting(f"Verifying fetched image {image}", self.address):
                self.client.images.get(image)
        except subprocess.TimeoutExpired:
            raise ImageUnreachable(f"{action} exceeded its {PULL_SECONDS:g} s deadline.") from None
        except (ContainerHostError, OSError) as error:
            failure = ContainerHostRefused if isinstance(error, ContainerHostRefused) else ImageUnreachable
            raise failure(f"{action} failed: {cleaned(str(error), self.secrets.seen)}") from None
        logging.getLogger(__name__).info("Fetched %s in %.2f s", image, time.monotonic() - started)

    def pull(self, image: str, *, published: bool) -> None:
        registry, _ = resolve_repository_name(image)
        api = self.client.api
        options = {
            "image": image,
            "address": self.address,
            "version": api.api_version,
            "cert": api.cert,
            "verify": api.verify,
            "login": self.login if published and registry == self.registry else {},
            "seconds": PULL_SECONDS,
        }
        result = subprocess.run(
            [sys.executable, "-m", "launchplane.pull"],
            input=json.dumps(options),
            capture_output=True,
            text=True,
            timeout=PULL_SECONDS,
            check=False,
        )
        if result.returncode == -signal.SIGALRM:
            raise subprocess.TimeoutExpired("image pull", PULL_SECONDS)
        if result.returncode:
            failure = ContainerHostRefused if result.returncode == NOT_OFFERED else ContainerHostError
            raise failure(result.stderr.strip() or f"Image pull exited with status {result.returncode}.")
