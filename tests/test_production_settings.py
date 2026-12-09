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
