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
from .network_system import (METHOD_VERSION, WINDOWS, add_counts, continuous, interval_deltas,
                             measurements, system_health, window)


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
    conn.execute("""CREATE TABLE IF NOT EXISTS system_reference (
        bucket TEXT NOT NULL, family TEXT NOT NULL, seconds REAL NOT NULL,
        segments INTEGER NOT NULL, established_resets INTEGER NOT NULL,
        connection_attempt_failures INTEGER NOT NULL, eligible INTEGER NOT NULL,
        PRIMARY KEY(bucket,family))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS internet_hourly (
        hour TEXT PRIMARY KEY, payload BLOB NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS internet_reference (
        scope TEXT NOT NULL, interface TEXT NOT NULL, bucket TEXT NOT NULL, seconds REAL NOT NULL,
        rx_packets INTEGER NOT NULL, rx_problems INTEGER NOT NULL, tx_packets INTEGER NOT NULL,
        tx_problems INTEGER NOT NULL, eligible INTEGER NOT NULL, PRIMARY KEY(scope,interface,bucket))""")
    conn.execute("CREATE INDEX IF NOT EXISTS internet_reference_time ON internet_reference(bucket)")


def _references(conn, end):
    since = _stamp(end - timedelta(days=7))
    # Recent measurements are held out of the reference even if they look quiet.
    before = _stamp(end - timedelta(minutes=30))
    columns = ("bucket", "family", "seconds", "segments", "established_resets", "connection_attempt_failures")
    rows = conn.execute("""SELECT bucket,family,seconds,segments,established_resets,connection_attempt_failures
        FROM system_reference WHERE bucket>=? AND bucket<? AND eligible=1 AND seconds BETWEEN 240 AND 360
        AND segments>=1000
        ORDER BY bucket""", (since, before))
    result = {}
    for row in rows:
        value = dict(zip(columns, row))
        result.setdefault(value["family"], []).append(value)
    return result


def _remember_window(conn, observed, delta, state):
    if not delta["seconds"]:
        return
    bucket = _stamp(observed.replace(minute=observed.minute // 5 * 5, second=0, microsecond=0))
    eligible = int(state["level"] not in {"yellow", "red"} and state["reason"] != "system_pending" and
                   not any(row.get("elevated") for row in state["findings"]))
    conn.executemany("""INSERT INTO system_reference VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(bucket,family) DO UPDATE SET seconds=seconds+excluded.seconds,
        segments=segments+excluded.segments, established_resets=established_resets+excluded.established_resets,
        connection_attempt_failures=connection_attempt_failures+excluded.connection_attempt_failures,
        eligible=min(eligible,excluded.eligible)""", [
        (bucket, key, delta["seconds"], item["counts"]["sent_segments"], item["counts"]["established_resets"],
         item["counts"]["connection_attempt_failures"], eligible)
        for key, item in delta["sources"].items() if item["kind"] == "tcp"
    ])


def _link_references(conn, scope, end):
    signature = scope.get("signature")
    if not signature:
        return {}
    rows = conn.execute("""SELECT interface,bucket,seconds,rx_packets,rx_problems,tx_packets,tx_problems
        FROM internet_reference WHERE scope=? AND bucket>=? AND bucket<? AND eligible=1
        AND seconds BETWEEN 240 AND 360 ORDER BY bucket""",
                        (signature, _stamp(end - timedelta(days=7)), _stamp(end - timedelta(minutes=30))))
    result = {}
    for key, bucket, seconds, rx, rx_problems, tx, tx_problems in rows:
        for direction, volume, problems in (("rx", rx, rx_problems), ("tx", tx, tx_problems)):
            if volume >= 1000:
                result.setdefault((key, direction), []).append(
                    {"bucket": bucket, "seconds": seconds, "segments": volume, "problems": problems}
                )
    return result


def _remember_link_window(conn, scope, observed, delta, state):
    if not delta["seconds"] or not scope.get("signature"):
        return
    bucket = _stamp(observed.replace(minute=observed.minute // 5 * 5, second=0, microsecond=0))
    eligible = int(state["level"] not in {"yellow", "red"} and state["reason"] != "system_pending")
    values = []
    for key, item in delta["sources"].items():
        metrics = measurements(item)
        values.append((scope["signature"], key, bucket, delta["seconds"], metrics["rx_total"],
                       metrics["rx_drop"] + metrics["rx_error"], metrics["tx_packets"],
                       metrics["tx_drop"] + metrics["tx_error"], eligible))
    conn.executemany("""INSERT INTO internet_reference VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT(scope,interface,bucket) DO UPDATE SET seconds=seconds+excluded.seconds,
        rx_packets=rx_packets+excluded.rx_packets, rx_problems=rx_problems+excluded.rx_problems,
        tx_packets=tx_packets+excluded.tx_packets, tx_problems=tx_problems+excluded.tx_problems,
        eligible=min(eligible,excluded.eligible)""", values)


def _recent(conn, epoch, observed, observed_at):
    return [_unpack(item[0]) for item in conn.execute(
        """SELECT delta FROM system_samples WHERE epoch=? AND observed_at>? AND observed_at<=?
           ORDER BY observed_at""", (epoch, _stamp(observed - timedelta(minutes=10)), observed_at),
    )]


def _current_health(conn, row):
    epoch, packed, health = row
    state = json.loads(health)
    if state.get("method") == METHOD_VERSION:
        return state
    # Old alerts are retained for audit, but never cached as today's result.
    sample = _unpack(packed)
    observed = datetime.fromisoformat(sample["observed_at"])
    return system_health(_recent(conn, epoch, observed, sample["observed_at"]), sample)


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
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='internet_reference'").fetchone() is None:
        _initialize(conn)
    scope = current.get("scope")
    if scope is not None:
        included = {item["id"] for item in scope["interfaces"] if item["included"]}
        current = {**current, "tcp": {}, "interfaces": {
            key: row for key, row in (current.get("interfaces") or {}).items() if key in included
        }}
    observed = datetime.fromisoformat(current["observed_at"])
    row = conn.execute("SELECT epoch,payload,health FROM system_baseline WHERE id=1").fetchone()
    epoch, previous, prior_health = (row[0], _unpack(row[1]), _current_health(conn, row)) if row else (0, {}, None)
    if (previous.get("observed_at") == current["observed_at"]
            and previous.get("uptime_ms") == current["uptime_ms"]):
        return
    seconds = continuous(previous, current, interval) if previous else None
    previous_scope = previous.get("scope")
    previous_path = previous_scope and (previous_scope["mode"], previous_scope["signature"])
    current_path = scope and (scope["mode"], scope["signature"])
    if previous_path != current_path:
        seconds = None
    delta = interval_deltas(previous, current, seconds)
    if seconds is None:
        epoch += 1
        rows = [delta]
        state = system_health(rows, current)
    else:
        rows = _recent(conn, epoch, observed, current["observed_at"])
        rows.append(delta)
        state = system_health(rows, current, prior_health,
                              _references(conn, observed) if scope is None else None,
                              _link_references(conn, scope, observed) if scope is not None else None)
    conn.execute("INSERT INTO system_samples(observed_at,epoch,delta) VALUES (?,?,?)",
                 (current["observed_at"], epoch, _pack(delta)))
    conn.execute("INSERT OR REPLACE INTO system_baseline VALUES (1,?,?,?)",
                 (epoch, _pack(current), json.dumps(state)))
    if scope is None:
        _remember_window(conn, observed, delta, state)
    else:
        _remember_link_window(conn, scope, observed, delta, state)
    conn.executemany("INSERT OR REPLACE INTO system_changes VALUES (?,?,?)", (
        (current["observed_at"], event["interface"], _pack(event)) for event in delta["changes"]
    ))

    if delta["sources"]:
        hour = _stamp(observed.replace(minute=0, second=0, microsecond=0))
        table = "internet_hourly" if scope is not None else "system_hourly"
        existing = conn.execute(f"SELECT payload FROM {table} WHERE hour=?", (hour,)).fetchone()
        counts = _unpack(existing[0]) if existing else {}
        add_counts(counts, delta["sources"], seconds)
        conn.execute(f"INSERT OR REPLACE INTO {table} VALUES (?,?)", (hour, _pack(counts)))

    last_alert = conn.execute(
        "SELECT level,reason,source,payload FROM system_alerts ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if last_alert:
        alert_scope = _unpack(last_alert[3]).get("scope")
        alert_path = alert_scope and (alert_scope["mode"], alert_scope["signature"])
        last_alert = last_alert[:3] if alert_path == current_path == previous_path else None
    signature = tuple(state.get(k) for k in ("level", "reason", "source"))
    if state["level"] not in {"yellow", "red"} and last_alert and last_alert[0] in {"yellow", "red"} and (
        state["level"] == "green" or state.get("cleared") == last_alert[1]
    ):
        recovered = dict(state, level="green", reason="condition_cleared", source=last_alert[2],
                         cleared=last_alert[1])
        conn.execute("INSERT INTO system_alerts(observed_at,level,reason,source,payload) VALUES (?,?,?,?,?)",
                     (current["observed_at"], "green", recovered["reason"], last_alert[2], _pack(recovered)))
    elif state["level"] in {"yellow", "red"} and (not last_alert or tuple(last_alert) != signature):
        conn.execute("INSERT INTO system_alerts(observed_at,level,reason,source,payload) VALUES (?,?,?,?,?)",
                     (current["observed_at"], *signature, _pack(state)))
    raw_cutoff = _stamp(now - timedelta(days=raw_days))
    conn.execute("DELETE FROM system_samples WHERE observed_at < ?", (raw_cutoff,))
    conn.execute("DELETE FROM system_alerts WHERE observed_at < ?", (raw_cutoff,))
    conn.execute("DELETE FROM system_changes WHERE observed_at < ?", (raw_cutoff,))
    conn.execute("DELETE FROM system_hourly WHERE hour < ?", (_stamp(now - timedelta(days=hourly_days)),))
    conn.execute("DELETE FROM internet_hourly WHERE hour < ?", (_stamp(now - timedelta(days=hourly_days)),))
    conn.execute("DELETE FROM system_reference WHERE bucket < ?", (_stamp(now - timedelta(days=7)),))
    conn.execute("DELETE FROM internet_reference WHERE bucket < ?", (_stamp(now - timedelta(days=7)),))


def read_health(conn) -> dict:
    if _exists(conn):
        row = conn.execute("SELECT epoch,payload,health FROM system_baseline WHERE id=1").fetchone()
        if row:
            return _current_health(conn, row)
    return {}


def report(conn, *, now, hours, archived=False):
    result = {"observed_at": None, "interfaces": [], "windows": {}, "series": [],
              "changes": [], "alerts": [], "health": {}}
    if not _exists(conn):
        return result
    row = conn.execute("SELECT epoch,payload,health FROM system_baseline WHERE id=1").fetchone()
    if row is None:
        return result
    epoch, sample, status = row[0], _unpack(row[1]), _current_health(conn, row)
    scope = sample.get("scope")
    result.update(observed_at=sample["observed_at"], health=status, scope=scope, interfaces=[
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
    table = "internet_hourly" if scope is not None else "system_hourly"
    rows = conn.execute(f"SELECT hour,payload FROM {table} WHERE hour>=? AND hour<=? ORDER BY hour",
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
    if hours == 1:
        result["series"] = [
            {"observed_at": d["observed_at"], "sources": {
                key: {**value, "seconds": d["seconds"]} for key, value in d["sources"].items()
            }}
            for d in deltas if datetime.fromisoformat(d["observed_at"]) > now - timedelta(hours=1)
        ]
        result["series_hours"] = 0
    if archived and scope is not None:
        # Bound the optional old-area export to a week of hour buckets.
        cutoff = _stamp(now - timedelta(days=7))
        result["previous_area"] = [{"observed_at": row[0], "sources": _unpack(row[1])} for row in conn.execute(
            "SELECT hour,payload FROM system_hourly WHERE hour>=? AND hour<=? ORDER BY hour", (cutoff, _stamp(now)),
        )]
    result["alerts"] = [_unpack(r[0]) for r in conn.execute(
        "SELECT payload FROM system_alerts WHERE observed_at>=? AND observed_at<=? ORDER BY id DESC LIMIT 100",
        (since, _stamp(now)),
    )]
    return result
