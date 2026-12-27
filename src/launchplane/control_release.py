import re
from typing import Final

PRODUCT: Final = "launchplane"
CONTROL_ACTOR: Final = "Launchplane control host"
RELEASES_ITSELF: Final = "Launchplane updates itself."
DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")


# Only the gated release moves Launchplane's own production, and nothing moves its other lanes.
def is_control(product: str, lane: str) -> bool:
    return product == PRODUCT and lane != "production"
