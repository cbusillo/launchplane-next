from pathlib import Path
from subprocess import CompletedProcess, run
from textwrap import dedent

WATCH = Path(__file__).resolve().parents[1] / "scripts/watch-launchplane"
REVISION = "a" * 40
OTHER_REVISION = "b" * 40


def run_watch(tmp_path: Path, setup: str, *command: str) -> CompletedProcess[str]:
    return run(  # noqa: S603
        [
            "/bin/bash",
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
        install_slot() {{ touch unexpected-install; return 1; }}
        """,
        "21",
        OTHER_REVISION,
    )
    assert result.returncode == 1
    assert not (tmp_path / "unexpected-install").exists()


def test_a_candidate_refused_by_the_private_door_never_replaces_the_route(tmp_path: Path) -> None:
    result = run_watch(
        tmp_path,
        f"""
        origin=fake
        serving() {{ echo '1 main {REVISION}'; }}
        check_pr() {{ return 0; }}
        git() {{
            if [[ $1 == rev-parse ]]; then echo '{OTHER_REVISION}'; fi
            return 0
        }}
        install_slot() {{ printf '%s\n' "$1" > installed-slot; }}
        check_door() {{ return 1; }}
        release_route() {{ touch unexpected-route-switch; }}
        """,
        "21",
        OTHER_REVISION,
    )
    assert result.returncode == 1
    assert int((tmp_path / "installed-slot").read_text()) != 1
    assert not (tmp_path / "unexpected-route-switch").exists()


def test_viewer_setup_failure_keeps_the_previous_slot_serving(tmp_path: Path) -> None:
    result = run_watch(
        tmp_path,
        f"""
        origin=fake
        serving() {{ echo '1 main {REVISION}'; }}
        git() {{ if [[ $1 == rev-parse ]]; then echo '{OTHER_REVISION}'; fi; }}
        install_slot() {{ printf '%s' "$1" > installed; }}
        check_door() {{ return 0; }}
        release_route() {{ touch switched; }}
        mkdir scripts
        printf '#!/bin/bash\\nprintf "%s" "$1 $2" > called\\nexit 1\\n' '%s' > scripts/configure-watch-viewer
        chmod +x scripts/configure-watch-viewer
        echo viewer@example.test > "$root/viewer"
        """,
        "main",
    )
    assert result.returncode != 0
    assert not (tmp_path / "switched").exists()
    assert (tmp_path / "called").read_text() == f"{(tmp_path / 'installed').read_text()} viewer@example.test"
