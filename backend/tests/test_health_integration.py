"""Real PG/Redis tests; first start this project's Compose infrastructure."""
import asyncio
import json
import sys

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy.engine import make_url

from app.config import ROOT, load_settings
from app.main import create_app

LOOP_OPTIONS = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}


def validate_error(body):
    catalog = json.loads((ROOT / "contracts/p0.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator({**catalog, "$ref": "#/$defs/ApiError"},
                         format_checker=FormatChecker()).validate(body)


def test_real_health_and_cors():
    settings = load_settings()
    with TestClient(create_app(), backend_options=LOOP_OPTIONS) as client:
        assert client.get("/api/health/live").json()["status"] == "alive"
        response = client.get("/api/health/ready", headers={"Origin": settings.frontend_origin})
        assert response.status_code == 200
        assert response.json() == {"status": "ready", "dependencies": {"postgresql": "ok", "redis": "ok"}}
        assert response.headers["access-control-allow-origin"] == settings.frontend_origin
        response = client.get("/api/health/live", headers={"Origin": "https://untrusted.example"})
        assert "access-control-allow-origin" not in response.headers
        assert set(client.get("/openapi.json").json()["paths"]) == {
            "/api/health/live", "/api/health/ready", "/api/auth/register",
            "/api/auth/login", "/api/auth/logout", "/api/me", "/api/me/password",
            "/api/me/memories", "/api/me/memories/{key}", "/api/threads",
            "/api/threads/{thread_id}/messages", "/api/threads/{thread_id}/runs",
            "/api/runs/{run_id}", "/api/runs/{run_id}/cancel", "/api/proposals/{proposal_id}",
            "/api/proposals/{proposal_id}/confirm", "/api/trips", "/api/trips/{trip_id}",
            "/api/trips/{trip_id}/revisions", "/api/trips/{trip_id}/revisions/{revision}"}


@pytest.mark.parametrize("dependency", ["postgresql", "redis"])
def test_real_wrong_credentials_return_503(monkeypatch, dependency, caplog):
    settings = load_settings()
    marker = "deliberately_wrong_do_not_log"
    if dependency == "postgresql":
        url = make_url(settings.database_url.get_secret_value()).set(password=marker)
        monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    else:
        url = make_url(settings.redis_url.get_secret_value()).set(password=marker)
        monkeypatch.setenv("REDIS_URL", url.render_as_string(hide_password=False))
    with TestClient(create_app(), backend_options=LOOP_OPTIONS) as client:
        assert client.get("/api/health/live").status_code == 200
        response = client.get("/api/health/ready")
        assert response.status_code == 503
        assert response.headers["retry-after"] == "2"
        validate_error(response.json())
        status = {item["path"]: item["reason"] for item in response.json()["error"]["details"]}
        assert status[dependency] == "unavailable"
        assert status["redis" if dependency == "postgresql" else "postgresql"] == "ok"
        assert marker not in response.text + caplog.text
