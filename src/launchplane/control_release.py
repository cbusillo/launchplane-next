import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Final

PRODUCT: Final = "launchplane"
CONTROL_ACTOR: Final = "Launchplane control host"
RELEASES_ITSELF: Final = "Launchplane updates itself."
DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")


# Only the gated release moves Launchplane's own production, and nothing moves its other lanes.
def is_control(product: str, lane: str) -> bool:
    return product == PRODUCT and lane != "production"


# Its own release changes it, from its own server. Nothing else may ask, and no worker takes the work up.
def is_own_production(product: object, lane: object) -> bool:
    return (product, lane) == (PRODUCT, "production")


def save_control_file(path: Path, contents: str) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(contents.encode())
            stream.flush()
            os.fsync(stream.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
