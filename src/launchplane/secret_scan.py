import re
import subprocess
from bisect import bisect_left
from collections.abc import Callable, Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Timer
from typing import IO, Final, NamedTuple

GITLEAKS: Final = Path("/usr/local/bin/gitleaks")
CONFIG: Final = Path(__file__).with_name("gitleaks.toml")
COPY_SCANNER: Final = Path("/opt/launchplane-gitleaks")
COPY_CONFIG: Final = Path("/opt/launchplane-gitleaks.toml")
COPY_MODULE: Final = Path("/opt/launchplane_secret_scan.py")
SECRET_FOUND: Final = 42
REFUSED_TRANSCRIPT: Final = "The transcript looks like it contains a secret. Record the decision again without it."
REPORT: Final = '{{range .}}{{printf "%s\\t%d\\n" .RuleID .StartLine}}{{end}}'
REPORT_LINE: Final = re.compile(r"([a-zA-Z0-9_-]+)\t([1-9][0-9]*)")
SCAN_FAILURES: Final = (OSError, UnicodeError)


class SecretScanUnavailable(RuntimeError):
    pass


class Finding(NamedTuple):
    rule: str
    line: int


class FieldFinding(NamedTuple):
    rule: str
    field: str


class LineCounter:
    def __init__(self, stream: IO[bytes]) -> None:
        self.stream = stream
        self.lines = 0

    def write(self, buffer: bytes) -> int:
        written = self.stream.write(buffer)
        self.lines += buffer.count(b"\n")
        return written


def scanner_command(binary: Path, config: Path) -> list[str]:
    return [
        str(binary),
        "stdin",
        "--config",
        str(config),
        "--no-banner",
        "--ignore-gitleaks-allow",
        "--redact=100",
        "--exit-code",
        str(SECRET_FOUND),
    ]


def read_findings(report: Path) -> list[Finding]:
    result: list[Finding] = []
    for row in report.read_text(encoding="utf-8").splitlines():
        match = REPORT_LINE.fullmatch(row)
        if match is None:
            raise SecretScanUnavailable("The scanner returned invalid finding metadata.")
        line = int(match[2]) - 1
        if line == 0:
            raise SecretScanUnavailable("The scanner reported a finding outside the submitted text.")
        result.append(Finding(match[1], line))
    if not result:
        raise SecretScanUnavailable("The scanner found something without reporting its metadata.")
    return result


def scan(
    write: Callable[[IO[bytes]], None],
    *,
    binary: Path = GITLEAKS,
    config: Path = CONFIG,
    timeout: int,
) -> list[Finding]:
    try:
        with TemporaryDirectory(prefix="launchplane-secret-scan-") as folder:
            destination = Path(folder)
            report, template = destination / "findings", destination / "template"
            template.write_text(REPORT, encoding="utf-8")
            command = [
                *scanner_command(binary, config),
                "--report-format",
                "template",
                "--report-template",
                str(template),
                "--report-path",
                str(report),
            ]
            with subprocess.Popen(  # noqa: S603
                command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=destination, env={}
            ) as scanner:
                deadline = Timer(timeout, scanner.kill)
                deadline.start()
                try:
                    if scanner.stdin is None:
                        raise SecretScanUnavailable("Could not open the scanner input.")
                    with scanner.stdin as stream:
                        # https://github.com/gitleaks/gitleaks/blob/v8.30.1/sources/file.go#L179-L193
                        stream.write(b"Launchplane input\n")
                        write(stream)
                    status = scanner.wait()
                finally:
                    deadline.cancel()
                    if scanner.poll() is None:
                        scanner.kill()
            if status == 0:
                return []
            if status == SECRET_FOUND:
                return read_findings(report)
    except SCAN_FAILURES:
        raise SecretScanUnavailable("Could not complete the secret scan.") from None
    raise SecretScanUnavailable("The secret scanner failed.")


def transcript_matches(text: str, answered: str) -> bool:
    def write(stream: IO[bytes]) -> None:
        stream.write(f"{text}\n{answered}".encode())

    return bool(scan(write, timeout=10))


def scan_fields[Source](
    sources: Iterable[tuple[str, Source]],
    copy: Callable[[Source, LineCounter], None],
    *,
    binary: Path,
    config: Path,
    timeout: int,
) -> list[FieldFinding]:
    fields: list[str] = []
    last_lines: list[int] = []

    def write(stream: IO[bytes]) -> None:
        counted = LineCounter(stream)
        for field, source in sources:
            start = counted.lines
            copy(source, counted)
            if counted.lines > start:
                fields.append(field)
                last_lines.append(counted.lines)

    result: list[FieldFinding] = []
    for finding in scan(write, binary=binary, config=config, timeout=timeout):
        index = bisect_left(last_lines, finding.line)
        if index == len(fields):
            raise SecretScanUnavailable("A scanner finding did not identify a submitted field.")
        result.append(FieldFinding(finding.rule, fields[index]))
    return result
