"""Проверки инструментов наблюдаемости без работающих Prometheus и Docker."""

import argparse
import importlib.util
import io
import json
import secrets
import subprocess
from collections import Counter
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from tools import system_snapshot, traffic

COLLECTOR = (
    Path(__file__).resolve().parents[2]
    / "infra/roles/monitoring/files/conference_collector.py"
)


class Response(io.BytesIO):
    def __init__(self, value, status=200):
        super().__init__(json.dumps(value).encode())
        self.status = status


def test_snapshot_selects_fields_and_handles_missing_percentile():
    def fake(req, timeout):
        if req.full_url.endswith("/version"):
            return Response({"version": "0.8.0", "revision": "abc", "extra": "omit"})
        query = parse_qs(urlsplit(req.full_url).query)["query"][0]
        value = "NaN" if query.startswith("histogram_quantile") else "3"
        return Response(
            {
                "status": "success",
                "data": {
                    "resultType": "vector",
                    "result": [{"metric": {"job": "app"}, "value": [1, value]}],
                },
            }
        )

    with patch.object(system_snapshot, "urlopen", side_effect=fake):
        result = system_snapshot.capture("http://host:8080", "http://host:9090", 2)
    assert result["application"]["version"] == "0.8.0"
    assert "extra" not in result["application"]
    assert result["metrics"]["response_p95_seconds"][0]["value"] is None
    assert result["metrics"]["requests_total"][0]["value"] == 3
    assert result["errors"] == []


def test_snapshot_reports_unavailable_services():
    with patch.object(system_snapshot, "urlopen", side_effect=URLError("offline")):
        result = system_snapshot.capture("http://host:8080", "http://host:9090", 2)
    assert result["errors"]
    assert result["metrics"]["database_up"] is None


def test_snapshot_rejects_credentials_and_query_in_urls():
    for invalid in ("file:///tmp/x", "http://user@host/x", "http://host/?x=value"):
        with pytest.raises(argparse.ArgumentTypeError):
            system_snapshot.base_url(invalid)


def test_traffic_counts_statuses_and_connection_failures():
    with (
        patch.object(
            traffic, "urlopen", side_effect=[Response({}, 200), URLError("offline")]
        ),
        patch.object(traffic.time, "sleep"),
    ):
        result = traffic.generate("http://host/version", 2, 0.1, 1)
    assert result == Counter({"200": 1, "connection_error": 1})


def test_traffic_rejects_excessive_count_before_request():
    with patch.object(traffic, "urlopen") as request, pytest.raises(SystemExit):
        traffic.main(["--url", "http://host/version", "--count", "201"])
    request.assert_not_called()


@pytest.fixture
def collector():
    spec = importlib.util.spec_from_file_location("conference_collector", COLLECTOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_collector_reports_unreadable_secret_file(collector):
    with patch.object(collector, "SECRET_FILES", ["/no/such/file"]):
        assert collector.secret_values() == []
    assert collector.errors == 1


def test_collector_reports_unreadable_log(collector):
    value = secrets.token_hex(16)
    assert collector.leaks_in_log("/no/such/log", [value]) == 0
    assert collector.errors == 1


def test_collector_does_not_ignore_docker_error(collector):
    result = subprocess.CompletedProcess(["docker"], 1, "", "")
    with (
        patch.object(collector.subprocess, "run", return_value=result),
        pytest.raises(subprocess.CalledProcessError),
    ):
        collector.run("docker", "ps")


def test_collector_records_inactive_service(collector):
    result = subprocess.CompletedProcess(["systemctl"], 3, "inactive\n", "")
    with (
        patch.object(collector, "UNITS", ["demo.service"]),
        patch.object(collector.subprocess, "run", return_value=result),
    ):
        collector.services()
    assert 'conference_service_active{unit="demo.service"} 0' in collector.render()


def test_collector_preserves_oom_state_after_container_stops(collector):
    info = [
        {
            "Config": {"Labels": {"com.docker.compose.service": "app"}},
            "State": {"Running": False, "OOMKilled": True},
            "Name": "/conference-app",
            "RestartCount": 0,
            "LogPath": "/tmp/not-read",
        }
    ]
    with (
        patch.object(collector, "PROJECTS", ["conference"]),
        patch.object(collector, "secret_values", return_value=[]),
        patch.object(collector, "leaks_in_log", return_value=0),
        patch.object(collector, "run", side_effect=["container-id", json.dumps(info)]),
    ):
        collector.containers()
    assert (
        'conference_container_oom_kills_total{project="conference",'
        in collector.render()
    )
    assert 'container="conference-app"} 1' in collector.render()
