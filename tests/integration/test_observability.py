"""ЛР №8: журнал запросов, идентификатор запроса, метрики, отсутствие секретов."""

import io
import json
import logging
import os
import secrets

import pytest

from app.observability import JsonFormatter

PASSWORD = secrets.token_urlsafe(20)


@pytest.fixture
def log_lines():
    """Строки журнала приложения (тот же формат JSON, что в stdout контейнера)."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("conference")
    # alembic (миграции в фикстуре) настраивает logging через fileConfig и
    # отключает уже созданные журналы; в контейнере миграции — отдельный процесс
    logger.disabled = False
    logger.addHandler(handler)
    previous = logger.level
    logger.setLevel(logging.DEBUG)
    try:
        yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)


def events(lines, name):
    return [line for line in lines if line["event"] == name]


def test_request_is_logged_with_route_status_result_and_request_id(
    client, participant, log_lines
):
    response = client.get(f"/participants/{participant['id']}")

    assert response.status_code == 200
    request_id = response.headers["x-request-id"]
    entry = events(log_lines(), "http_request")[-1]
    assert entry["path"] == "/participants/{participant_id}"
    assert entry["method"] == "GET"
    assert entry["status"] == 200
    assert entry["result"] == "success"
    assert entry["request_id"] == request_id
    assert entry["duration_ms"] >= 0


def test_incoming_request_id_is_kept(client, log_lines):
    response = client.get(
        "/participants/999999", headers={"X-Request-ID": "lab8-check-001"}
    )

    assert response.status_code == 404
    assert response.headers["x-request-id"] == "lab8-check-001"
    entry = events(log_lines(), "http_request")[-1]
    assert entry["request_id"] == "lab8-check-001"
    assert entry["level"] == "WARNING"
    assert entry["result"] == "client_error"


def test_login_does_not_put_password_or_token_into_log(client, log_lines):
    client.post("/auth/register", json={"username": "log_user", "password": PASSWORD})
    response = client.post(
        "/auth/login", data={"username": "log_user", "password": PASSWORD}
    )
    token = response.json()["access_token"]
    client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})

    text = json.dumps(log_lines(), ensure_ascii=False)
    assert PASSWORD not in text
    assert token not in text
    assert os.environ["JWT_SECRET_KEY"] not in text


def test_metrics_expose_requests_latency_state_and_domain(client, participant):
    client.get("/participants/999999")

    body = client.get("/metrics").text

    assert (
        'http_requests_total{method="GET",route="/participants/{participant_id}"'
        in body
    )
    assert 'status="404"' in body
    assert "http_request_duration_seconds_bucket" in body
    assert "app_info{" in body
    assert "app_database_up 1.0" in body
    assert "conference_participants" in body


def test_status_change_is_domain_event_and_metric(client, participant, log_lines):
    created = client.post("/applications/", json={"participant_id": participant["id"]})
    application_id = created.json()["id"]

    response = client.put(
        f"/applications/{application_id}",
        json={"status": "rejected", "rejection_reason": "Нет мест"},
    )

    assert response.status_code == 200
    changed = events(log_lines(), "application_status_changed")[-1]
    assert changed["application_id"] == application_id
    assert changed["old_status"] == "pending"
    assert changed["new_status"] == "rejected"
    body = client.get("/metrics").text
    assert 'conference_application_status_changes_total{status="rejected"}' in body


def test_unknown_address_is_counted_as_unmatched(client):
    client.get("/no-such-address")

    body = client.get("/metrics").text

    assert 'route="unmatched",status="404"' in body


def test_database_down_is_metric_and_warning(log_lines):
    from prometheus_client import CollectorRegistry, generate_latest
    from sqlalchemy import create_engine

    from app.observability import DatabaseCollector

    registry = CollectorRegistry()
    # порт 1 закрыт: соединение с «базой» сразу отклоняется
    registry.register(
        DatabaseCollector(
            create_engine(f"postgresql://u:{secrets.token_hex(16)}@127.0.0.1:1/x")
        )
    )

    body = generate_latest(registry).decode()

    assert "app_database_up 0.0" in body
    warning = events(log_lines(), "database_unavailable")[-1]
    assert warning["level"] == "WARNING"
    assert warning["error_type"] == "OperationalError"
