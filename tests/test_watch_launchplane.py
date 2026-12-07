from pathlib import Path
from subprocess import CompletedProcess, run
from textwrap import dedent

WATCH = Path(__file__).resolve().parents[1] / "scripts/watch-launchplane"
REVISION = "a" * 40
OTHER_REVISION = "b" * 40


def run_watch(tmp_path: Path, setup: str, *command: str) -> CompletedProcess[str]:
    return run(
        [
            "bash",
            "-eu",
            "-o",
            "pipefail",
            "-c",
            dedent("""
                source "$1"
                root=$2
                route=$root/route.conf
                touch "$route"
                eval "$3"
                shift 3
                run_watch "$@"
                """),
            "watch-test",
            str(WATCH),
            str(tmp_path),
            dedent(setup),
            *command,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_second_pr_cannot_replace_the_pinned_watch(tmp_path: Path) -> None:
    result = run_watch(
        tmp_path,
        f"""
        serving() {{ echo '1 21 {REVISION}'; }}
        check_pr() {{ touch unexpected-github-request; }}
        """,
        "22",
        OTHER_REVISION,
    )
    assert result.returncode == 1
    assert "PR 21 is pinned" in result.stderr
    assert not (tmp_path / "unexpected-github-request").exists()


def test_repeating_the_exact_watch_keeps_the_running_slot(tmp_path: Path) -> None:
    result = run_watch(
        tmp_path,
        f"""
        serving() {{ echo '2 21 {REVISION}'; }}
        check_pr() {{ touch unexpected-github-request; }}
        """,
        "21",
        REVISION,
    )
    assert result.returncode == 0
    assert f"already pinned at {REVISION}" in result.stdout
    assert not (tmp_path / "unexpected-github-request").exists()


def test_a_pr_that_moves_during_fetch_never_touches_a_slot(tmp_path: Path) -> None:
    result = run_watch(
        tmp_path,
        f"""
        origin=fake
        serving() {{ echo '1 main {REVISION}'; }}
        check_pr() {{ return 0; }}
        git() {{
            if [[ $1 == rev-parse ]]; then echo '{REVISION}'; fi
            return 0
        }}
        """,
        "21",
        OTHER_REVISION,
    )
    assert result.returncode == 1
    assert "moved before it could be fetched" in result.stderr
    assert not (tmp_path / "2").exists()
