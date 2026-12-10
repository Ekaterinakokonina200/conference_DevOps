#!/usr/bin/env python3
"""Метрики контейнеров, служб и журналов для node-exporter (ЛР №8).

Запускается таймером conference-collector каждые 15 секунд от root и пишет
файл в формате Prometheus в каталог textfile collector node-exporter:

  conference_container_running{project,service,container}: 1 / 0
  conference_container_healthy{…}: 1 / 0 при наличии healthcheck
  conference_container_started_at_seconds{…}: время последнего запуска
  conference_container_restart_count{…}: перезапуски Docker
  conference_container_oom_kills_total{…}: процессы, убитые по памяти
  conference_container_memory_usage_bytes / _limit_bytes{…}: память и лимит
  conference_container_cpu_seconds_total{…}: процессорное время
  conference_service_active{unit}: активность systemd-службы
  conference_log_secret_leaks{project,service,container}: число совпадений
  conference_collector_last_run_timestamp_seconds, conference_collector_errors

Секреты для поиска в журналах берутся из файлов настроек приложения (права
600); в выходной файл попадают только количества, не значения.
"""

import json
import os
import subprocess  # nosec B404 — вызываются только docker и systemctl
import sys
import time
from datetime import datetime
from pathlib import Path

OUTPUT = Path(os.environ.get("TEXTFILE_DIR", "/var/lib/node_exporter/textfile"))
PROJECTS = [p for p in os.environ.get("CONFERENCE_PROJECTS", "").split(",") if p]
UNITS = [u for u in os.environ.get("CONFERENCE_UNITS", "").split(",") if u]
SECRET_FILES = [
    f for f in os.environ.get("CONFERENCE_SECRET_FILES", "").split(",") if f
]
SECRET_KEYS = ("POSTGRES_PASSWORD", "JWT_SECRET_KEY", "GRAFANA_ADMIN_PASSWORD")
LOG_LIMIT = 50 * 1024 * 1024  # больше журнал Docker не бывает (10 МБ × 3, ЛР №7)

samples: dict[str, list[str]] = {}
errors = 0


def metric(name: str, value, labels: dict | None = None) -> None:
    text = ",".join(f'{k}="{v}"' for k, v in (labels or {}).items())
    samples.setdefault(name, []).append(
        f"{name}{{{text}}} {value}" if text else f"{name} {value}"
    )


def render() -> str:
    """Формат Prometheus: строки одной метрики подряд, перед ними тип."""
    out = []
    for name, rows in samples.items():
        kind = "counter" if name.endswith("_total") else "gauge"
        out.append(f"# TYPE {name} {kind}")
        out.extend(rows)
    return "\n".join(out) + "\n"


def run(*args: str, allow_nonzero: bool = False) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=10)  # nosec B603
    if result.returncode and not allow_nonzero:
        raise subprocess.CalledProcessError(result.returncode, args)
    return result.stdout


def epoch(stamp: str) -> float:
    # 2026-11-12T12:58:21.625391234Z -> до микросекунд
    stamp = stamp.rstrip("Z")
    if "." in stamp:
        head, fraction = stamp.split(".", 1)
        stamp = f"{head}.{fraction[:6]}"
    return datetime.fromisoformat(stamp + "+00:00").timestamp()


def cgroup_dir(pid: int) -> Path | None:
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return Path("/sys/fs/cgroup") / line[3:].lstrip("/")
    except OSError:
        return None
    return None


def read_number(path: Path) -> int | None:
    try:
        value = path.read_text().strip()
    except OSError:
        return None
    return None if value == "max" else int(value)


def read_keyed(path: Path) -> dict[str, int]:
    try:
        return {
            key: int(value)
            for key, value in (line.split() for line in path.read_text().splitlines())
        }
    except (OSError, ValueError):
        return {}


def secret_values() -> list[str]:
    global errors
    values = []
    if not SECRET_FILES:
        errors += 1
    for name in SECRET_FILES:
        try:
            text = Path(name).read_text()
        except OSError:
            errors += 1
            continue
        found = False
        for line in text.splitlines():
            key, _, value = line.partition("=")
            if key.strip() in SECRET_KEYS and len(value.strip()) >= 8:
                values.append(value.strip())
                found = True
        if not found:
            errors += 1
    return values


def leaks_in_log(path: str, secrets: list[str]) -> int:
    global errors
    if not path:
        errors += 1
        return 0
    if not secrets:
        return 0
    count = 0
    try:
        with open(path, "rb") as log:
            log.seek(max(0, os.path.getsize(path) - LOG_LIMIT))
            for raw in log:
                line = raw.decode("utf-8", "replace")
                count += any(secret in line for secret in secrets)
    except OSError:
        errors += 1
        return 0
    return count


def containers() -> None:
    global errors
    secrets = secret_values()
    for project in PROJECTS:
        ids = run(
            "docker",
            "ps",
            "-aq",
            "--filter",
            f"label=com.docker.compose.project={project}",
        ).split()
        if not ids:
            errors += 1
            continue
        try:
            items = json.loads(run("docker", "inspect", *ids) or "[]")
        except json.JSONDecodeError:
            errors += 1
            continue
        for item in items:
            config_labels = item["Config"].get("Labels") or {}
            if config_labels.get("com.docker.compose.oneoff") == "True":
                continue  # docker compose run (миграции) — разовый контейнер
            state = item["State"]
            labels = {
                "project": project,
                "service": config_labels.get("com.docker.compose.service", "?"),
                "container": item["Name"].lstrip("/"),
            }
            metric("conference_container_running", int(state["Running"]), labels)
            health = (state.get("Health") or {}).get("Status")
            if health in ("healthy", "unhealthy"):
                metric("conference_container_healthy", int(health == "healthy"), labels)
            if state.get("StartedAt", "").startswith("20"):
                metric(
                    "conference_container_started_at_seconds",
                    round(epoch(state["StartedAt"]), 3),
                    labels,
                )
            metric("conference_container_restart_count", item["RestartCount"], labels)
            metric(
                "conference_log_secret_leaks",
                leaks_in_log(item.get("LogPath", ""), secrets),
                labels,
            )
            group = cgroup_dir(state["Pid"]) if state["Running"] else None
            events = read_keyed(group / "memory.events") if group else {}
            # У остановленного контейнера cgroup уже удалён. Состояние Docker
            # сохраняет признак OOMKilled, пока контейнер не пересоздан.
            metric(
                "conference_container_oom_kills_total",
                max(events.get("oom_kill", 0), int(state.get("OOMKilled", False))),
                labels,
            )
            if group is None:
                continue
            usage = read_number(group / "memory.current")
            if usage is not None:
                metric("conference_container_memory_usage_bytes", usage, labels)
            limit = read_number(group / "memory.max")
            if limit is not None:
                metric("conference_container_memory_limit_bytes", limit, labels)
            cpu = read_keyed(group / "cpu.stat").get("usage_usec")
            if cpu is not None:
                metric("conference_container_cpu_seconds_total", cpu / 1e6, labels)


def services() -> None:
    for unit in UNITS:
        state = run("systemctl", "is-active", unit, allow_nonzero=True).strip()
        metric("conference_service_active", int(state == "active"), {"unit": unit})


def main() -> None:
    global errors
    for part in (containers, services):
        try:
            part()
        except (OSError, subprocess.SubprocessError, KeyError, ValueError) as error:
            errors += 1
            print(f"conference-collector: {part.__name__}: {error}", file=sys.stderr)
    metric("conference_collector_errors", errors)
    metric("conference_collector_last_run_timestamp_seconds", round(time.time(), 3))
    OUTPUT.mkdir(parents=True, exist_ok=True)
    target = OUTPUT / "conference.prom"
    temporary = OUTPUT / ".conference.prom.tmp"
    temporary.write_text(render())
    temporary.chmod(0o644)
    os.replace(temporary, target)  # node-exporter не увидит недописанный файл


if __name__ == "__main__":
    main()
