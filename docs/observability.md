# Наблюдаемость (ЛР №8)

Что приложение сообщает о себе и где это смотреть. Код — `app/observability.py`,
тесты — `tests/unit/test_logging.py`, `tests/integration/test_observability.py`.

## 1. Журнал событий

Приложение пишет журнал в стандартный вывод: **одна строка — одно событие в
формате JSON**. Docker сохраняет вывод контейнера (`docker logs`), размер
журнала ограничен (10 МБ × 3 файла, ЛР №7).

```json
{"time": "2026-11-12T12:58:21.625+00:00", "level": "INFO", "event": "http_request",
 "logger": "conference", "request_id": "70038e1ea22c4569b91580ab89ac739b",
 "message": "GET /participants/{participant_id} -> 200", "method": "GET",
 "path": "/participants/{participant_id}", "status": 200, "result": "success",
 "duration_ms": 53.4}
```

| Поле | Что это |
|---|---|
| `time` | время события, UTC, с миллисекундами |
| `level` | уровень: `DEBUG`, `INFO`, `WARNING` (ответ 4xx, БД недоступна), `ERROR` (ответ 5xx, необработанная ошибка) |
| `event` | тип события (таблица ниже) |
| `path` | адрес операции — **шаблон** маршрута (`/applications/{application_id}`); для несуществующих адресов `unmatched` и `url_path` |
| `method`, `status` | метод HTTP и код ответа |
| `result` | `success` (2xx–3xx), `client_error` (4xx), `server_error` (5xx) |
| `duration_ms` | время обработки запроса |
| `request_id` | идентификатор запроса: из заголовка `X-Request-ID` клиента или новый; возвращается в ответе в заголовке `X-Request-ID` |
| `error_type`, `error`, `traceback` | для ошибок: класс, текст, конец стека |

| Тип события (`event`) | Когда |
|---|---|
| `app_started`, `app_stopped` | запуск и остановка (версия, коммит, экземпляр) |
| `http_request` | каждый HTTP-запрос (`/health` и `/metrics` — только при `LOG_LEVEL=DEBUG`) |
| `unhandled_error` | необработанная ошибка в обработчике |
| `database_unavailable` | БД не ответила при сборе метрик |
| `application_created`, `application_status_changed` | события предметной области: подача заявки, смена статуса (`old_status`, `new_status`) |
| `server` | сообщения сервера uvicorn |

Уровень журнала — переменная окружения `LOG_LEVEL` (по умолчанию `INFO`).

**Секреты в журнал не попадают.** Перед записью каждая строка проходит
маскирование: значения `JWT_SECRET_KEY` и пароля из `DATABASE_URL`, пароль в
адресе вида `postgresql://user:пароль@…`, `password=…`, `token: …`,
`Bearer …`, токены JWT заменяются на `***`; поля с именами `password`,
`token`, `secret`, `authorization`, `cookie` маскируются целиком. Тела
запросов и параметры адреса в журнал не пишутся. Проверяется тестами:
вход с паролем и запрос с токеном не оставляют в журнале ни пароля, ни
токена, ни ключа подписи.

Как найти события одного запроса (на узле):

```bash
sudo docker logs conference-production-app-1 2>&1 | grep '"request_id": "<ИД>"'
```

## 2. Метрики

Адрес `GET /metrics` (формат Prometheus). Метки — шаблон маршрута, метод и код,
поэтому число рядов ограничено.

| Метрика | Тип | Что показывает |
|---|---|---|
| `http_requests_total{method,route,status}` | counter | запросы — нагрузка и **ошибки** (`status=~"5.."`) |
| `http_request_duration_seconds{method,route}` | histogram | **время ответа** (p50, p95) |
| `http_requests_in_progress` | gauge | запросы, выполняющиеся сейчас |
| `app_unhandled_exceptions_total{type}` | counter | необработанные ошибки по классу |
| `app_info{version,revision}` | gauge | **состояние**: работающая версия и коммит |
| `app_database_up` | gauge | **состояние**: БД доступна (1) или нет (0), проверяется при каждом опросе |
| `conference_applications{status}` | gauge | **предметная метрика**: заявки на участие по статусам |
| `conference_participants` | gauge | предметная метрика: зарегистрированные участники |
| `conference_application_status_changes_total{status}` | counter | предметная метрика: подачи и смены статуса заявок |
| `process_*`, `python_*` | — | память, CPU, файловые дескрипторы процесса |
