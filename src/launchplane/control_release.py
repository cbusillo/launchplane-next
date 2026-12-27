import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Final

PRODUCT: Final = "launchplane"
RELEASES_ITSELF: Final = "Launchplane updates itself."
DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")


# Only the gated release moves Launchplane's own production, and nothing moves its other lanes.
def is_control(product: str, lane: str) -> bool:
    return product == PRODUCT and lane != "production"


def write_control_record(path: Path, contents: str) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            temporary.write(contents.encode())
            temporary.flush()
            os.fsync(temporary.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
