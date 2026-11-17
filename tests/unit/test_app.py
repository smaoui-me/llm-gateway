from fastapi.testclient import TestClient

from llm_gateway.core.settings import Settings
from llm_gateway.main import create_app


def test_liveness_and_metrics_without_external_services():
    with TestClient(create_app(Settings(_env_file=None))) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        metrics = client.get("/metrics/")
        assert metrics.status_code == 200
        assert "python_info" in metrics.text


def test_application_settings_override():
    app = create_app(Settings(app_name="Test Gateway", _env_file=None))
    assert app.title == "Test Gateway"
