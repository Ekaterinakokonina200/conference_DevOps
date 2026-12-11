"""Наблюдаемость приложения (ЛР №8): структурированные журналы и метрики.

Журналы — одна строка JSON на событие в стандартный вывод (их собирает
Docker): время, уровень, тип события, адрес операции, результат,
идентификатор запроса. Секреты (пароли, токены, ключи, пароль в адресе БД,
значения JWT_SECRET_KEY и пароля БД) маскируются до записи.

Метрики Prometheus (GET /metrics): запросы, ошибки, время ответа,
выполняющиеся запросы, версия, доступность базы данных и предметные
метрики — заявки по статусам и участники.
"""

import json
import logging
import os
import re
import sys
import time
import traceback
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import lru_cache

from prometheus_client import Counter, Gauge, Histogram
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import REGISTRY, Collector
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

REQUEST_ID_HEADER = "x-request-id"
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
MASK = "***"
# Служебные адреса опрашиваются часто (Prometheus, healthcheck) — в журнал
# пишутся только при LOG_LEVEL=DEBUG, в метриках учитываются всегда
QUIET_ROUTES = {"/health", "/metrics"}

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

# ---------------------------------------------------------------- секреты

SECRET_FIELD = re.compile(
    r"(password|passwd|pwd|secret|token|authorization|cookie|api_key)", re.I
)
SECRET_PATTERNS = [
    # password=…, "token": "…", secret: … (ключ и разделитель сохраняются)
    (
        re.compile(
            r"(?i)((?:password|passwd|pwd|secret|token|api_key|jwt_secret_key)"
            r"[\"']?\s*[:=]\s*[\"']?)([^\s\"',;&]+)"
        ),
        rf"\1{MASK}",
    ),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"), rf"\1{MASK}"),
    (re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+"), MASK),
    # postgresql://user:пароль@host -> postgresql://user:***@host
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^:/\s@]+):[^@\s]+@"), rf"\1:{MASK}@"),
]


def known_secret_values() -> tuple[str, ...]:
    """Значения секретов из настроек: их не должно быть ни в одной строке журнала."""
    return _secret_values(
        os.getenv("JWT_SECRET_KEY", ""), os.getenv("DATABASE_URL", "")
    )


@lru_cache(maxsize=4)
def _secret_values(jwt_secret_key: str, database_url: str) -> tuple[str, ...]:
    values = [jwt_secret_key]
    if database_url:
        try:
            values.append(make_url(database_url).password or "")
        except ArgumentError:
            # неверный адрес БД не ломает журнал: ошибку подключения покажет
            # само приложение
            values.append("")
    return tuple(sorted({v for v in values if len(v) >= 6}, key=len, reverse=True))


def redact(value):
    """Замаскировать секреты в строке, словаре или списке."""
    if isinstance(value, str):
        for secret in known_secret_values():
            value = value.replace(secret, MASK)
        for pattern, replacement in SECRET_PATTERNS:
            value = pattern.sub(replacement, value)
        return value
    if isinstance(value, dict):
        return {
            key: MASK if SECRET_FIELD.search(str(key)) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(item) for item in value]
    return value


# ---------------------------------------------------------------- журналы

STANDARD_FIELDS = set(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
    "color_message",  # копия сообщения uvicorn с цветами терминала
}


class JsonFormatter(logging.Formatter):
    """Одна строка JSON: время, уровень, тип события, данные события."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "event": getattr(
                record,
                "event",
                "server" if record.name.startswith("uvicorn") else "log",
            ),
            "logger": record.name,
            "request_id": getattr(record, "request_id", None) or request_id_var.get(),
            "message": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in STANDARD_FIELDS and key not in entry:
                entry[key] = value
        if record.exc_info:
            entry["error_type"] = record.exc_info[0].__name__
            entry["error"] = str(record.exc_info[1])
            stack = "".join(traceback.format_exception(*record.exc_info))
            entry["traceback"] = stack[-4000:]  # конец стека — место ошибки
        return json.dumps(redact(entry), ensure_ascii=False, default=str)


def configure_logging() -> None:
    """JSON-журнал в stdout для приложения и uvicorn (вызывается при старте)."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
    # Собственный журнал запросов подробнее журнала доступа uvicorn
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


log = logging.getLogger("conference")


def log_event(event: str, level: int = logging.INFO, message: str = "", **fields):
    """Записать событие предметной области или служебное событие."""
    log.log(level, message or event, extra={"event": event, **fields})


# ---------------------------------------------------------------- метрики

REQUESTS = Counter(
    "http_requests_total",
    "HTTP-запросы по адресу операции, методу и коду ответа",
    ["method", "route", "status"],
)
DURATION = Histogram(
    "http_request_duration_seconds",
    "Время ответа на HTTP-запрос",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
IN_PROGRESS = Gauge("http_requests_in_progress", "Запросы, выполняющиеся сейчас")
UNHANDLED = Counter(
    "app_unhandled_exceptions_total", "Необработанные ошибки приложения", ["type"]
)
APP_INFO = Gauge("app_info", "Работающая версия приложения", ["version", "revision"])
STATUS_CHANGES = Counter(
    "conference_application_status_changes_total",
    "Изменения статуса заявок",
    ["status"],
)


class DatabaseCollector(Collector):
    """При каждом опросе: доступна ли БД и предметные метрики из БД."""

    def __init__(self, engine) -> None:
        self.engine = engine

    def describe(self):
        # Имена метрик для реестра — без запроса к БД при старте приложения
        return [
            GaugeMetricFamily("app_database_up", ""),
            GaugeMetricFamily("conference_applications", "", labels=["status"]),
            GaugeMetricFamily("conference_participants", ""),
        ]

    def collect(self):
        up = GaugeMetricFamily(
            "app_database_up", "База данных доступна (1) или нет (0)"
        )
        applications = GaugeMetricFamily(
            "conference_applications",
            "Заявки на участие по статусам",
            labels=["status"],
        )
        participants = GaugeMetricFamily(
            "conference_participants", "Зарегистрированные участники"
        )
        try:
            with self.engine.connect() as connection:
                rows = connection.execute(
                    text("SELECT status, count(*) FROM applications GROUP BY status")
                ).all()
                total = connection.execute(
                    text("SELECT count(*) FROM participants")
                ).scalar_one()
        except SQLAlchemyError as error:
            # недоступная БД — это значение метрики (0), а не ошибка опроса
            up.add_metric([], 0)
            log_event(
                "database_unavailable",
                logging.WARNING,
                "База данных недоступна",
                error_type=type(error).__name__,
                error=str(error).splitlines()[0][:300],
            )
            yield up
            return
        up.add_metric([], 1)
        for status, count in rows:
            applications.add_metric([status], count)
        participants.add_metric([], total)
        yield up
        yield applications
        yield participants


def register_database_collector(engine) -> None:
    REGISTRY.register(DatabaseCollector(engine))


# ---------------------------------------------------------------- запросы


def route_template(scope) -> str:
    """Адрес операции — шаблон маршрута (/participants/{participant_id}),
    а не конкретный адрес: так у метрик ограниченное число значений.
    Маршрут известен после обработки запроса (FastAPI кладёт его в scope)."""
    template = getattr(scope.get("route"), "path", None)
    if template is None:
        # статические файлы (Mount /static) или адрес, которого нет
        return scope.get("root_path") or "unmatched"
    concrete = template
    for name, value in (scope.get("path_params") or {}).items():
        concrete = re.sub(
            r"\{" + re.escape(name) + r"(:[^}]*)?\}", str(value), concrete
        )
    path = scope.get("path", "")
    if path.endswith(concrete):
        # маршрут подключённого роутера хранится без префикса (/participants)
        return path[: len(path) - len(concrete)] + template
    return template


def result_of(status: int) -> str:
    if status >= 500:
        return "server_error"
    if status >= 400:
        return "client_error"
    return "success"


class ObservabilityMiddleware:
    """Идентификатор запроса, журнал запроса и метрики для каждого HTTP-запроса."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        incoming = headers.get(REQUEST_ID_HEADER.encode(), b"").decode("latin-1")
        request_id = (
            incoming if REQUEST_ID_PATTERN.match(incoming) else uuid.uuid4().hex
        )
        token = request_id_var.set(request_id)
        method = scope["method"]
        route = "unmatched"
        status_code = 500
        started = time.perf_counter()

        async def send_with_request_id(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                message.setdefault("headers", [])
                message["headers"] = [
                    *message["headers"],
                    (REQUEST_ID_HEADER.encode(), request_id.encode()),
                ]
            await send(message)

        IN_PROGRESS.inc()
        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception as error:
            status_code = 500
            route = route_template(scope)
            UNHANDLED.labels(type(error).__name__).inc()
            log.error(
                "Необработанная ошибка",
                exc_info=error,
                extra={"event": "unhandled_error", "method": method, "path": route},
            )
            raise
        finally:
            duration = time.perf_counter() - started
            route = route_template(scope)
            IN_PROGRESS.dec()
            REQUESTS.labels(method, route, str(status_code)).inc()
            DURATION.labels(method, route).observe(duration)
            fields = {}
            if route == "unmatched":
                fields["url_path"] = scope.get("path", "")[:200]
            level = logging.DEBUG if route in QUIET_ROUTES else logging.INFO
            if status_code >= 500:
                level = logging.ERROR
            elif status_code >= 400:
                level = logging.WARNING
            log.log(
                level,
                f"{method} {route} -> {status_code}",
                extra={
                    "event": "http_request",
                    "method": method,
                    "path": route,
                    "status": status_code,
                    "result": result_of(status_code),
                    "duration_ms": round(duration * 1000, 1),
                    **fields,
                },
            )
            request_id_var.reset(token)
