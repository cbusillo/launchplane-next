import subprocess
from pathlib import Path

import pytest

README = Path(__file__).parents[1] / "README.md"
LIVE = "https://launchplane-production.shinycomputers.com"
TESTING = "https://launchplane-testing.shinycomputers.com"
PREVIEW = "https://pr-7.launchplane-preview.shinycomputers.com"


def call(tmp_path: Path, shell: str, *arguments: str, test_key: bool = True) -> subprocess.CompletedProcess[str]:
    lines = README.read_text().splitlines()
    start = lines.index("seat_call() {")
    function = "\n".join(lines[start : lines.index("}", start) + 1])
    key = tmp_path / "seat.key"
    key.write_text("own\n")
    if test_key:
        key.with_name("seat.key.test").write_text("test\n")
    curl = 'curl() { for each in "$@"; do case $each in @*) cat "${each#@}";; esac; done; }'
    script = f'{curl}\n{function}\nLAUNCHPLANE_KEY_FILE=$1; shift; seat_call "$@"'
    return subprocess.run([shell, "-c", script, "call", str(key), *arguments], capture_output=True, text=True, check=False)  # noqa: S603


@pytest.mark.parametrize("shell", ["/bin/bash", "/bin/zsh"])
def test_a_seat_sends_each_key_only_where_it_belongs(tmp_path: Path, shell: str) -> None:
    if not Path(shell).exists():
        pytest.skip(f"{shell} is not on this machine.")
    for arguments, sent in (
        ([f"{LIVE}/decisions"], "own"),
        ([f"{TESTING}/decisions"], "test"),
        ([f"{PREVIEW}/people", "-d", '{"who": "https://github.com/pat"}'], "test"),
    ):
        assert call(tmp_path, shell, *arguments).stdout == f"Authorization: Bearer {sent}\n"
    for arguments in (
        [f"{LIVE}.evil.test/decisions"],
        ["https://pr-7.evil.test/.launchplane-preview.shinycomputers.com/"],
        ["http://launchplane-testing.shinycomputers.com/decisions"],
        [f"{LIVE}/decisions", f"{TESTING}/decisions"],
        ["-X", "POST", f"{LIVE}/people"],
    ):
        refused = call(tmp_path, shell, *arguments)
        assert (refused.returncode, refused.stdout) == (1, ""), arguments
        assert "address" in refused.stderr
    (tmp_path / "seat.key.test").unlink()
    missing = call(tmp_path, shell, f"{TESTING}/decisions", test_key=False)
    assert (missing.returncode, missing.stdout) == (1, "")
    assert "launchplane_seat" in missing.stderr
