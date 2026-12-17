#!/usr/bin/env python3
"""Небольшая последовательная нагрузка GET-запросами для демонстрации метрик.

Пример: python3 tools/traffic.py --url http://192.168.56.11:8080/version
По умолчанию делается 20 запросов с паузой 0,2 секунды, без тела и авторизации.
"""

import argparse
import sys
import time
from collections import Counter
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

# Обоснование: принимаются только явно заданные HTTP(S)-адреса без учётных данных.
from urllib.request import (  # nosec B310
    Request,
    urlopen,
)


def target_url(value: str) -> str:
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
    return value


def generate(url: str, count: int, interval: float, timeout: float) -> Counter:
    results = Counter()
    for index in range(count):
        request = Request(
            url, method="GET", headers={"User-Agent": "conference-lr8-traffic"}
        )
        try:
            # Обоснование: адрес проверен функцией target_url.
            with urlopen(request, timeout=timeout) as response:  # nosec B310
                results[str(response.status)] += 1
        except HTTPError as exc:
            results[str(exc.code)] += 1
        except (URLError, TimeoutError, OSError):
            results["connection_error"] += 1
        if index + 1 < count:
            time.sleep(interval)
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, type=target_url)
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--interval", type=float, default=0.2)
    parser.add_argument("--timeout", type=float, default=5.0)
    args = parser.parse_args(argv)
    if not 1 <= args.count <= 200:
        parser.error("--count должен быть от 1 до 200")
    if not 0.1 <= args.interval <= 60:
        parser.error("--interval должен быть от 0.1 до 60 секунд")
    if not 0 < args.timeout <= 60:
        parser.error("--timeout должен быть от 0 до 60 секунд")
    results = generate(args.url, args.count, args.interval, args.timeout)
    print(f"Запросов: {args.count}")
    for status, value in sorted(results.items()):
        print(f"{status}: {value}")
    if any(key == "connection_error" or int(key) >= 400 for key in results):
        print("Есть ошибки запроса", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
