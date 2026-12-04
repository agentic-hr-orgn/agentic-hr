"""
Regression tests for P2-07: FastAPI interactive API documentation exposure.
Verifies /docs, /redoc, and /openapi.json return 404 in staging/production
and 200 in development/test, while app.openapi() continues returning the full schema.
"""

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import create_app


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_api_docs_hidden_in_staging_and_production(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    """Interactive docs and OpenAPI JSON routes must return 404 outside development/test."""
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    app_instance = create_app()

    with TestClient(app_instance) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404

    schema = app_instance.openapi()
    assert isinstance(schema, dict)
    assert "/api/v1/health" in schema.get("paths", {})


@pytest.mark.parametrize("environment", ["development", "test"])
def test_api_docs_accessible_in_development_and_test(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    """Interactive docs and OpenAPI JSON routes remain enabled in development/test."""
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    app_instance = create_app()

    with TestClient(app_instance) as client:
        assert client.get("/docs").status_code == 200
        assert client.get("/redoc").status_code == 200
        openapi_res = client.get("/openapi.json")
        assert openapi_res.status_code == 200
        assert "/api/v1/health" in openapi_res.json().get("paths", {})
