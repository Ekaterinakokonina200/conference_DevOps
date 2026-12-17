#!/usr/bin/env python3
"""Снимок состояния приложения и метрик; не изменяет целевой узел.

Пример: python3 tools/system_snapshot.py --app-url http://192.168.56.11:8080 \
    --prometheus-url http://192.168.56.11:9090 --output snapshot-before.json
Не включайте запросы с секретами и не публикуйте снимок, не просмотрев метки.
"""

import argparse
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit

# Обоснование: принимаются только явно заданные HTTP(S)-адреса без учётных данных.
from urllib.request import (  # nosec B310
    Request,
    urlopen,
)

QUERIES = {
    "app_scrape_up": 'up{job="app"}',
    "database_up": "app_database_up",
    "requests_total": "sum(http_requests_total)",
    "server_errors_total": 'sum(http_requests_total{status=~"5.."})',
    "response_p95_seconds": (
        "histogram_quantile(0.95, sum by (le) "
        '(rate(http_request_duration_seconds_bucket{route!~"/metrics|/health"}[5m])))'
    ),
    "applications_by_status": "conference_applications",
    "participants": "conference_participants",
    "containers_running": "conference_container_running",
    "containers_healthy": "conference_container_healthy",
    "containers_restart_count": "conference_container_restart_count",
    "collector_errors": "conference_collector_errors",
}


def base_url(value: str) -> str:
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        raise argparse.ArgumentTypeError("Нужен HTTP(S)-адрес без логина и пароля")
    if parts.query or parts.fragment:
        raise argparse.ArgumentTypeError(
            "Адрес не должен содержать параметры запроса или фрагмент"
        )
    return value.rstrip("/")


def fetch_json(url: str, timeout: float) -> dict:
    req = Request(url, headers={"Accept": "application/json"})
    # Обоснование: адрес проверен функцией base_url.
    with urlopen(req, timeout=timeout) as response:  # nosec B310
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("ожидался JSON-объект")
    return result


def metric_value(raw: str):
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def capture(app_url: str, prometheus_url: str, timeout: float) -> dict:
    report = {
        "captured_at": datetime.now(UTC).isoformat(),
        "application": {},
        "metrics": {},
        "errors": [],
    }
    try:
        version = fetch_json(app_url + "/version", timeout)
        report["application"] = {
            key: version.get(key) for key in ("version", "revision", "instance")
        }
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        report["errors"].append(f"Не удалось получить /version: {type(exc).__name__}")
    for key, query in QUERIES.items():
        url = prometheus_url + "/api/v1/query?" + urlencode({"query": query})
        try:
            data = fetch_json(url, timeout)
            if (
                data.get("status") != "success"
                or data.get("data", {}).get("resultType") != "vector"
            ):
                raise ValueError("неожиданный ответ Prometheus")
            vectors = data["data"].get("result", [])
            report["metrics"][key] = [
                {
                    "labels": item.get("metric", {}),
                    "value": metric_value(item["value"][1]),
                }
                for item in vectors
            ]
        except (
            HTTPError,
            URLError,
            TimeoutError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
        ) as exc:
            report["metrics"][key] = None
            report["errors"].append(f"Метрика {key} недоступна: {type(exc).__name__}")
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-url", required=True, type=base_url)
    parser.add_argument("--prometheus-url", required=True, type=base_url)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument(
        "--output", type=Path, help="Сохранить JSON в указанный локальный файл"
    )
    args = parser.parse_args(argv)
    if not 0 < args.timeout <= 60:
        parser.error("--timeout должен быть от 0 до 60 секунд")
    snapshot = capture(args.app_url, args.prometheus_url, args.timeout)
    text = json.dumps(snapshot, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
        print(f"Снимок записан: {args.output}")
    else:
        print(text, end="")
    if snapshot["errors"]:
        print("Снимок неполный: проверьте errors в JSON", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
