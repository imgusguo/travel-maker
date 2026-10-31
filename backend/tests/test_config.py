import os
import subprocess
import sys

import pytest

from app.config import ConfigurationError, load_settings

VALID = {
    "CURSOR_SIGNING_KEY": "c" * 64,  # Non-secret isolated test configuration.
    "DATABASE_URL": "postgresql+psycopg://travel_maker:test_password@localhost:55432/travel_maker",
    "REDIS_URL": "redis://:test_password@localhost:56379/0",
}


@pytest.mark.parametrize("field,value", [
    ("DATABASE_URL", None), ("REDIS_URL", None),
    ("DATABASE_URL", "sqlite:///test.db"),
    ("DATABASE_URL", "postgresql+psycopg://user@localhost/db"),
    ("DATABASE_URL", VALID["DATABASE_URL"] + "?password=override"),
    ("REDIS_URL", "http://user:secret@localhost/0"),
    ("REDIS_URL", "redis://localhost/0"),
    ("REDIS_URL", "redis://:secret@localhost/99"),
    ("REDIS_URL", "redis://:secret@localhost:99999/0"),
    ("REDIS_URL", VALID["REDIS_URL"] + "?socket_timeout=0"),
    ("FRONTEND_ORIGIN", "*"), ("FRONTEND_ORIGIN", "http://localhost:5173/path"),
    ("APP_ENV", "invalid"), ("DATA_MODE", "fake"),
    ("API_PORT", "0"), ("DEPENDENCY_TIMEOUT_SECONDS", "0"),
])
def test_invalid_config_is_rejected_without_values(monkeypatch, tmp_path, field, value):
    monkeypatch.setenv("TM_ENV_FILE", str(tmp_path / "absent.env"))
    for key, item in VALID.items():
        monkeypatch.setenv(key, item)
    if value is None:
        monkeypatch.delenv(field, raising=False)
    else:
        monkeypatch.setenv(field, value)
    with pytest.raises(ConfigurationError) as error:
        load_settings()
    assert field.lower() in str(error.value)
    assert "test_password" not in str(error.value)
    assert "secret@" not in str(error.value)


def test_env_file_and_environment_override(tmp_path, monkeypatch):
    path = tmp_path / "config.env"
    path.write_text("\n".join(f"{key}={value}" for key, value in VALID.items()), encoding="utf-8")
    for key in VALID:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TM_ENV_FILE", str(path))
    monkeypatch.setenv("DATA_MODE", "FIXTURE")
    settings = load_settings()
    assert settings.data_mode == "FIXTURE"
    assert "test_password" not in repr(settings)


def test_bad_configuration_entry_point_exits_safely(tmp_path):
    env = {**os.environ, **VALID, "TM_ENV_FILE": str(tmp_path / "absent.env"),
           "REDIS_URL": "redis://:do_not_print_this@localhost:99999/0"}
    process = subprocess.run([sys.executable, "-m", "app.serve"], env=env,
                             capture_output=True, text=True, timeout=10)
    assert process.returncode == 2
    assert "redis_url" in process.stderr
    assert "do_not_print_this" not in process.stderr + process.stdout
    assert "Traceback" not in process.stderr
