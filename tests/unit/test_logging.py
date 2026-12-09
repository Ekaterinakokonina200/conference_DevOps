"""ЛР №8: формат журнала и маскирование секретов (без БД и HTTP)."""

import json
import logging
import secrets

from app.observability import MASK, JsonFormatter, redact, request_id_var, result_of

JWT = "eyJ" + ".".join(secrets.token_urlsafe(16) for _ in range(3))


def record(message="сообщение", level=logging.INFO, **extra):
    item = logging.makeLogRecord(
        {
            "name": "conference",
            "levelno": level,
            "levelname": logging.getLevelName(level),
        }
    )
    item.msg = message
    for key, value in extra.items():
        setattr(item, key, value)
    return item


def test_log_line_is_json_with_required_fields():
    token = request_id_var.set("req-0123456789")
    try:
        line = JsonFormatter().format(
            record(
                "GET /participants/ -> 200",
                event="http_request",
                path="/participants/",
                status=200,
                result="success",
            )
        )
    finally:
        request_id_var.reset(token)

    entry = json.loads(line)
    assert {"time", "level", "event", "path", "result", "request_id"} <= set(entry)
    assert entry["level"] == "INFO"
    assert entry["event"] == "http_request"
    assert entry["request_id"] == "req-0123456789"
    assert entry["time"].endswith("+00:00")


def test_password_in_text_is_masked():
    value = secrets.token_hex(16)
    assert redact(f"login password={value} ok") == f"login password={MASK} ok"
    assert redact(f'{{"token": "{value}"}}') == f'{{"token": "{MASK}"}}'


def test_bearer_token_and_jwt_are_masked():
    assert JWT not in redact(f"Authorization: Bearer {JWT}")
    assert JWT not in redact(f"token выдан: {JWT}")


def test_password_in_database_url_is_masked(monkeypatch):
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    value = secrets.token_hex(16)
    text = redact(f"postgresql://conference:{value}@db:5432/conference")

    assert value not in text
    assert text == f"postgresql://conference:{MASK}@db:5432/conference"


def test_configured_secret_is_masked_even_inside_database_url(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "postgres")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    value = "example_db_password_123"
    text = redact(f"postgresql://conference:{value}@db:5432/conference")

    assert "postgres" not in text
    assert value not in text
    assert text == f"{MASK}ql://conference:{MASK}@db:5432/conference"


def test_secret_fields_are_masked_by_name():
    data = redact(
        {
            "username": "anna",
            "password": secrets.token_hex(16),
            "nested": {"api_key": secrets.token_hex(16)},
        }
    )
    assert data == {"username": "anna", "password": MASK, "nested": {"api_key": MASK}}


def test_configured_secret_values_never_reach_the_log(monkeypatch):
    signing = secrets.token_hex(32)
    database = secrets.token_hex(16)
    monkeypatch.setenv("JWT_SECRET_KEY", signing)
    monkeypatch.setenv("DATABASE_URL", f"postgresql://u:{database}@h:5432/d")
    line = JsonFormatter().format(
        record(f"настройки: {signing} {database}", event="debug", note=database)
    )
    assert signing not in line
    assert database not in line


def test_error_details_are_logged_without_secrets(monkeypatch):
    value = secrets.token_hex(16)
    url = f"postgresql://u:{value}@h:5432/d"
    monkeypatch.setenv("DATABASE_URL", url)
    try:
        raise RuntimeError(f"cannot connect {url}")
    except RuntimeError as error:
        item = record("ошибка", logging.ERROR, event="unhandled_error")
        item.exc_info = (type(error), error, error.__traceback__)
    entry = json.loads(JsonFormatter().format(item))
    assert entry["error_type"] == "RuntimeError"
    assert value not in json.dumps(entry)


def test_result_by_status_code():
    assert result_of(200) == "success"
    assert result_of(404) == "client_error"
    assert result_of(503) == "server_error"
