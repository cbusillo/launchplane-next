"""Generate the synthetic filestore from a two-column size/count table on standard input."""

import os
import sys
from pathlib import Path


def fill(directory: Path) -> None:
    directory.mkdir()
    for bucket in range(256):
        (directory / f"{bucket:02x}").mkdir()
    count = total = 0
    for line in sys.stdin:
        size, copies = map(int, line.split())
        for _ in range(copies):
            with (directory / f"{count % 256:02x}" / str(count)).open("xb") as output:
                remaining = size
                while remaining:
                    chunk = min(remaining, 1024 * 1024)
                    output.write(os.urandom(chunk))
                    remaining -= chunk
            total += size
            count += 1
    print(f"{count} invented files, {total} bytes", flush=True)  # noqa: T201


if __name__ == "__main__":
    fill(Path(sys.argv[1]))
