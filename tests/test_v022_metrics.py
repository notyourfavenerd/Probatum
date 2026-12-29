import pytest
from fastapi.testclient import TestClient

from probatum.observability.metrics import MetricsRegistry
from probatum.api.app import create_app
from tests.fakes import Producer, Evaluator


def test_metrics_count_and_render_low_cardinality_events():
    registry = MetricsRegistry()
    registry.increment("probatum_events_total", event="retry", result="failure")
    registry.increment("http_requests_total", method="GET", status_class="2xx", route="other")
    registry.observe("http_request_duration_seconds", 0.125, method="GET", route="other")
    rendered = registry.render_prometheus()
    assert 'probatum_events_total{event="retry",result="failure"} 1' in rendered
    assert 'http_requests_total{method="GET",route="other",status_class="2xx"} 1' in rendered
    assert "http_request_duration_seconds_sum" in rendered


def test_metrics_reject_unbounded_or_sensitive_labels():
    registry = MetricsRegistry()
    with pytest.raises(ValueError):
        registry.increment("probatum_events_total", event="retry", result="failure", task_id="secret-id")
    with pytest.raises(ValueError):
        registry.increment("http_requests_total", method="GET", status_class="2xx", route="/users/123")
    with pytest.raises(ValueError):
        registry.observe("http_request_duration_seconds", -1, method="GET", route="other")


def test_internal_metrics_endpoint_requires_authentication(monkeypatch):
    monkeypatch.setenv("PROBATUM_ADMIN_USER_IDS", "local-user")
    app = create_app(model=Producer(), evaluator=Evaluator(), token="test-token-for-metrics", db=":memory:", inline_jobs=False)
    client = TestClient(app)
    response = client.get("/internal/metrics")
    assert response.status_code in (401, 403)
    authorized = client.get("/internal/metrics", headers={"Authorization": "Bearer test-token-for-metrics"})
    assert authorized.status_code == 200
    assert "http_requests_total" in authorized.text


def test_span_and_queue_duration_metrics_render():
    registry = MetricsRegistry()
    registry.observe("probatum_span_duration_seconds", 0.25, stage="model.call")
    registry.observe("probatum_queue_wait_seconds", 1.5)
    rendered = registry.render_prometheus()
    assert 'probatum_span_duration_seconds_sum{stage="model.call"} 0.250000000' in rendered
    assert "probatum_queue_wait_seconds_sum 1.500000000" in rendered


def test_authenticated_ops_endpoint_exposes_durable_queue_and_alerts(tmp_path, monkeypatch):
    monkeypatch.setenv("PROBATUM_ADMIN_USER_IDS", "local-user")
    app = create_app(model=Producer(), evaluator=Evaluator(), token="test-token-for-ops", db=str(tmp_path / "ops.db"), inline_jobs=False)
    client = TestClient(app)
    response = client.get("/internal/ops", headers={"Authorization": "Bearer test-token-for-ops"})
    assert response.status_code == 200
    payload = response.json()
    assert "queue_backlog" in payload["jobs"]
    assert "workers" in payload and "alerts" in payload
    assert "providers" in payload
