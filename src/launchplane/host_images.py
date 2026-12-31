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
from threading import Event, Lock
from typing import Final

from docker import DockerClient
from docker.auth import resolve_repository_name
from docker.errors import APIError, ImageNotFound

from launchplane.docker_answers import (
    DOCKER_IMAGE_FETCH,
    DOCKER_IMAGE_LIST,
    NO_REPLY,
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
# The images that may go, by server: None while the records are read, an event once Docker is asked. A request is on record
# before its image is looked for, so the records show it or the look finds the image here. Then the look takes it back, or
# waits for Docker when it is too late for that. A look for any other image never waits. When Docker doesn't answer, the
# event stays here and the image is fetched again.
LEAVING: Final[dict[tuple[str, str], Event | None]] = {}
MARKING: Final = Lock()
LONGEST_WAIT: Final = 10.0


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
        place = self.address, image
        with MARKING:
            going = LEAVING.get(place)
            if going is None:
                LEAVING.pop(place, None)
        if going is not None:
            going.wait(LONGEST_WAIT)
            # Docker has not said whether it is gone, so it does not count as here.
            if place in LEAVING:
                return False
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
            place, gone, answered = (self.address, image), Event(), True
            with MARKING:
                LEAVING[place] = None
            try:
                if is_needed():
                    return False
                with MARKING:
                    if place not in LEAVING:
                        return False
                    LEAVING[place] = gone
                try:
                    self.client.images.remove(image)
                except NO_REPLY as error:
                    answered = isinstance(error, APIError)
                    raise
                removed = True
            finally:
                with MARKING:
                    if answered:
                        LEAVING.pop(place, None)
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
            with MARKING:
                LEAVING.pop((self.address, image), None)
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
