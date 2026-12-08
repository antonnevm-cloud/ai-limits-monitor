"""Read-only network error evidence from selected technical logs.

No conversation/session logs, auth stores, raw log lines, request bodies, addresses,
or user text are returned or persisted. Classification is conservative and incomplete.
A temporal association with a TCP snapshot does not establish causation.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import heapq
import json
import os
from pathlib import Path
import re
import sqlite3

from .network_diagnostics import _verify_db, process_names
from .provider_settings import antigravity_cli_profile, load_connections, provider_profile

MAX_TAIL = 1024 * 1024
MAX_RECORDS = 10000
STALE_SECONDS = 86400
CORRELATION_SECONDS = 60

# Only recognized diagnostic signals; no broad match of "error" or arbitrary digits.
SIGNALS = (
    ("dns", ("enotfound", "eai_again", "err_name_not_resolved", "no such host")),
    ("timeout", ("etimedout", "err_timed_out", "und_err_connect_timeout",
                 "connection timed out", "connect timeout", "deadline exceeded",
                 "connection timeout", "timed out connecting", "request timed out")),
    ("connection_reset", ("econnreset", "err_connection_reset", "connection reset by peer", "connection reset")),
    ("connection_refused", ("econnrefused", "err_connection_refused", "connection refused")),
    ("tls", ("cert_has_expired", "err_cert_authority_invalid", "certificate verify failed",
             "tls handshake failed", "ssl certificate problem")),
    ("disconnected", ("stream disconnected", "websocket disconnected", "websocket connection closed",
                      "connection closed unexpectedly", "connection dropped", "broken pipe")),
    ("reconnect", ("reconnecting", "reconnect attempt")),
    ("http_401", ("http 401", "http/1.1 401", "http/2 401", "status code: 401",
                  "status code 401", "status: 401", "status=401", "401 unauthorized")),
    ("http_403", ("http 403", "http/1.1 403", "http/2 403", "status code: 403", "status code 403", "status: 403", "status=403", "403 forbidden")),
    ("http_429", ("http 429", "http/1.1 429", "http/2 429", "status code: 429", "status code 429", "status: 429", "status=429", "429 too many requests")),
    ("http_500", ("http 500", "http/1.1 500", "http/2 500", "status code: 500", "status code 500", "status: 500", "status=500", "500 internal server error")),
    ("http_502", ("http 502", "http/1.1 502", "http/2 502", "status code: 502", "status code 502", "status: 502", "status=502", "502 bad gateway")),
    ("http_503", ("http 503", "http/1.1 503", "http/2 503", "status code: 503", "status code 503", "status: 503", "status=503", "503 service unavailable")),
    ("http_504", ("http 504", "http/1.1 504", "http/2 504", "status code: 504", "status code 504", "status: 504", "status=504", "504 gateway timeout")),
)
# Restrict Codex to known transport/retry targets; never select feedback_log_body itself.
CODEX_TARGETS = (
    "codex_app_server_transport::transport::remote_control::websocket",
    "codex_app_server::transport",
    "codex_core::responses_retry",
    "codex_models_manager::manager",
)
STAMP = r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:\d\d)?"
HEADER = re.compile(
    rf"^(?:\[(?P<bracket>{STAMP})\]|(?P<plain>{STAMP}))\s+"
    r"(?:\[(?P<level1>error|warn|warning|fatal|info|debug|trace)\]|"
    r"(?P<level2>error|warn|warning|fatal|info|debug|trace))(?=\s|:|$)",
    re.I,
)
ERROR_LEVELS = {"error", "warn", "warning", "fatal"}
CLASSIFICATION_ORDER = sorted(SIGNALS, key=lambda signal: not signal[0].startswith("http_"))
GO_HEADER = re.compile(rb"^([IWEF])(\d{2})(\d{2}) (\d\d:\d\d:\d\d\.\d+)\s+\d+\s+([a-zA-Z0-9_]+\.go):\d+\]")
CLI_TRANSPORT_FILES = {b"transport.go", b"http_transport.go", b"client_transport.go",
                       b"roundtripper.go", b"http_client.go", b"retry_http.go"}
CLI_SERVICE_FILES = {b"aicode_fallback.go"}
CLI_COMPONENTS = CLI_TRANSPORT_FILES | CLI_SERVICE_FILES
CLI_LOG_LIMIT = 256


def _stamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace(",", ".").replace("Z", "+00:00"))
    # Native local log timestamps have no offset. Interpret in Windows local time.
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def classify(message: str) -> str | None:
    text = message.lower()
    for category, needles in CLASSIFICATION_ORDER:
        if any(needle in text for needle in needles):
            return category
    return None


def _event(agent: str, source: str, when: datetime, level: str, category: str) -> dict:
    return {"agent": agent, "source": source, "observed_at": _iso(when),
            "severity": level.lower(), "category": category}


def _coverage(source: str, status: str, **extra) -> dict:
    return {"source": source, "status": status, **extra}


def _source_status(last: datetime | None, now: datetime, limited: bool) -> str:
    if last is None:
        return "unsupported_format"
    if (now - last).total_seconds() > STALE_SECONDS:
        return "stale"
    if last > now + timedelta(minutes=5):
        return "clock_mismatch"
    return "partial" if limited else "available"


def text_source(path: Path, agent: str, source: str, since: datetime, now: datetime,
                max_tail: int = MAX_TAIL) -> tuple[dict, list[dict]]:
    try:
        with path.open("rb") as f:
            size = f.seek(0, 2)
            offset = max(0, size - max_tail)
            f.seek(offset)
            raw = f.read(max_tail)
    except FileNotFoundError:
        return _coverage(source, "unavailable"), []
    except OSError:
        return _coverage(source, "read_error"), []
    if offset:
        _, sep, raw = raw.partition(b"\n")
        if not sep:
            return _coverage(source, "partial", records=0), []
    if raw and not raw.endswith(b"\n"):
        raw = raw.rpartition(b"\n")[0]  # don't parse a live incomplete line
    events, first, last, records = [], None, None, 0
    for line in raw.decode("utf-8", errors="replace").splitlines():
        m = HEADER.match(line)
        if not m:
            continue
        try:
            stamp = _stamp(m["bracket"] or m["plain"])
        except (ValueError, OverflowError, OSError):
            continue
        records += 1
        first = stamp if first is None else min(first, stamp)
        last = stamp if last is None else max(last, stamp)
        level = (m["level1"] or m["level2"]).lower()
        if not since <= stamp <= now or level not in ERROR_LEVELS:
            continue
        category = classify(line[m.end():])
        if category:
            events.append(_event(agent, source, stamp, level, category))
    limited = bool(first is not None and first > since) or bool(offset and first is None)
    return _coverage(source, _source_status(last, now, limited),
                     records=records, first=_iso(first) if first else None,
                     last=_iso(last) if last else None, tail_limited=bool(offset),
                     window_truncated=limited, matched=len(events)), events


def _read_only(path: Path) -> sqlite3.Connection:
    # SQLite URI mode=ro. No migrations, checkpointing, or writes to source DB.
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)


def codex_source(path: Path, since: datetime, now: datetime) -> tuple[dict, list[dict]]:
    source = "codex_technical"
    if not path.is_file():
        return _coverage(source, "unavailable"), []
    try:
        with closing(_read_only(path)) as conn:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(logs)")}
            if not {"ts", "level", "target", "feedback_log_body"} <= columns:
                return _coverage(source, "unsupported_schema"), []
            first_ts, last_ts = conn.execute("SELECT min(ts),max(ts) FROM logs").fetchone()
            first = datetime.fromtimestamp(first_ts, timezone.utc) if first_ts is not None else None
            last = datetime.fromtimestamp(last_ts, timezone.utc) if last_ts is not None else None
            clauses, args = [], []
            for category, needles in CLASSIFICATION_ORDER:
                clauses.append("WHEN " + " OR ".join(
                    "instr(lower(feedback_log_body), ?) > 0" for _ in needles) + " THEN ?")
                args.extend(needles)
                args.append(category)
            cases = "CASE " + " ".join(clauses) + " ELSE NULL END"
            marks = ",".join("?" for _ in CODEX_TARGETS)
            # Bound scan and result count. SQL returns only fixed categories and metadata.
            sql = (f"SELECT ts,level,{cases} AS category FROM "
                   f"(SELECT ts,level,feedback_log_body FROM logs WHERE ts>=? AND ts<=? "
                   f"AND level IN ('WARN','ERROR') AND target IN ({marks}) "
                   "ORDER BY ts DESC LIMIT ?) ORDER BY ts DESC")
            rows = conn.execute(sql, (*args, int(since.timestamp()), int(now.timestamp()),
                                     *CODEX_TARGETS, MAX_RECORDS + 1)).fetchall()
            limited = len(rows) > MAX_RECORDS or bool(first and first > since)
            events = [_event("codex", source, datetime.fromtimestamp(ts, timezone.utc),
                             level, category) for ts, level, category in rows[:MAX_RECORDS]
                      if category is not None and since <= datetime.fromtimestamp(ts, timezone.utc) <= now]
            return _coverage(source, _source_status(last, now, limited),
                             records=min(len(rows), MAX_RECORDS), first=_iso(first) if first else None,
                             last=_iso(last) if last else None, window_truncated=limited,
                             matched=len(events)), events
    except (OSError, sqlite3.Error, ValueError, OverflowError, TypeError):
        return _coverage(source, "read_error"), []


def grok_source(path: Path, since: datetime, now: datetime) -> tuple[dict, list[dict]]:
    """Read bounded structured technical records only; ignore ctx and all payloads."""
    source = "grok_technical"
    try:
        with path.open("rb") as f:
            size = f.seek(0, 2)
            offset = max(0, size - MAX_TAIL)
            f.seek(offset)
            raw = f.read(MAX_TAIL)
    except FileNotFoundError:
        return _coverage(source, "unavailable"), []
    except OSError:
        return _coverage(source, "read_error"), []
    if offset:
        _, sep, raw = raw.partition(b"\n")
        if not sep:
            return _coverage(source, "partial", records=0), []
    if raw and not raw.endswith(b"\n"):
        raw = raw.rpartition(b"\n")[0]
    events, first, last, records = [], None, None, 0
    for line in raw.splitlines():
        try:
            record = json.loads(line)
            if not isinstance(record, dict):
                continue
            ts, level, src = record.get("ts"), record.get("lvl"), record.get("src")
            if not isinstance(ts, str) or not isinstance(level, str) or src not in ("shell", "grok-pager"):
                continue
            stamp = _stamp(ts)
        except (ValueError, UnicodeError, OverflowError, OSError, RecursionError):
            continue
        records += 1
        first = stamp if first is None else min(first, stamp)
        last = stamp if last is None else max(last, stamp)
        if not since <= stamp <= now or level.lower() not in ERROR_LEVELS:
            continue
        message = record.get("msg")
        if isinstance(message, str) and (category := classify(message)):
            events.append(_event("grok", source, stamp, level, category))
    limited = bool(first is not None and first > since) or bool(offset and first is None)
    return _coverage(source, _source_status(last, now, limited),
                     records=records, first=_iso(first) if first else None,
                     last=_iso(last) if last else None, tail_limited=bool(offset),
                     window_truncated=limited, matched=len(events)), events


def snapshots(path: Path | None, since: datetime, now: datetime) -> list[dict]:
    if path is None:
        return []
    with closing(_read_only(path)) as conn:
        _verify_db(conn, create=False)
        rows = conn.execute(
            "SELECT payload FROM samples WHERE observed_at>=? AND observed_at<=? "
            "ORDER BY observed_at LIMIT 10001",
            (_iso(since - timedelta(seconds=CORRELATION_SECONDS)),
             _iso(now + timedelta(seconds=CORRELATION_SECONDS))),
        ).fetchall()
    if len(rows) > 10000:
        raise ValueError("too many network samples for incident report; reduce time window")
    return [json.loads(payload) for payload, in rows]


def correlate(events: list[dict], samples: list[dict]) -> list[dict]:
    ordered = sorted(((_stamp(s["observed_at"]), s) for s in samples), key=lambda x: x[0])
    times = [t for t, _ in ordered]
    result = []
    for event in events:
        when = _stamp(event["observed_at"])
        i = bisect_left(times, when)
        observations = {}
        for label, index in (("before", i - 1), ("after", i)):
            if not 0 <= index < len(ordered):
                continue
            stamp, sample = ordered[index]
            delta = (stamp - when).total_seconds()
            if abs(delta) > CORRELATION_SECONDS:
                continue
            agent = sample.get("agents", {}).get(event["agent"], {})
            observations[label] = {
                "observed_at": _iso(stamp), "delta_seconds": round(delta, 3),
                "sample_status": sample.get("status"),
                "processes": agent.get("processes"),
                "ipv4_established": _established(agent.get("ipv4")),
                "ipv6_established": _established(agent.get("ipv6")),
            }
        result.append({**event, "association": "temporal_only" if observations else "no_nearby_sample",
                       "network_observations": observations})
    return result


def _established(family: dict | None) -> int | None:
    return None if family is None else family["states"].get("established", 0)


def _augment_coverage(row, running=None):
    row = dict(row)
    if row["status"] in {"stale", "unavailable"} and running is False:
        row.update(status="client_stopped" if row["status"] == "unavailable" else "inactive",
                   reason="no_running_client")
    elif row["status"] == "available" and not row.get("matched"):
        row.update(status="no_events", reason=row.get("reason", "no_transport_events"))
    else:
        row.setdefault("reason", {
            "stale": "old_log", "unavailable": "missing_log", "unsupported_format": "unknown_log_format",
            "unsupported_schema": "unknown_log_format", "read_error": "cannot_read_log",
            "partial": "bounded_coverage", "clock_mismatch": "log_clock",
        }.get(row["status"], "active_log"))
    return row


def _antigravity_desktop_log(roaming, profile=None):
    folders = [roaming / "Antigravity" / "logs"]
    if profile is not None:
        folders.insert(0, profile / "logs")
    candidates = []
    for folder in folders:
        try:
            for file in [folder / "main.log", *folder.glob("*/main.log")]:
                if file.is_file():
                    candidates.append((file.stat().st_mtime, file))
        except OSError:
            continue
    return max(candidates)[1] if candidates else folders[0] / "main.log"


def _cli_timestamp(match, modified):
    month, day, clock = match[2].decode(), match[3].decode(), match[4].decode()
    local = modified.astimezone()
    candidates = []
    for reference in (local, modified):
        for year in (reference.year - 1, reference.year, reference.year + 1):
            try:
                naive = datetime.fromisoformat(f"{year:04d}-{month}-{day}T{clock}")
                stamp = (naive.astimezone(timezone.utc) if reference is local else
                         naive.replace(tzinfo=timezone.utc))
                candidates.append(stamp)
            except ValueError:
                continue
    return min(candidates, key=lambda stamp: abs(stamp - modified))


def _cli_log_candidates(profile, extra_log):
    seen = set()
    paths = [profile / "cli.log"]
    if extra_log is not None:
        paths.append(extra_log)
    for path in (*paths, *(profile / "log").glob("cli-*.log"), *(profile / "log").glob("acp-*.log")):
        if path.suffix.lower() != ".log" or path in seen:
            continue
        seen.add(path)
        try:
            info = path.stat()
            if info.st_size and path.is_file():
                yield info.st_mtime, path
        except FileNotFoundError:
            continue


def antigravity_cli_source(profile, since, now, *, extra_log=None):
    """Bounded technical headers and allowlisted messages from agy."""
    source = "antigravity_cli"
    try:
        choices = heapq.nlargest(CLI_LOG_LIMIT, _cli_log_candidates(profile, extra_log), key=lambda pair: pair[0])
    except OSError:
        return _coverage(source, "read_error", reason="cannot_read_log"), []
    if not choices:
        return _coverage(source, "unavailable", reason="missing_cli_log"), []
    events, last, records, read_errors = [], None, 0, 0
    for modified, path in choices:
        mtime = datetime.fromtimestamp(modified, timezone.utc)
        if records and mtime < since:
            break
        try:
            with path.open("rb") as stream:
                size = stream.seek(0, 2)
                offset = max(0, size - 32768)
                stream.seek(offset)
                raw = stream.read(32768)
            if offset:
                raw = raw.partition(b"\n")[2]
            if raw and not raw.endswith(b"\n"):
                raw = raw.rpartition(b"\n")[0]
            for line in raw.splitlines():
                match = GO_HEADER.match(line[:160])
                if not match:
                    continue
                try:
                    stamp = _cli_timestamp(match, mtime)
                except ValueError:
                    continue
                last = stamp if last is None else max(last, stamp)
                records += 1
                if match[1] not in {b"W", b"E", b"F"} or match[5] not in CLI_COMPONENTS:
                    continue
                if since <= stamp <= now:
                    message = line[match.end():match.end() + 256].decode("utf-8", errors="replace")
                    if category := classify(message):
                        events.append(_event("antigravity", source, stamp,
                                             "warn" if match[1] == b"W" else "error", category))
        except OSError:
            read_errors += 1
    if not records:
        newest = datetime.fromtimestamp(choices[0][0], timezone.utc)
        if (now - newest).total_seconds() > STALE_SECONDS:
            return _coverage(source, "stale", reason="old_log"), []
        status = "read_error" if read_errors == len(choices) else "unsupported_format"
        return _coverage(source, status), []
    status = _source_status(last, now, limited=False)
    ready = status == "available"
    return _coverage(source, "partial" if ready else status,
                     connection=("available" if events else "no_events") if ready else status,
                     reason="cli_selected_components" if ready else "old_log",
                     records=records, last=_iso(last), matched=len(events)), events


def incident_report(*, hours: int, db: Path | None = None, limit: int = 100,
                    now: datetime | None = None, home: Path | None = None,
                    local: Path | None = None, roaming: Path | None = None,
                    connections=None, activity=None, antigravity_log=None,
                    include_claude=False) -> dict:
    if not 1 <= hours <= 168 or not 1 <= limit <= 200:
        raise ValueError("hours 1-168, limit 1-200")
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    live = home is None and local is None and roaming is None
    home = home or Path.home()
    local = local or Path(os.environ.get("LOCALAPPDATA", str(home)))
    roaming = roaming or Path(os.environ.get("APPDATA", str(home)))
    connections = load_connections() if connections is None and live else connections
    if activity is None and live:
        try:
            names = set(process_names().values())
            activity = {"antigravity_main": "antigravity.exe" in names, "antigravity_cli": "agy.exe" in names,
                        "codex_technical": "codex.exe" in names,
                        "grok_technical": bool({"grok.exe", "grok-build.exe"}.intersection(names))}
        except OSError:
            activity = {}
    activity = activity or {}
    profiles = {key: provider_profile(key, value) for key, value in (connections or {}).items() if value.enabled}
    def enabled(key):
        return connections is None or key in profiles

    def source(key, identifier, reader):
        if not enabled(key):
            return _coverage(identifier, "disabled", reason="disabled_in_settings"), []
        status, events = reader()
        return (_augment_coverage(status, activity.get(status["source"])), events) if live else (status, events)

    def claude_code():
        if not include_claude or not enabled("claude"):
            return (_coverage("claude_code", "not_configured" if enabled("claude") else "disabled",
                              reason="not_configured" if enabled("claude") else "disabled_in_settings"), [])
        from . import claude_telemetry
        from .network_service import DB_NAME, read_config
        from .utils import data_dir

        folder = db.parent if db else data_dir()
        max_age = timedelta(seconds=3 * read_config(folder)["interval_seconds"])
        coverage = claude_telemetry.read_coverage(folder, now, max_age)
        history = claude_telemetry.recent(db or folder / DB_NAME, since, now, MAX_RECORDS)
        return coverage, history

    results = [
        source("claude", "claude_desktop_main", lambda: text_source(local / "Claude" / "logs" / "main.log",
               "claude", "claude_desktop_main", since, now)),
        source("codex", "codex_technical", lambda: codex_source(profiles.get("codex", home / ".codex") /
                                                               "logs_2.sqlite", since, now)),
        source("antigravity", "antigravity_cli", lambda: antigravity_cli_source(
            antigravity_cli_profile(connections["antigravity"]) if connections else
            home / ".gemini" / "antigravity-cli", since, now, extra_log=antigravity_log)),
        claude_code(),
        source("grok", "grok_technical", lambda: grok_source(profiles.get("grok", home / ".grok") /
                                                           "logs" / "unified.jsonl", since, now)),
    ]
    if enabled("antigravity"):
        desktop_path = _antigravity_desktop_log(roaming, profiles.get("antigravity"))
        if desktop_path.is_file() or activity.get("antigravity_main"):
            results.append(source("antigravity", "antigravity_main", lambda: text_source(
                desktop_path, "antigravity", "antigravity_main", since, now)))
    events = sorted((e for _, items in results for e in items),
                    key=lambda e: e["observed_at"], reverse=True)
    samples = snapshots(db, since, now)
    details = correlate(events[:limit], samples)
    counts = {agent: dict(Counter(e["category"] for e in events if e["agent"] == agent))
              for agent in sorted({e["agent"] for e in events})}
    return {"since": _iso(since), "until": _iso(now), "coverage": [r for r, _ in results],
            "matched_events": len(events), "counts": counts, "network_samples": len(samples),
            "details_truncated": len(events) > limit, "incidents": details,
            "interpretation": "observed diagnostic signals, not outage counts or proven causes"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--antigravity-cli-log", type=Path)
    args = parser.parse_args(argv)
    if not 1 <= args.hours <= 168 or not 1 <= args.limit <= 200:
        parser.error("hours 1-168, limit 1-200")
    print(json.dumps(incident_report(hours=args.hours, db=args.db, limit=args.limit, include_claude=True,
                                     antigravity_log=args.antigravity_cli_log), ensure_ascii=False))
    return 0
