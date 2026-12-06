"""Additive system-counter tables in the existing network SQLite database."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
import sqlite3
import zlib

from .network_diagnostics import _verify_db
from .network_system import WINDOWS, add_counts, continuous, interval_deltas, system_health, window


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _pack(value) -> bytes:
    return zlib.compress(json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode("ascii"), 1)


def _unpack(value: bytes):
    return json.loads(zlib.decompress(value))


def _exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_samples'"
    ).fetchone() is not None


def _initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS system_identity (
        id INTEGER PRIMARY KEY CHECK(id=1), key BLOB NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS system_samples (
        id INTEGER PRIMARY KEY, observed_at TEXT NOT NULL, epoch INTEGER NOT NULL,
        delta BLOB NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS system_samples_time ON system_samples(observed_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS system_samples_epoch ON system_samples(epoch,observed_at)")
    conn.execute("""CREATE TABLE IF NOT EXISTS system_baseline (
        id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL,
        payload BLOB NOT NULL, health TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS system_hourly (
        hour TEXT PRIMARY KEY, payload BLOB NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS system_alerts (
        id INTEGER PRIMARY KEY, observed_at TEXT NOT NULL, level TEXT NOT NULL,
        reason TEXT NOT NULL, source TEXT, payload BLOB NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS system_alerts_time ON system_alerts(observed_at)")
    conn.execute("""CREATE TABLE IF NOT EXISTS system_changes (
        observed_at TEXT NOT NULL, interface TEXT NOT NULL, payload BLOB NOT NULL,
        PRIMARY KEY(observed_at,interface))""")


def identity_key(path: Path) -> bytes:
    # Called only by the worker holding the existing writer lock.
    with closing(sqlite3.connect(path, timeout=3)) as conn, conn:
        _verify_db(conn, create=True)
        _initialize(conn)
        row = conn.execute("SELECT key FROM system_identity WHERE id=1").fetchone()
        if row:
            return row[0]
        key = secrets.token_bytes(32)
        conn.execute("INSERT INTO system_identity VALUES (1,?)", (key,))
        return key


def save(conn, current, *, interval, now, raw_days, hourly_days):
    """Runs inside the caller's transaction for the matching agent observation."""
    if not _exists(conn):
        _initialize(conn)
    observed = datetime.fromisoformat(current["observed_at"])
    row = conn.execute("SELECT epoch,payload,health FROM system_baseline WHERE id=1").fetchone()
    epoch, previous, prior_health = (row[0], _unpack(row[1]), json.loads(row[2])) if row else (0, {}, None)
    if (previous.get("observed_at") == current["observed_at"]
            and previous.get("uptime_ms") == current["uptime_ms"]):
        return
    seconds = continuous(previous, current, interval) if previous else None
    delta = interval_deltas(previous, current, seconds)
    if seconds is None:
        epoch += 1
        rows = [delta]
        state = system_health(rows, current)
    else:
        rows = [_unpack(item[0]) for item in conn.execute(
            """SELECT delta FROM system_samples WHERE epoch=? AND observed_at>? AND observed_at<?
               ORDER BY observed_at""", (epoch, _stamp(observed - timedelta(minutes=10)), current["observed_at"]),
        )]
        rows.append(delta)
        state = system_health(rows, current, prior_health)
    conn.execute("INSERT INTO system_samples(observed_at,epoch,delta) VALUES (?,?,?)",
                 (current["observed_at"], epoch, _pack(delta)))
    conn.execute("INSERT OR REPLACE INTO system_baseline VALUES (1,?,?,?)",
                 (epoch, _pack(current), json.dumps(state)))
    conn.executemany("INSERT OR REPLACE INTO system_changes VALUES (?,?,?)", (
        (current["observed_at"], event["interface"], _pack(event)) for event in delta["changes"]
    ))

    if delta["sources"]:
        hour = _stamp(observed.replace(minute=0, second=0, microsecond=0))
        existing = conn.execute("SELECT payload FROM system_hourly WHERE hour=?", (hour,)).fetchone()
        counts = _unpack(existing[0]) if existing else {}
        add_counts(counts, delta["sources"], seconds)
        conn.execute("INSERT OR REPLACE INTO system_hourly VALUES (?,?)", (hour, _pack(counts)))

    last_alert = conn.execute("SELECT level,reason,source FROM system_alerts ORDER BY id DESC LIMIT 1").fetchone()
    signature = tuple(state.get(k) for k in ("level", "reason", "source"))
    if (state["level"] in {"yellow", "red"} and (not last_alert or tuple(last_alert) != signature)) or (
        state["level"] == "green" and last_alert and last_alert[0] in {"yellow", "red"}
    ):
        conn.execute("INSERT INTO system_alerts(observed_at,level,reason,source,payload) VALUES (?,?,?,?,?)",
                     (current["observed_at"], *signature, _pack(state)))
    raw_cutoff = _stamp(now - timedelta(days=raw_days))
    conn.execute("DELETE FROM system_samples WHERE observed_at < ?", (raw_cutoff,))
    conn.execute("DELETE FROM system_alerts WHERE observed_at < ?", (raw_cutoff,))
    conn.execute("DELETE FROM system_changes WHERE observed_at < ?", (raw_cutoff,))
    conn.execute("DELETE FROM system_hourly WHERE hour < ?", (_stamp(now - timedelta(days=hourly_days)),))


def read_health(conn) -> dict:
    if _exists(conn):
        row = conn.execute("SELECT health FROM system_baseline WHERE id=1").fetchone()
        if row:
            return json.loads(row[0])
    return {}


def report(conn, *, now, hours):
    result = {"observed_at": None, "interfaces": [], "windows": {}, "series": [],
              "changes": [], "alerts": [], "health": {}}
    if not _exists(conn):
        return result
    row = conn.execute("SELECT epoch,payload,health FROM system_baseline WHERE id=1").fetchone()
    if row is None:
        return result
    epoch, sample, status = row[0], _unpack(row[1]), json.loads(row[2])
    result.update(observed_at=sample["observed_at"], health=status, interfaces=[
        {"id": key, "kind": item["kind"], "status": item["status"]}
        for key, item in (sample["interfaces"] or {}).items()
    ])
    since = _stamp(now - timedelta(minutes=120))
    deltas = [_unpack(r[0]) for r in conn.execute(
        "SELECT delta FROM system_samples WHERE epoch=? AND observed_at>? AND observed_at<=? ORDER BY observed_at",
        (epoch, since, _stamp(now)),
    )]
    for minutes in WINDOWS:
        result["windows"][str(minutes)] = {
            "current": window(deltas, now, minutes),
            "previous": window(deltas, now - timedelta(minutes=minutes), minutes),
        }
    since = _stamp((now - timedelta(hours=hours)).replace(minute=0, second=0, microsecond=0))
    result["changes"] = [{"observed_at": stamp, **_unpack(event)} for stamp, event in conn.execute(
        """SELECT observed_at,payload FROM system_changes WHERE observed_at>=? AND observed_at<=?
           ORDER BY observed_at DESC LIMIT 50""", (since, _stamp(now)),
    )]
    rows = conn.execute("SELECT hour,payload FROM system_hourly WHERE hour>=? AND hour<=? ORDER BY hour",
                        (since, _stamp(now)))
    if hours <= 24 * 30:
        result["series"] = [{"observed_at": r[0], "sources": _unpack(r[1])} for r in rows]
        result["series_hours"] = 1
    else:
        days = {}
        for hour, payload in rows:
            day = hour[:10] + "T00:00:00.000+00:00"
            add_counts(days.setdefault(day, {}), _unpack(payload))
        result["series"] = [{"observed_at": day, "sources": sources} for day, sources in days.items()]
        result["series_hours"] = 24
    result["alerts"] = [_unpack(r[0]) for r in conn.execute(
        "SELECT payload FROM system_alerts WHERE observed_at>=? AND observed_at<=? ORDER BY id DESC LIMIT 100",
        (since, _stamp(now)),
    )]
    return result
