from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import file_digest, sha256
from pathlib import Path
from re import fullmatch
from typing import Final

from pydantic import AwareDatetime, BaseModel, Field

from launchplane.backup import BackupFacts, Snapshot
from launchplane.guest_backup import tar_chunks

IMPORT_DIRECTORY: Final = Path("/run/launchplane/legacy-imports")
DIGEST: Final = r"[0-9a-f]{64}"
LEGACY_SOURCE: Final = "legacy-production"


class LegacyImportError(ValueError):
    pass


class CheckedCapture(BaseModel, extra="forbid", frozen=True):
    registration: int = Field(gt=0)
    guest: int = Field(ge=100)
    volume: str
    capture: AwareDatetime
    archive_sha256: str = Field(pattern=f"^{DIGEST}$")


def checked_capture(folder: Path, digest: str, registration: int) -> CheckedCapture:
    if not fullmatch(DIGEST, digest) or folder.resolve() != folder:
        raise LegacyImportError("The checked capture directory is invalid.")
    try:
        raw = (folder / "checked.json").read_bytes()
        receipt = CheckedCapture.model_validate_json(raw)
    except OSError as error:
        raise LegacyImportError("The checked capture receipt is missing.") from error
    except ValueError as error:
        raise LegacyImportError("The checked capture receipt is invalid or has changed.") from error
    if sha256(raw).hexdigest() != digest:
        raise LegacyImportError("The staged capture receipt has changed.")
    if receipt.volume.rpartition("/")[0].endswith(f":backup/ct/{receipt.guest}") is False:
        raise LegacyImportError("The checked capture volume does not match its source guest.")
    if receipt.registration != registration or receipt.capture > datetime.now(UTC):
        raise LegacyImportError("The checked capture does not match this registration or has a future timestamp.")
    return receipt


def legacy_snapshot(root: Path, digest: str, product: str, registration: int, generation: str) -> Snapshot:
    receipt = checked_capture(root / digest, digest, registration)
    facts = BackupFacts(
        product=product,
        lane=LEGACY_SOURCE,
        data_set=str(receipt.guest),
        generation=generation,
        build="",
        settings_revision="",
        files=True,
        registration=registration,
    )
    return Snapshot(digest, digest, receipt.capture, facts, received=True)


@contextmanager
def legacy_archive(root: Path, source: Snapshot) -> Generator[Iterator[bytes]]:
    registration = source.facts.registration
    if source.facts.lane != LEGACY_SOURCE or registration is None:
        raise LegacyImportError("The import has no checked legacy source.")
    folder = root / source.name
    receipt = checked_capture(folder, source.name, registration)
    try:
        with (folder / "plain.tar").open("rb") as archive:
            if file_digest(archive, "sha256").hexdigest() != receipt.archive_sha256:
                raise LegacyImportError("The staged database and filestore no longer match the checked capture.")
            archive.seek(0)
            yield tar_chunks(iter(lambda: archive.read(256 * 1024), b""))
    except OSError as error:
        raise LegacyImportError("Could not read the staged database and filestore.") from error
