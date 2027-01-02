import json
import re
from pathlib import Path
from typing import Final

# The live site's own front door. The image carries it, so that a copy of Launchplane, which has no door, refuses the same.
DOOR: Final = Path("/opt/project/door.conf")
OPEN_CALLS: Final = re.compile(
    r'^map "\$request_method \$request_uri" \$launchplane_seat_call [{]\n(.*?)^[}]', re.MULTILINE | re.DOTALL
)
OPEN_CALL: Final = re.compile(r'^\s*"(~\^)?(.+)" /_launchplane_seat_(?:open|session|picture);$', re.MULTILINE)
REFUSAL: Final = re.compile(r"location @not_open [{].*? return 404 '([{].*?[}])'; [}]")


# Nothing is open when the door can't be read.
def is_open_to_seats(method: str, address: str) -> bool:
    try:
        listed = OPEN_CALLS.search(DOOR.read_text())
    except OSError:
        return False
    call = f"{method} {address}"
    for is_pattern, said in OPEN_CALL.findall(listed[1]) if listed else ():
        # nginx compares a plain entry without regard to case, and a pattern exactly.
        if re.search(f"^{said}", call) if is_pattern else said.casefold() == call.casefold():
            return True
    return False


def seat_refusal() -> dict[str, str]:
    try:
        said = REFUSAL.search(DOOR.read_text())
    except OSError:
        said = None
    return json.loads(said[1]) if said else {"error": "This copy of Launchplane can't read what seats may do here."}
