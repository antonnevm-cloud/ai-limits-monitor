from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
import socket
import sqlite3
import time

import pytest

from claude_usage_manager import claude_telemetry as ct
from claude_usage_manager import network_service as ns


def batch(now, rows):
    records = []
    for index, (name, attributes) in enumerate(rows):
        attributes = {"event.name": name, "event.sequence": str(index), **attributes}
        records.append({
            "timeUnixNano": str(int(now.timestamp() * 10**9) + index),
            "body": {"stringValue": "PRIVATE_REQUEST"},
            "attributes": [{"key": key, "value": {"stringValue": value}} for key, value in attributes.items()],
        })
    return json.dumps({"resourceLogs": [{
        "resource": {"attributes": [{"key": "user.email", "value": {"stringValue": "PRIVATE_EMAIL"}}]},
        "scopeLogs": [{"logRecords": records}],
    }]}).encode()


@pytest.fixture
def worker(tmp_path, monkeypatch):
    with closing(socket.socket()) as sock:
        sock.bind((ct.HOST, 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(ct, "REQUESTS_PER_SECOND", 30)
    ct.configure(tmp_path, port=port)
    receiver = ct.Receiver(tmp_path, tmp_path / ns.DB_NAME, port=port)
    with closing(sqlite3.connect(receiver.db)) as conn:
        ns._initialize_history(conn)
    assert receiver.sync() == "listening"
    try:
        yield receiver
    finally:
        receiver.stop()


def post(worker, body=b"{}", *, content_type="application/json", token=True, host=None, length=None):
    headers = {"Content-Type": content_type}
    if token:
        headers["X-AI-Limits-Key"] = worker.token
    if host:
        headers["Host"] = host
    if length:
        headers["Content-Length"] = str(length)
    with closing(HTTPConnection(ct.HOST, worker.port, timeout=3)) as connection:
        connection.request("POST", ct.ROUTE, body, headers)
        with connection.getresponse() as response:
            assert b"PRIVATE" not in response.read()
            return response.status


def test_received_dedupe_restart_private_fields_and_history(worker):
    now = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert worker.coverage("listening", now)["status"] == "new_session"
    payload = batch(now, [("user_prompt", {"prompt": "PRIVATE_PROMPT"})])
    assert post(worker, payload) == 200
    assert worker.coverage("listening", now)["status"] == "waiting_first_event"
    payload = batch(now, [
        ("api_request", {"duration_ms": "42", "request_id": "PRIVATE_REQ_ID"}),
        ("api_error", {"error": "connection timed out PRIVATE_ERROR", "attempt": "1"}),
        ("api_error", {"error": "connection timed out", "attempt": "2"}),
        ("api_error", {"status_code": "429"}),
        ("api_error", {"status_code": "401"}),
        ("api_error", {"status_code": "403"}),
        ("api_error", {"status_code": "529"}),
        ("api_retries_exhausted", {"total_attempts": "2", "total_retry_duration_ms": "800"}),
    ])
    assert post(worker, payload) == 200
    worker.stop()
    assert worker.sync() == "listening"
    assert post(worker, payload) == 200
    assert worker.coverage("listening", now)["status"] == "available"
    assert worker.coverage("listening", now + timedelta(hours=2))["status"] == "no_events"
    history = ns.history(worker.folder, now=now + timedelta(seconds=2), include_system=False)
    assert history["event_count"] == 8
    assert {row["category"] for row in history["incidents"]} == {
        "request_ok", "timeout", "http_429", "http_401", "http_403", "http_529", "retries_exhausted"}
    assert [row["duration_ms"] for row in history["incidents"] if row["category"] == "request_ok"] == [42]
    assert sorted(row["attempt"] for row in history["incidents"] if row["category"] == "timeout") == [1, 2]
    assert "PRIVATE" not in json.dumps(history)
    assert b"PRIVATE" not in worker.db.read_bytes()


def test_receiver_limits_access_and_rejects_bad_input(worker, monkeypatch):
    assert worker.server.server_address[0] == "127.0.0.1"
    assert post(worker, body=b"", token=False) == 401
    assert post(worker, body=b"", host="other.test") == 404
    assert post(worker, body=b"[") == 400
    assert post(worker, body=b'{"resourceLogs":{}}') == 400
    assert post(worker, body=b"", length=ct.MAX_BYTES + 1) == 413
    assert post(worker, body=b"", content_type="text/plain") == 415
    robot = worker.rate_window
    monkeypatch.setattr(ct.time, "monotonic", lambda: robot)
    monkeypatch.setattr(ct, "REQUESTS_PER_SECOND", 1)
    assert post(worker, body=b"") == 429
    assert worker.coverage("listening", datetime.now(timezone.utc))["last"] is None


def test_receiver_conflict_and_independent_settings(tmp_path, worker):
    profile, project = tmp_path / "profile", tmp_path / "project"
    profile.mkdir()
    config = profile / "settings.json"
    config.write_text('{"env":{"OTEL_LOGS_EXPORTER":"otlp"}}')
    with pytest.raises(ValueError, match="telemetry_conflict"):
        ct.check_settings(profile, project)
    with closing(socket.socket()) as sock:
        sock.bind((ct.HOST, 0))
        port = sock.getsockname()[1]
        sock.listen()
        other = tmp_path / "other"
        other.mkdir()
        ct.configure(other, port=port)
        assert ct.Receiver(other, other / ns.DB_NAME, port=port).sync() == "receiver_unavailable"
    assert config.read_text() == '{"env":{"OTEL_LOGS_EXPORTER":"otlp"}}'
    assert ct.read_config(worker.folder, port=worker.port)


def test_proxy_must_already_bypass_local_receiver(tmp_path, monkeypatch):
    profile, project = tmp_path / "profile", tmp_path / "project"
    profile.mkdir()
    config = profile / "settings.json"
    monkeypatch.setenv("HTTP_PROXY", "http://example.test:8080")
    monkeypatch.delenv("NO_PROXY", raising=False)
    with pytest.raises(ValueError, match="receiver_proxy_conflict"):
        ct.check_settings(profile, project)
    config.write_text('{"env":{"NO_PROXY":"example.test,127.0.0.1"}}')
    ct.check_settings(profile, project)


def test_disable_removes_only_owned_settings(tmp_path):
    existing = tmp_path / "settings.json"
    existing.write_text('{"model":"default"}')
    owned = ct.configure(tmp_path)
    assert ct.read_config(tmp_path)
    ct.disable(tmp_path)
    assert not owned.exists()
    assert existing.read_text() == '{"model":"default"}'
    owned.write_text('{"env":{},"hooks":{"unexpected":[]}}')
    ct.disable(tmp_path)
    assert owned.exists()
