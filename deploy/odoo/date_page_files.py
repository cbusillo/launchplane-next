"""Date each page file by its content. Odoo refreshes open pages when a date changes, and a build gives every file a new one."""

import os
import sys
from hashlib import sha256
from pathlib import Path


def date_page_files(addons: Path) -> None:
    for file in addons.glob("*/static/**/*"):
        if file.is_file():
            # Seven digits stay within the years that every file system knows.
            date = int(sha256(file.read_bytes()).hexdigest()[:7], 16)
            os.utime(file, (date, date))


if __name__ == "__main__":
    for folder in sys.argv[1:]:
        date_page_files(Path(folder))
