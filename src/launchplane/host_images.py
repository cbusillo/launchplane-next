import json
import logging
import os
import signal
import ssl
import subprocess
import sys
import time
from contextlib import suppress

from aiodocker import Docker
from docker import DockerClient
from docker.auth import resolve_repository_name
from docker.errors import ImageNotFound

from launchplane.docker_answers import ContainerHostError, ContainerHostRefused, attempting
from launchplane.host_secrets import HostSecrets
from launchplane.secret_boundary import cleaned

PULL_SECONDS = 180.0


def async_client(client: DockerClient) -> Docker:
    api = client.api
    tls = None
    if isinstance(api.cert, tuple):
        tls = ssl.create_default_context(cafile=api.verify if isinstance(api.verify, str) else None)
        tls.load_cert_chain(*api.cert)
    return Docker(url=api.base_url, ssl_context=tls)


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

    def ensure(self, image: str, *, published: bool = False) -> None:
        action = f"Fetching image {image} on {self.address}"
        with attempting(f"Looking up image {image}", self.address), suppress(ImageNotFound):
            self.client.images.get(image)
            return
        started = time.monotonic()
        try:
            self.pull(image, published=published)
            with attempting(f"Verifying fetched image {image}", self.address):
                self.client.images.get(image)
        except subprocess.TimeoutExpired:
            raise ContainerHostRefused(f"{action} exceeded its {PULL_SECONDS:g} s deadline.") from None
        except (ContainerHostError, OSError) as error:
            raise ContainerHostRefused(f"{action} failed: {cleaned(str(error), self.secrets.seen)}") from None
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
            raise ContainerHostRefused(result.stderr.strip() or f"Image pull exited with status {result.returncode}.")
