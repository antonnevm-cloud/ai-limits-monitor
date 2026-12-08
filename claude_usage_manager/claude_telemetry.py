"""Loopback-only receiver for the technical subset of Claude Code OTLP logs."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

from .network_incidents import classify

CLAUDE_SETTINGS = "claude-code-diagnostics.json"
STATUS_FILE = "claude-code-receiver.json"
SOURCE = "claude_code"
HOST = "127.0.0.1"
PORT = 43189
ROUTE = "/v1/logs"
MAX_BYTES = 512 * 1024
MAX_RECORDS = 512
REQUESTS_PER_SECOND = 8
HTTP_TIMEOUT = 1.0
MAX_ROWS = 100_000
HISTORY_DAYS = 30
EVENT_NAMES = frozenset({"api_request", "api_error", "api_retries_exhausted"})
ENVIRONMENT = {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "OTEL_LOGS_EXPORTER": "otlp",
    "OTEL_LOGS_EXPORT_INTERVAL": "5000",
    "OTEL_METRICS_EXPORTER": "none",
    "OTEL_TRACES_EXPORTER": "none",
    "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/json",
    "OTEL_LOG_USER_PROMPTS": "0",
    "OTEL_LOG_ASSISTANT_RESPONSES": "0",
    "OTEL_LOG_TOOL_DETAILS": "0",
    "OTEL_LOG_TOOL_CONTENT": "0",
    "OTEL_LOG_MANAGED_SETTINGS": "0",
    "OTEL_LOG_RAW_API_BODIES": "0",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "0",
    "ENABLE_ENHANCED_TELEMETRY_BETA": "0",
    "ENABLE_BETA_TRACING_DETAILED": "0",
}
_SENSITIVE_SETTING = re.compile(
    r"^(?:OTEL_|CLAUDE_CODE_.*(?:OTEL|TELEMETRY)|ENABLE_.*TRACING|ENABLE_ENHANCED_TELEMETRY|"
    r"BETA_TRACING|DISABLE_TELEMETRY|DISABLE_NONESSENTIAL_TRAFFIC)",
    re.I,
)


def _read_object(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("invalid settings")
    return value


def has_conflict(value: dict) -> bool:
    env = value.get("env", {})
    return ("otelHeadersHelper" in value or not isinstance(env, dict)
            or any(_SENSITIVE_SETTING.match(key) for key in env))


def check_settings(profile: Path, project: Path) -> None:
    if any(_SENSITIVE_SETTING.match(key) for key in os.environ):
        raise ValueError("telemetry_conflict")
    scopes = [{key.upper(): value for key, value in os.environ.items()}]
    paths = [profile / "settings.json", project / ".claude" / "settings.json",
             project / ".claude" / "settings.local.json"]
    if os.name == "nt":
        import winreg
        managed = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "ClaudeCode"
        paths += [managed / "managed-settings.json", *managed.glob("managed-settings.d/*.json")]
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Policies\ClaudeCode"):
                    raise ValueError("managed_policy")
            except FileNotFoundError:
                pass
    for path in paths:
        try:
            settings = _read_object(path)
            if has_conflict(settings):
                raise ValueError("telemetry_conflict")
            scopes.append({key.upper(): value for key, value in settings.get("env", {}).items()})
        except FileNotFoundError:
            continue
    proxy = any(scope.get(key) for scope in scopes for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"))
    bypasses = [scope["NO_PROXY"] for scope in scopes if "NO_PROXY" in scope]
    if proxy and (not bypasses or any(
        not isinstance(value, str) or not {"*", HOST, f"{HOST}:{PORT}"} & set(re.split(r"[,\s]+", value))
        for value in bypasses
    )):
        raise ValueError("receiver_proxy_conflict")


def _endpoint(port: int) -> str:
    return f"http://{HOST}:{port}{ROUTE}"


def configure(folder: Path, *, port: int = PORT) -> Path:
    """Write a separate, opt-in Claude --settings file with no existing edits."""
    path = folder / CLAUDE_SETTINGS
    if read_config(folder, port=port):
        return path
    env = {**ENVIRONMENT, "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": _endpoint(port),
           "OTEL_EXPORTER_OTLP_LOGS_HEADERS": "X-AI-Limits-Key=" + secrets.token_hex(32)}
    with path.open("x", encoding="utf-8") as file:
        json.dump({"env": env}, file, indent=2)
    return path


def disable(folder: Path) -> None:
    if read_config(folder):
        (folder / CLAUDE_SETTINGS).unlink(missing_ok=True)


def read_config(folder: Path, *, port: int = PORT) -> str | None:
    try:
        settings = _read_object(folder / CLAUDE_SETTINGS)
        if set(settings) != {"env"}:
            return None
        env = settings["env"]
        keys = {*ENVIRONMENT, "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_HEADERS"}
        if (not isinstance(env, dict) or set(env) != keys
                or any(env[key] != value for key, value in ENVIRONMENT.items())
                or env["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] != _endpoint(port)):
            return None
        token = env["OTEL_EXPORTER_OTLP_LOGS_HEADERS"]
        if isinstance(token, str) and re.fullmatch(r"X-AI-Limits-Key=[0-9a-f]{64}", token):
            return token.partition("=")[2]
    except (OSError, ValueError, KeyError):
        pass
    return None


def _items(value, key):
    if not isinstance(value, dict):
        raise ValueError("invalid OTLP object")
    items = value.get(key, [])
    if not isinstance(items, list):
        raise ValueError("invalid OTLP list")
    return items


def _integer(value, low, high):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        value = int(value)
    return value if type(value) is int and low <= value <= high else None


def _duration(value):
    if type(value) is float and math.isfinite(value) and 0 <= value <= 86_400_000:
        return round(value)
    return _integer(value, 0, 86_400_000)


def _properties(record):
    allowed = {"event.name", "event.sequence", "duration_ms", "status_code", "attempt",
               "total_attempts", "total_retry_duration_ms", "error"}
    return {entry["key"]: next((entry["value"][key] for key in ("intValue", "stringValue", "doubleValue")
                                if key in entry["value"]), None)
            for entry in _items(record, "attributes")
            if isinstance(entry, dict) and isinstance(entry.get("key"), str)
            and entry["key"] in allowed and isinstance(entry.get("value"), dict)}


def _event(record, now):
    if not isinstance(record, dict):
        return None
    attributes = _properties(record)
    name = attributes.get("event.name")
    if name is None and isinstance(record.get("eventName"), str):
        name = record["eventName"].removeprefix("claude_code.")
    if not isinstance(name, str) or name not in EVENT_NAMES:
        return None
    raw_time = _integer(record.get("timeUnixNano"), 1, 10**19)
    if raw_time is None:
        return None
    seconds, nanos = divmod(raw_time, 10**9)
    when = datetime.fromtimestamp(seconds, timezone.utc) + timedelta(microseconds=nanos // 1000)
    if not now - timedelta(days=HISTORY_DAYS) <= when <= now + timedelta(minutes=5):
        return None
    exhausted = name == "api_retries_exhausted"
    status = _integer(attributes.get("status_code"), 100, 599)
    duration = _duration(attributes.get("total_retry_duration_ms" if exhausted else "duration_ms"))
    attempt = _integer(attributes.get("total_attempts" if exhausted else "attempt"), 1, 1000)
    error = attributes.get("error")
    if exhausted:
        category = "retries_exhausted"
    elif name == "api_request":
        category = "request_ok"
    elif status in {401, 403, 429} or status and status >= 500:
        category = f"http_{status}"
    elif status:
        category = "http_error"
    else:
        category = classify(error[:1024]) if isinstance(error, str) else None
        category = category or "request_error"
    sequence = _integer(attributes.get("event.sequence"), 0, 10**15)
    identity = hashlib.sha256(f"{raw_time}:{name}:{sequence}:{category}:{attempt}:{status}".encode("ascii")).hexdigest()
    return (identity, when.isoformat(timespec="microseconds"), category, duration, status, attempt)


def parse_logs(body: bytes, now: datetime) -> list[tuple]:
    request = json.loads(body)
    if not isinstance(request, dict) or "resourceLogs" not in request:
        raise ValueError("invalid OTLP request")
    result, seen = [], 0
    for resource in _items(request, "resourceLogs"):
        for scope in _items(resource, "scopeLogs"):
            for record in _items(scope, "logRecords"):
                seen += 1
                if seen > MAX_RECORDS:
                    raise ValueError("too many OTLP records")
                if event := _event(record, now):
                    result.append(event)
    return result


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS claude_code_events (
        event_key TEXT PRIMARY KEY, observed_at TEXT NOT NULL, category TEXT NOT NULL,
        duration_ms INTEGER, http_status INTEGER, attempt INTEGER)""")
    conn.execute("CREATE INDEX IF NOT EXISTS claude_code_events_time ON claude_code_events(observed_at)")


def _store(path, events, now):
    with closing(sqlite3.connect(path, timeout=0.25)) as conn, conn:
        initialize(conn)
        conn.executemany("INSERT OR IGNORE INTO claude_code_events VALUES (?,?,?,?,?,?)", events)
        conn.execute("DELETE FROM claude_code_events WHERE observed_at < ?",
                     ((now - timedelta(days=HISTORY_DAYS)).isoformat(timespec="microseconds"),))
        overflow = conn.execute("SELECT max(count(*) - ?, 0) FROM claude_code_events", (MAX_ROWS,)).fetchone()[0]
        if overflow:
            conn.execute("""DELETE FROM claude_code_events WHERE rowid IN (
                         SELECT rowid FROM claude_code_events ORDER BY observed_at LIMIT ?)""", (overflow,))


def _latest(path):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
            return conn.execute("SELECT max(observed_at) FROM claude_code_events").fetchone()[0]
    except sqlite3.Error:
        return None


def recent(path, since, now, limit):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(
                """SELECT observed_at, category, duration_ms, http_status, attempt, 'claude' AS agent,
                   'claude_code' AS source, CASE category WHEN 'request_ok' THEN 'info' ELSE 'error' END AS severity
                   FROM claude_code_events WHERE observed_at BETWEEN ? AND ?
                   ORDER BY observed_at DESC LIMIT ?""",
                (since.isoformat(timespec="microseconds"), now.isoformat(timespec="microseconds"), limit))]
    except sqlite3.Error:
        return []


class _Server(HTTPServer):
    allow_reuse_address = False
    request_queue_size = 8

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(HTTP_TIMEOUT)
        return sock, address

    def handle_error(self, request, client_address):
        pass  # The underlying exception may contain input from the client.

    def finish_request(self, request, client_address):
        import socket

        def expire():
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        deadline = threading.Timer(2 * HTTP_TIMEOUT, expire)
        deadline.daemon = True
        deadline.start()
        try:
            super().finish_request(request, client_address)
        finally:
            deadline.cancel()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_error(self, code, *_args, **_kwargs):
        self._reply(code)

    def _reply(self, status, body=b""):
        self.send_response_only(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True

    def do_POST(self):
        receiver = self.server.receiver
        if not receiver.allow_request():
            self._reply(429)
            return
        if self.path != ROUTE or self.headers.get_all("Host") != [f"{HOST}:{self.server.server_port}"]:
            self._reply(404)
            return
        tokens = self.headers.get_all("X-AI-Limits-Key") or []
        if len(tokens) != 1 or not tokens[0].isascii() or not hmac.compare_digest(tokens[0], receiver.token):
            self._reply(401)
            return
        if (self.headers.get_content_type() != "application/json"
                or self.headers.get("Content-Encoding", "identity") != "identity"
                or "Transfer-Encoding" in self.headers):
            self._reply(415)
            return
        sizes = self.headers.get_all("Content-Length") or []
        size = _integer(sizes[0], 1, 10**19) if len(sizes) == 1 else None
        if size is None or size > MAX_BYTES:
            self._reply(413 if size is not None else 400)
            return
        try:
            data = self.rfile.read(size)
            if len(data) != size:
                self._reply(400)
                return
            now = datetime.now(timezone.utc)
            events = parse_logs(data, now)
        except (ValueError, RecursionError, OverflowError):
            self._reply(400)
            return
        if events:
            try:
                _store(receiver.db, events, now)
            except sqlite3.Error:
                self._reply(503)
                return
        receiver.received = True
        self._reply(200, b"{}")


class Receiver:
    """One bounded handler, started and stopped with the existing collector."""
    def __init__(self, folder: Path, db: Path, *, port: int = PORT):
        self.folder, self.db, self.port = folder, db, port
        self.token = None
        self.server = None
        self.thread = None
        self.received = False
        self.rate_window = 0
        self.requests = 0

    def allow_request(self):
        second = int(time.monotonic())
        if second != self.rate_window:
            self.rate_window, self.requests = second, 0
        self.requests += 1
        return self.requests <= REQUESTS_PER_SECOND

    def sync(self):
        token = read_config(self.folder, port=self.port)
        if self.server and token != self.token:
            self.stop()
        if token and not self.server:
            try:
                self.server = _Server((HOST, self.port), _Handler)
            except OSError:
                return "receiver_unavailable"
            self.server.receiver = self
            self.token = token
            self.received = False
            self.thread = threading.Thread(target=self.server.serve_forever,
                                           kwargs={"poll_interval": 0.1}, daemon=True)
            self.thread.start()
        if not token:
            return "invalid_config" if (self.folder / CLAUDE_SETTINGS).exists() else "not_configured"
        return "listening"

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
            self.server = self.thread = None

    def coverage(self, state, now):
        latest = _latest(self.db)
        last = datetime.fromisoformat(latest) if latest else None
        if state == "listening":
            if last:
                state = "available" if now - last <= timedelta(hours=1) else "no_events"
            else:
                state = "waiting_first_event" if self.received else "new_session"
        return {"source": SOURCE, "status": state, "last": latest, "reason": state,
                "checked_at": now.isoformat(timespec="seconds")}


def publish_coverage(folder, value):
    tmp = folder / (STATUS_FILE + ".tmp")
    tmp.write_text(json.dumps(value), encoding="utf-8")
    tmp.replace(folder / STATUS_FILE)


def read_coverage(folder, now, max_age):
    try:
        saved = _read_object(folder / STATUS_FILE)
        observed = datetime.fromisoformat(saved["checked_at"])
        if (folder / CLAUDE_SETTINGS).is_file() and timedelta(0) <= now - observed <= max_age:
            return saved
    except (OSError, ValueError, KeyError, TypeError):
        pass
    last = _latest(folder / "network-history.sqlite3")
    state = "not_configured"
    if (folder / CLAUDE_SETTINGS).is_file():
        state = "receiver_unavailable"
    return {"source": SOURCE, "status": state, "reason": state, "last": last}
