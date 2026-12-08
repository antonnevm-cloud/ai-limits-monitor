"""Network collection and optional local Claude Code event reception."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import zlib

from .network_diagnostics import AGENTS, _verify_db, collect
from .network_counters import interface_snapshot, system_sample
from .network_active import ActiveWorker, pulse_state as active_pulse_state
from .network_incidents import CORRELATION_SECONDS, correlate, incident_report
from .network_internet import collect_internet
from .network_pulse import COOLDOWN_MINUTES, WINDOW_MINUTES, Pulse, evaluate, sample_status
from . import network_system_history
from . import claude_telemetry

CONFIG_NAME = "network-monitor.json"
DB_NAME = "network-history.sqlite3"
DEFAULT_INTERVAL = 30
RAW_DAYS = 30
HOURLY_DAYS = 365
INCIDENT_REFRESH_SECONDS = 300


def _read_config_file(folder: Path) -> dict:
    try:
        value = json.loads((folder / CONFIG_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = None
    return value if isinstance(value, dict) else {}


def read_config(folder: Path) -> dict:
    value = _read_config_file(folder)
    interval = value.get("interval_seconds", DEFAULT_INTERVAL)
    if type(interval) is not int or not 15 <= interval <= 300:
        interval = DEFAULT_INTERVAL
    return {"enabled": value.get("enabled") is True, "interval_seconds": interval}


def read_antigravity_log(folder: Path) -> Path | None:
    value = _read_config_file(folder).get("antigravity_cli_log")
    if isinstance(value, str) and value:
        path = Path(value)
        if path.is_absolute() and path.suffix.lower() == ".log":
            return path
    return None


def write_config(folder: Path, enabled: bool, *, interval_seconds: int | None = None,
                 antigravity_cli_log: str | None = None) -> None:
    # Only invoked explicitly from the UI. Do not rewrite unrelated settings.
    folder.mkdir(parents=True, exist_ok=True)
    value = {**_read_config_file(folder), **read_config(folder)}
    value["enabled"] = bool(enabled)
    if interval_seconds is not None:
        if type(interval_seconds) is not int or not 15 <= interval_seconds <= 300:
            raise ValueError("invalid network sampling interval")
        value["interval_seconds"] = interval_seconds
    if antigravity_cli_log is not None:
        if not antigravity_cli_log:
            value.pop("antigravity_cli_log", None)
        else:
            path = Path(antigravity_cli_log)
            if not path.is_absolute() or path.suffix.lower() != ".log" or not path.is_file():
                raise ValueError("invalid Antigravity log path")
            value["antigravity_cli_log"] = str(path)
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix=".network-monitor-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, folder / CONFIG_NAME)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _iso(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _initialize_history(conn: sqlite3.Connection) -> None:
    _verify_db(conn, create=True)
    conn.execute("CREATE INDEX IF NOT EXISTS network_samples_time ON samples(observed_at)")
    conn.execute("""CREATE TABLE IF NOT EXISTS network_hourly (
        hour TEXT NOT NULL, agent TEXT NOT NULL, family TEXT NOT NULL,
        samples INTEGER NOT NULL, known INTEGER NOT NULL, partial INTEGER NOT NULL,
        established_sum INTEGER NOT NULL, established_min INTEGER, established_max INTEGER,
        PRIMARY KEY(hour,agent,family))""")
    # Only derived evidence; exact source, UTC timestamp and fixed category, never raw log text.
    conn.execute("""CREATE TABLE IF NOT EXISTS network_incidents (
        observed_at TEXT NOT NULL, agent TEXT NOT NULL, source TEXT NOT NULL,
        severity TEXT NOT NULL, category TEXT NOT NULL, occurrences INTEGER NOT NULL,
        PRIMARY KEY(observed_at,agent,source,severity,category))""")
    claude_telemetry.initialize(conn)
    conn.commit()


def store_retained(folder: Path, sample: dict, *, now: datetime | None = None,
                   system: dict | None = None, interval: int = DEFAULT_INTERVAL) -> None:
    stamp = datetime.fromisoformat(sample["observed_at"]).astimezone(timezone.utc)
    now = now or datetime.now(timezone.utc)
    hour = stamp.replace(minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    with closing(sqlite3.connect(folder / DB_NAME, timeout=3)) as conn:
        _initialize_history(conn)
        with conn:
            conn.execute("INSERT INTO samples(observed_at,status,payload) VALUES (?,?,?)",
                         (sample["observed_at"], sample["status"], json.dumps(sample)))
            if system is not None:
                counters = {"observed_at": sample["observed_at"], **system}
                network_system_history.save(conn, counters, interval=interval, now=now,
                                            raw_days=RAW_DAYS, hourly_days=HOURLY_DAYS)
            for agent in AGENTS:
                for family in ("ipv4", "ipv6"):
                    data = sample["agents"][agent][family]
                    count = data["states"].get("established", 0) if data is not None else None
                    known = int(count is not None)
                    conn.execute("""
                        INSERT INTO network_hourly VALUES (?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(hour,agent,family) DO UPDATE SET
                        samples=samples+1, known=known+excluded.known,
                        partial=partial+excluded.partial,
                        established_sum=established_sum+excluded.established_sum,
                        established_min=CASE
                          WHEN excluded.established_min IS NULL THEN established_min
                          WHEN established_min IS NULL THEN excluded.established_min
                          ELSE min(established_min,excluded.established_min) END,
                        established_max=CASE
                          WHEN excluded.established_max IS NULL THEN established_max
                          WHEN established_max IS NULL THEN excluded.established_max
                          ELSE max(established_max,excluded.established_max) END
                        """, (hour, agent, family, 1, known, int(sample["status"] != "ok"),
                              count if count is not None else 0, count, count))
            conn.execute("DELETE FROM samples WHERE observed_at < ?", (_iso(now - timedelta(days=RAW_DAYS)),))
            conn.execute("DELETE FROM network_hourly WHERE hour < ?",
                         ((now - timedelta(days=HOURLY_DAYS)).isoformat(timespec="seconds"),))
            conn.execute("DELETE FROM network_incidents WHERE observed_at < ?",
                         (_iso(now - timedelta(days=RAW_DAYS)),))
            conn.execute("DELETE FROM claude_code_events WHERE observed_at < ?",
                         ((now - timedelta(days=RAW_DAYS)).isoformat(timespec="microseconds"),))


def retain_incidents(folder: Path, evidence: dict) -> None:
    from collections import Counter
    # Repeated overlapping scans should not increment duplicate events.
    counts = Counter((e["observed_at"], e["agent"], e["source"], e["severity"], e["category"])
                     for e in evidence["incidents"])
    with closing(sqlite3.connect(folder / DB_NAME, timeout=3)) as conn:
        _initialize_history(conn)
        with conn:
            conn.executemany("""INSERT INTO network_incidents VALUES (?,?,?,?,?,?)
                ON CONFLICT(observed_at,agent,source,severity,category) DO UPDATE SET
                occurrences=max(occurrences,excluded.occurrences)""",
                [(*key, count) for key, count in counts.items()])


@contextmanager
def _writer_lock(folder: Path):
    # OS releases this lock if the process dies. A persistent empty lock file is harmless.
    if sys.platform != "win32":
        yield False
        return
    import msvcrt
    with (folder / "network-writer.lock").open("a+b") as f:
        f.seek(0, 2)
        if f.tell() == 0:
            f.write(b"\0")
            f.flush()
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def _read_scan(folder: Path, now: datetime, config: dict) -> dict | None:
    try:
        raw = (folder / "network-incidents-status.json").read_text(encoding="utf-8")
        value = json.loads(raw)
        scan = value if isinstance(value, dict) else None
    except (OSError, ValueError):
        scan = None
    if scan is None and not config["enabled"]:
        return None
    row = claude_telemetry.read_coverage(folder, now, timedelta(seconds=config["interval_seconds"] * 3))
    if not config["enabled"]:
        row.update(status="disabled", reason="disabled_in_settings")
    scan = scan or {}
    coverage = [source for source in scan.get("coverage", []) if source.get("source") != claude_telemetry.SOURCE]
    return {**scan, "coverage": [*coverage, row]}


def _incident_rows(conn, *, alerts=False):
    query = "SELECT *, NULL AS duration_ms, NULL AS http_status, NULL AS attempt FROM network_incidents"
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='claude_code_events'").fetchone():
        query += (" UNION ALL SELECT observed_at, 'claude', 'claude_code', "
                  "CASE category WHEN 'request_ok' THEN 'info' ELSE 'error' END, "
                  "category, 1, duration_ms, http_status, attempt FROM claude_code_events")
        if alerts:
            query += " WHERE category NOT IN ('request_ok','request_error','retries_exhausted','http_error')"
    return query


def _diagnostic(conn, config, latest, scan, now, system=None, *, folder=None):
    status = sample_status(config, latest, now)
    events = []
    if config["enabled"]:
        since = _iso(now - timedelta(minutes=WINDOW_MINUTES + COOLDOWN_MINUTES))
        events = [
            {"observed_at": observed, "agent": agent, "category": category}
            for observed, agent, category in conn.execute(
                f"""SELECT observed_at,agent,category FROM ({_incident_rows(conn, alerts=True)})
                    WHERE observed_at>=? AND observed_at<=? ORDER BY observed_at DESC LIMIT 2000""",
                (since, _iso(now)),
            )
        ]
    system = network_system_history.read_health(conn) if system is None else system
    signature = (system.get("scope") or {}).get("diagnostic_signature")
    active = active_pulse_state(folder, signature, now) if folder is not None and status == "collecting" else None
    return evaluate({"status": status, "latest": latest, "incidents": events, "incident_scan": scan,
                     "system": system, "active": active,
                     "internet_only": True, **config}, now=now)


def _pulse_payload(pulse):
    payload = asdict(pulse)
    payload["coverage"] = list(payload["coverage"])
    payload["findings"] = list(payload["findings"])
    return payload


def local_interface_names(folder: Path) -> dict:
    """Names are for the local UI only, outside history and export."""
    path = folder / DB_NAME
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            row = conn.execute("SELECT key FROM system_identity WHERE id=1").fetchone()
        if not row:
            return {}
        return {opaque: alias for opaque, _, alias in (interface_snapshot(row[0]) or {}).values() if alias}
    except (OSError, sqlite3.Error, ValueError):
        return {}


def read_pulse(folder: Path, *, now: datetime | None = None) -> Pulse:
    now = now or datetime.now(timezone.utc)
    config = read_config(folder)
    if not config["enabled"]:
        return Pulse("gray", "disabled", origin="sources", collector_status="disabled", evaluated_at=now.isoformat())
    path = folder / DB_NAME
    if not path.is_file():
        return Pulse("gray", "waiting", origin="sources", evaluated_at=now.isoformat())
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            _verify_db(conn, create=False)
            row = conn.execute("SELECT payload FROM samples ORDER BY id DESC LIMIT 1").fetchone()
            latest = json.loads(row[0]) if row else None
            return _diagnostic(conn, config, latest, _read_scan(folder, now, config), now, folder=folder)
    except (OSError, sqlite3.Error, ValueError, zlib.error):
        return Pulse("gray", "read_error", origin="sources", collector_status="read_error",
                     evaluated_at=now.isoformat())


def history(folder: Path, *, hours: int = 24, incident_limit: int = 100,
            now: datetime | None = None, agent: str = "", category: str = "",
            minutes: int | None = None, system_hours: int | None = None, include_system: bool = True,
            archived_system: bool = False) -> dict:
    """Read bounded aggregated history. No scanning source logs and no writes."""
    if (not 1 <= hours <= 168 or not 1 <= incident_limit <= 200 or
            (minutes is not None and not 1 <= minutes <= hours * 60) or
            (system_hours is not None and not 1 <= system_hours <= HOURLY_DAYS * 24)):
        raise ValueError("invalid network history limits")
    config = read_config(folder)
    path = folder / DB_NAME
    result = {"schema_version": 1, **config, "status": "disabled" if not config["enabled"] else "waiting",
              "latest": None, "last_success": None, "samples": 0, "hourly": [], "incidents": [],
              "event_count": 0,
              "incident_scan": None, "system": None, "interpretation": "TCP observations, not provider availability"}
    if not path.is_file():
        result["incident_scan"] = _read_scan(folder, now or datetime.now(timezone.utc), config)
        result["diagnostic"] = _pulse_payload(read_pulse(folder, now=now))
        return result
    now = now or datetime.now(timezone.utc)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
            _verify_db(conn, create=False)
            row = conn.execute("SELECT payload FROM samples ORDER BY id DESC LIMIT 1").fetchone()
            result["latest"] = json.loads(row[0]) if row else None
            row = conn.execute(
                "SELECT observed_at FROM samples WHERE status IN ('ok','partial') ORDER BY id DESC LIMIT 1"
            ).fetchone()
            result["last_success"] = row[0] if row else None
            since = _iso(now - timedelta(hours=hours))
            result["samples"] = conn.execute("SELECT count(*) FROM samples WHERE observed_at>=?",
                                             (since,)).fetchone()[0]
            conn.row_factory = sqlite3.Row
            result["hourly"] = [dict(r) for r in conn.execute(
                "SELECT * FROM network_hourly WHERE hour>=? ORDER BY hour,agent,family",
                ((now - timedelta(hours=hours)).replace(minute=0, second=0, microsecond=0).isoformat(timespec="seconds"),))]
            event_since = _iso(now - timedelta(minutes=minutes)) if minutes is not None else since
            conditions = ["observed_at>=?", "observed_at<=?"]
            values = [event_since, _iso(now)]
            for field, value in (("agent", agent), ("category", category)):
                if value:
                    conditions.append(f"{field}=?")
                    values.append(value)
            where = " AND ".join(conditions)
            events_query = _incident_rows(conn)
            result["event_count"] = conn.execute(
                f"SELECT coalesce(sum(occurrences), 0) FROM ({events_query}) WHERE {where}", values
            ).fetchone()[0]
            result["incidents"] = [dict(r) for r in conn.execute(
                f"SELECT * FROM ({events_query}) WHERE {where} ORDER BY observed_at DESC LIMIT ?",
                (*values, incident_limit))]
            # Associate only nearby observations, not entire days of snapshots.
            for index, event in enumerate(result["incidents"]):
                when = datetime.fromisoformat(event["observed_at"])
                nearby = []
                for sql, bounds in (
                    ("SELECT payload FROM samples WHERE observed_at>=? AND observed_at<? ORDER BY observed_at DESC LIMIT 1",
                     (_iso(when-timedelta(seconds=CORRELATION_SECONDS)), _iso(when))),
                    ("SELECT payload FROM samples WHERE observed_at>=? AND observed_at<=? ORDER BY observed_at LIMIT 1",
                     (_iso(when), _iso(when+timedelta(seconds=CORRELATION_SECONDS)))),
                ):
                    observation = conn.execute(sql, bounds).fetchone()
                    if observation is not None:
                        nearby.append(json.loads(observation[0]))
                result["incidents"][index] = correlate([event], nearby)[0]
            result["incident_scan"] = _read_scan(folder, now, config)
            if include_system:
                result["system"] = network_system_history.report(
                    conn, now=now, hours=system_hours or hours, archived=archived_system,
                )
                result["diagnostic"] = _pulse_payload(_diagnostic(
                    conn, config, result["latest"], result["incident_scan"], now, result["system"]["health"],
                    folder=folder,
                ))
    except (OSError, sqlite3.Error, ValueError, zlib.error):
        result["status"] = "read_error"
        return result
    result["status"] = sample_status(config, result["latest"], now)
    return result


class NetworkCollector:
    """Optional worker, managed by BackendService; only one writer per data folder."""
    def __init__(self, folder: Path, *, sample_fn=None, incident_fn=incident_report, system_fn=None):
        self.folder = folder
        self._sample_fn = sample_fn
        self._incident_fn = incident_fn
        self._system_fn = system_fn
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._last_error = None
        self._closed = False

    def start(self) -> None:
        if sys.platform != "win32" or not read_config(self.folder)["enabled"]:
            return
        with self._lock:
            if self._closed or (self._thread is not None and self._thread.is_alive()):
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="ai-limits-network", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._closed = True
            self._stop.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)

    def _run(self) -> None:
        try:
            with _writer_lock(self.folder) as acquired:
                if not acquired:
                    return
                active = ActiveWorker(self.folder)
                receiver = claude_telemetry.Receiver(self.folder, self.folder / DB_NAME)
                active.start()
                try:
                    self._collect(active, receiver)
                finally:
                    receiver.stop()
                    active.finish()
        except OSError as exc:
            self._last_error = type(exc).__name__

    def _collect(self, active, receiver) -> None:
        next_incidents = 0.0
        key = None
        while not self._stop.is_set():
            config = read_config(self.folder)
            if not config["enabled"]:
                return
            try:
                if key is None:
                    key = network_system_history.identity_key(self.folder / DB_NAME)
                if self._sample_fn is None and self._system_fn is None:
                    sample, system = collect_internet(key)
                else:
                    sample = (self._sample_fn or collect)()
                    system = (self._system_fn or system_sample)(key)
                active.set_route((system.get("scope") or {}).get("diagnostic_signature"))
                store_retained(self.folder, sample, system=system, interval=config["interval_seconds"])
                receiver_state = receiver.sync()
                try:
                    claude_telemetry.publish_coverage(
                        self.folder, receiver.coverage(receiver_state, datetime.now(timezone.utc)))
                except OSError:
                    pass  # Status publication must not interrupt the network sample or log scan.
                if time.monotonic() >= next_incidents:
                    next_incidents = time.monotonic() + INCIDENT_REFRESH_SECONDS
                    # Scan only the latest hour; overlap covers restarts and pauses.
                    extra_log = read_antigravity_log(self.folder)
                    options = {"antigravity_log": extra_log} if extra_log else {}
                    evidence = self._incident_fn(hours=1, db=self.folder / DB_NAME, limit=200, **options)
                    retain_incidents(self.folder, evidence)
                    status = {key: evidence[key] for key in
                              ("since", "until", "coverage", "matched_events", "details_truncated")}
                    # The same lock ensures only this process writes the fixed temp file.
                    tmp = self.folder / "network-incidents-status.tmp"
                    tmp.write_text(json.dumps(status), encoding="utf-8")
                    os.replace(tmp, self.folder / "network-incidents-status.json")
                self._last_error = None
            except Exception as exc:
                # Keep safe type only; never dump exception bodies from source logs.
                self._last_error = type(exc).__name__
                active.set_route(None)
            self._stop.wait(config["interval_seconds"])
