import re
from typing import Final

PRODUCT: Final = "launchplane"
DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")


def is_control(product: str, lane: str) -> bool:
    return (product, lane) == (PRODUCT, "testing")
