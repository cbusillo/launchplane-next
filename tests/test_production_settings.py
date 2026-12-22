import json
import subprocess
import sys
from pathlib import Path

SETTINGS = Path(__file__).resolve().parents[1] / "deploy/odoo/production/settings.py"


def test_production_recovery_refuses_changed_settings(tmp_path: Path) -> None:
    settings: dict[str, object] = {
        "web_base_url": "https://control.example",
        "proxy_address": "192.0.2.1",
        "admin_login": "admin@example.invalid",
        "admin_name": "Proof",
        "authentik": {"base_url": "https://signin.example", "client_id": "app", "application_slug": "control"},
    }
    private = tmp_path / "private"
    private.mkdir()
    recorded = private / "production-sign-in.json"
    recorded.write_text(json.dumps(settings))

    def check(values: dict[str, object]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [sys.executable, SETTINGS, json.dumps(values), "--check-installed"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

    assert check(settings | {"admin_login": "ADMIN@example.invalid"}).returncode == 0
    for changed in (
        {"web_base_url": "https://another.example"},
        {"proxy_address": "192.0.2.2"},
        {"admin_login": "another@example.invalid"},
        {"admin_name": "Another"},
        {"authentik": {"base_url": "https://signin.example", "client_id": "other", "application_slug": "control"}},
    ):
        result = check(settings | changed)
        assert result.returncode != 0
        assert "cannot change settings" in result.stderr
    assert json.loads(recorded.read_text()) == settings
    recorded.unlink()
    assert check(settings).returncode != 0


def test_a_release_keeps_the_installed_control_mounts_when_another_selection_is_staged(tmp_path: Path) -> None:
    settings = {
        "web_base_url": "https://control.example",
        "proxy_address": "192.0.2.1",
        "admin_login": "admin@example.invalid",
        "admin_name": "Proof",
        "authentik": {"base_url": "https://signin.example", "client_id": "app", "application_slug": "control"},
    }
    (tmp_path / "production").mkdir()
    (tmp_path / "production/door.conf").write_text("server_name @SITE@; allow @PROXY@; listen @LISTEN@; return 200 '@REVISION@';")
    (tmp_path / "private").mkdir()
    (tmp_path / "private/control-data.yaml").write_text("services: {}")
    environment = tmp_path / ".env"

    def release(revision: str) -> dict[str, str]:
        subprocess.run(  # noqa: S603
            [sys.executable, SETTINGS, json.dumps(settings), revision, "sha256:image"], cwd=tmp_path, check=True
        )
        assert revision in (tmp_path / "private/production-door.conf").read_text()
        return dict(line.split("=", 1) for line in environment.read_text().splitlines())

    assert "LAUNCHPLANE_CONTROL_DATA_COMPOSE" not in release("first")
    assert "LAUNCHPLANE_CONTROL_DATA_COMPOSE" not in release("second")
    environment.write_text(environment.read_text() + "LAUNCHPLANE_CONTROL_DATA_COMPOSE=private/control-data.yaml\n")
    assert release("third")["LAUNCHPLANE_CONTROL_DATA_COMPOSE"] == "private/control-data.yaml"


def test_enabling_the_release_timer_keeps_the_serving_door_access_rules(tmp_path: Path) -> None:
    installed = tmp_path / "installed.conf"
    template = tmp_path / "candidate.conf"
    location = (
        "    location = /launchplane/release-status {\n"
        "        if (-f /run/closed) {\n"
        "            return 503 'Closed';\n"
        "        }\n"
        "        return 200 'Current status';\n"
        "    }"
    )
    serving = f"server {{\n    server_name serving.example;\n    deny all;\n{location}\n}}\n"
    candidate_location = location.replace("Current status", "@REVISION@")
    revision = "1" * 40
    installed.write_text(serving)
    template.write_text(f"server {{\n    server_name candidate.example;\n    allow all;\n{candidate_location}\n}}\n")

    result = subprocess.run(  # noqa: S603
        [sys.executable, SETTINGS, "--refresh-release-status", installed, template, revision],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == serving.replace(location, candidate_location.replace("@REVISION@", revision))
    assert installed.read_text() == serving
